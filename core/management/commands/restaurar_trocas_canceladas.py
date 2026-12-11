from collections import Counter
from datetime import datetime
from hashlib import sha256

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import LogAprovacao, Notificacao, Solicitacao
from core.services import deve_enviar_email_notificacao, enviar_email_notificacao


class Command(BaseCommand):
    help = 'Restaura as trocas de plantão com duas aprovações no lote de cancelamentos de 11/12/2026.'

    def add_arguments(self, parser):
        parser.add_argument('--aplicar', action='store_true')
        parser.add_argument('--enviar', action='store_true')

    def handle(self, *args, **options):
        acoes = LogAprovacao.AcaoChoices
        status = Solicitacao.StatusChoices
        if options['enviar'] and not options['aplicar']:
            raise CommandError('--enviar exige --aplicar.')

        inicio = datetime.fromisoformat('2026-12-10T00:00:00-03:00')
        fim = datetime.fromisoformat('2026-12-11T07:15:32.255296-03:00')
        cancelamentos = list(LogAprovacao.objects.filter(
            acao=acoes.CANCELAMENTO_SISTEMA, data_acao__gte=inicio, data_acao__lt=fim,
        ).order_by('solicitacao_id'))
        ids = ','.join(str(log.solicitacao_id) for log in cancelamentos)
        if sha256(ids.encode()).hexdigest() != 'dc1d6dc55bdc23c7566756fc2c6bd7865b69a34be8e5af56fb4827860e6c37dd':
            raise CommandError('O lote de cancelamentos diverge do relatório original.')

        planos = []
        novos = 0
        chaves = []
        with transaction.atomic():
            solicitacoes = Solicitacao.objects.select_for_update().in_bulk(
                log.solicitacao_id for log in cancelamentos
            )
            for cancelamento in cancelamentos:
                sol = solicitacoes[cancelamento.solicitacao_id]
                if sol.tipo_documento.nome_documento != 'Troca de Plantão':
                    continue
                anteriores = set(sol.decisoes_validas().filter(
                    data_acao__lt=cancelamento.data_acao,
                ).values_list('acao', flat=True))
                if not {acoes.ACEITE_SECUNDARIO, acoes.APROVADO_GESTOR} <= anteriores:
                    continue
                if acoes.APROVADO_DP in anteriores:
                    destino = status.LANCAMENTO
                elif acoes.APROVADO_DIRETOR in anteriores or not sol.tipo_documento.requer_aprovacao_diretor:
                    destino = status.PENDENTE_DP
                else:
                    destino = status.PENDENTE_DIRETOR
                if not sol.colaborador_secundario_id:
                    raise CommandError(f'Solicitação #{sol.pk} sem colega vinculado.')
                correcao = sol.logs.filter(decisao_anulada=cancelamento).first()
                if not correcao and (
                    sol.status != status.CANCELADO
                    or sol.logs.exclude(acao=acoes.COMENTARIO).order_by('-data_acao', '-pk').first() != cancelamento
                ):
                    raise CommandError(f'Solicitação #{sol.pk} mudou após o cancelamento.')
                if correcao and correcao.acao != acoes.COMENTARIO:
                    raise CommandError(f'Solicitação #{sol.pk} já tem outro registro de reversão.')
                planos.append((sol, cancelamento, destino, correcao))

            if len(planos) != 89:
                raise CommandError(f'Esperadas 89 trocas elegíveis, encontradas {len(planos)}.')
            self.stdout.write(f'Status anteriores: {dict(Counter(destino for _, _, destino, _ in planos))}')
            if not options['aplicar']:
                self.stdout.write(f'Simulaçao: {sum(not correcao for _, _, _, correcao in planos)} trocas a restaurar.')
                return

            for sol, cancelamento, destino, correcao in planos:
                mensagem = (
                    f'A sua solicitação de troca de plantão #{sol.pk} não está cancelada. '
                    'Devido a um ajuste na regra de cancelamento automático, o cancelamento foi revertido '
                    f'e a solicitação ainda poderá ser aprovada. Status restaurado: {destino.label}.'
                )
                if not correcao:
                    sol.status = destino
                    sol.aprovador_atual_id = None
                    sol.arquivado = False
                    sol.save(update_fields=['status', 'aprovador_atual', 'arquivado'])
                    sol.logs.create(
                        ator_id=cancelamento.ator_id, acao=acoes.COMENTARIO,
                        detalhes=mensagem, decisao_anulada=cancelamento,
                    )
                    novos += 1
                for destinatario_id in {sol.colaborador_id, sol.colaborador_secundario_id}:
                    chave = f'restauracao-troca:{cancelamento.pk}:{destinatario_id}'
                    chaves.append(chave)
                    if not Notificacao.todos_objetos.filter(
                        chave__in=(chave, f'{chave}:enviando', f'{chave}:enviado'),
                    ).exists():
                        Notificacao.todos_objetos.create(
                            chave=chave, destinatario_id=destinatario_id, solicitacao=sol,
                            tipo=Notificacao.TipoChoices.COMENTARIO,
                            titulo=f'Cancelamento revertido na solicitação #{sol.pk}', mensagem=mensagem,
                        )

        self.stdout.write(f'Trocas restauradas nesta execução: {novos}. Comentários vinculados: {len(planos)}.')
        if not options['enviar']:
            return
        resultado = Counter()
        for chave in chaves:
            avisos = Notificacao.todos_objetos
            aviso = avisos.select_related('destinatario__cargo').get(
                chave__in=(chave, f'{chave}:enviando', f'{chave}:enviado'),
            )
            if aviso.chave.endswith(':enviado'):
                resultado['já enviado'] += 1
            elif aviso.chave.endswith(':enviando'):
                resultado['envio sem confirmação'] += 1
            elif not aviso.destinatario.email or not deve_enviar_email_notificacao(aviso):
                resultado['sem e-mail elegível'] += 1
            elif avisos.filter(pk=aviso.pk, chave=chave).update(chave=f'{chave}:enviando'):
                # Uma interrupção após o aceite SMTP deixa o envio para conferência, sem reenviar.
                if enviar_email_notificacao(aviso.pk):
                    avisos.filter(pk=aviso.pk).update(chave=f'{chave}:enviado')
                    resultado['enviado'] += 1
                else:
                    resultado['envio sem confirmação'] += 1
        self.stdout.write(f'E-mails: {dict(resultado)}')
