from core.archiving import DIAS_ARQUIVAMENTO_SOLICITACOES
from django.core.management.base import BaseCommand
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from datetime import timedelta
from core.models import Solicitacao, LogAprovacao, Cargo
from core.services import notificar_cancelamento_automatico, cancelar_solicitacao_por_prazo

User = get_user_model()

class Command(BaseCommand):
    help = """
    Verifica gestores inativos, ausentes ou mudanças de hierarquia e escalona solicitações pendentes.
    Adicionalmente, trata solicitações que envolvam colaboradores indisponíveis.
    Cancela solicitações vencidas que ainda aguardam aceite ou aprovação da chefia.
    """

    data_hora = None

    def handle(self, *args, **kwargs):
        self.data_hora = timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M:%S")
        self.stdout.write(f"{self.data_hora} - Iniciando verificação de escalonamento...")

        
        sistema_user, created = User.objects.get_or_create(
            username='sistema_automacao',
            defaults={
                'first_name': 'SISTEMA',
                'is_active': False,
                'cpf': '00000000000',
                'password': '!',
            }
        )

        if created:
            sistema_user.set_unusable_password()
            sistema_user.save()

        solicitacoes_pendencia_secundaria = Solicitacao.objects.filter(
            status=Solicitacao.StatusChoices.PENDENTE_ACEITE_SECUNDARIO,
            colaborador_secundario__isnull=True,
        ).values_list('pk', flat=True)
        
        solicitacoes_pendentes = Solicitacao.objects.filter(
            status=Solicitacao.StatusChoices.PENDENTE_GESTOR
        ).select_related(
            'aprovador_atual',
            'colaborador',
            'colaborador__lotacao',
            'colaborador__cargo'
        )

        solicitacoes_finalizadas = Solicitacao.objects.filter(
            arquivado=False,
            status__in=[
                Solicitacao.StatusChoices.CANCELADO,
                Solicitacao.StatusChoices.RECUSADO,
                Solicitacao.StatusChoices.FINALIZADO
            ]
        )
        
        count_escalonadas = 0
        count_canceladas = 0
        count_arquivadas = 0

        # Antes do escalonamento, verifica o prazo das solicitações nas etapas iniciais.
        em_andamento = Solicitacao.objects.filter(status__in=[
            Solicitacao.StatusChoices.PENDENTE_ACEITE_SECUNDARIO,
            Solicitacao.StatusChoices.PENDENTE_GESTOR,
        ]).select_related('tipo_documento')
        # A fila de e-mails pode fechar conexões; não manter um cursor aberto
        # durante os cancelamentos e seus callbacks de notificação.
        for sol in em_andamento:
            if not sol.motivo_prazo_aprovacao_expirado():
                continue
            motivo = cancelar_solicitacao_por_prazo(sol)
            if motivo:
                count_canceladas += 1
                self.stdout.write(self.style.WARNING(
                    f'{self.data_hora} - Solicitação #{sol.pk} cancelada: {motivo}.'))

        for pk in solicitacoes_pendencia_secundaria:
            with transaction.atomic():
                sol = Solicitacao.objects.select_for_update().filter(
                    pk=pk, status=Solicitacao.StatusChoices.PENDENTE_ACEITE_SECUNDARIO,
                    colaborador_secundario__isnull=True,
                ).first()
                if not sol or not sol.permite_cancelamento_automatico():
                    continue
                motivo_txt = "não há um colaborador substituto definido"
                sol.status = Solicitacao.StatusChoices.CANCELADO
                sol.aprovador_atual = None
                sol.save(update_fields=['status', 'aprovador_atual'])
                count_canceladas += 1
                LogAprovacao.objects.create(
                    solicitacao=sol,
                    ator=sistema_user,
                    acao=LogAprovacao.AcaoChoices.CANCELAMENTO_SISTEMA,
                    detalhes=f'Cancelamento automático: {motivo_txt}.'
                )
                notificar_cancelamento_automatico(sol, motivo_txt)

        for sol in solicitacoes_pendentes:
            gestor_atual = sol.aprovador_atual
            
            if not gestor_atual:
                continue
                
            lotacao = sol.colaborador.lotacao
            if not gestor_atual.is_active:
                motivo_txt = "está inativo"
            elif gestor_atual.is_ausente:
                motivo_txt = "encontra-se ausente"
            elif not self.is_prox_gestor_na_hierarquia(lotacao, gestor_atual):
                motivo_txt = "não é o responsável pelo colaborador no momento"
            else:
                continue

            novo_gestor = lotacao.find_gestor_disponivel(
                solicitante=sol.colaborador, somente_disponivel=True,
            ) if lotacao else None
            is_diretor = novo_gestor and novo_gestor.cargo and novo_gestor.cargo.hierarquia == Cargo.HierarquiaChoices.DIRETOR

            if novo_gestor and novo_gestor != gestor_atual:
                sol.aprovador_atual = novo_gestor

                if is_diretor:
                    sol.status = Solicitacao.StatusChoices.PENDENTE_DIRETOR
                else:
                    sol.status = Solicitacao.StatusChoices.PENDENTE_GESTOR
                    
                sol.save()
                
                LogAprovacao.objects.create(
                    solicitacao=sol,
                    ator=sistema_user,
                    acao=LogAprovacao.AcaoChoices.COMENTARIO,
                    detalhes=f'Escalonamento Automático: O aprovador anterior ({gestor_atual.get_full_name()}) {motivo_txt}. Solicitação encaminhada para {"direção" if is_diretor else "novo aprovador (" + novo_gestor.get_full_name() + ")"}.'
                )

                self.stdout.write(self.style.SUCCESS(f"{self.data_hora} - Solicitação #{sol.id} escalonada para {novo_gestor.get_full_name()}"))
                count_escalonadas += 1

            elif not novo_gestor:
                sol.status = Solicitacao.StatusChoices.PENDENTE_DP
                sol.aprovador_atual = None
                sol.save()

                LogAprovacao.objects.create(
                    solicitacao=sol,
                    ator=sistema_user,
                    acao=LogAprovacao.AcaoChoices.COMENTARIO,
                    detalhes=f'Escalonamento Automático: O aprovador anterior ({gestor_atual.get_full_name()}) {motivo_txt} e não houveram substitutos disponíveis. Encaminhado ao DP.'
                )
                self.stdout.write(self.style.WARNING(f"{self.data_hora} - Solicitação #{sol.id} enviada ao DP (Sem chefia disponível)."))
                count_escalonadas += 1

        prazo_arquivamento = timezone.now() - timedelta(days=DIAS_ARQUIVAMENTO_SOLICITACOES)

        for sol in solicitacoes_finalizadas:
            if sol.data_finalizacao and sol.data_finalizacao < prazo_arquivamento:
                sol.arquivado = True
                sol.save()
                
                self.stdout.write(self.style.SUCCESS(
                    f"{self.data_hora} - Solicitação #{sol.id} arquivada (finalizada em {sol.data_finalizacao.strftime('%d/%m/%Y')})."
                ))
                count_arquivadas += 1
        resumos_criados = 0
        if timezone.localdate().weekday() == 0:
            from core.services import criar_resumos_semanais
            resumos_criados = criar_resumos_semanais()

        self.stdout.write(self.style.SUCCESS(
            f"{self.data_hora} - Rotina finalizada. {count_escalonadas} solicitações reatribuídas/escalonadas, "
            f"{count_canceladas} canceladas automaticamente e {resumos_criados} resumos semanais criados."
        ))

    def is_prox_gestor_na_hierarquia(self, lotacao_colaborador, gestor):
        """
        Sobe a hierarquia da lotação do colaborador para verificar se o gestor é exatamente o próximo na hierarquia.
        """
        if not lotacao_colaborador:
            return False
            
        atual = lotacao_colaborador
        visitados = set()
        
        while atual and atual.id not in visitados:
            visitados.add(atual.id)
            
            chefia_indisponivel = (
                atual.chefia is None or not atual.chefia.is_active or atual.chefia.is_ausente
            )
            
            if atual.chefia == gestor or (atual.chefia_secundaria == gestor and chefia_indisponivel):
                return True
                
            if atual.chefia is not None or atual.chefia_secundaria is not None:
                return False
                
            atual = atual.lotacao_pai
            
        return False
