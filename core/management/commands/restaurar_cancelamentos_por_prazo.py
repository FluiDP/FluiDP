from collections import Counter

from django.core.mail import get_connection
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import LogAprovacao, Notificacao, Solicitacao
from core.services import deve_enviar_email_notificacao, enviar_email_notificacao


class Command(BaseCommand):
    help = 'Reverte cancelamentos automáticos auditados após a aprovação da chefia.'

    def add_arguments(self, parser):
        parser.add_argument('cancelamentos', nargs='+', type=int)
        parser.add_argument('--aplicar', action='store_true')
        parser.add_argument('--enviar', action='store_true')

    def handle(self, *args, **options):
        ids = set(options['cancelamentos'])
        if options['enviar'] and not options['aplicar']:
            raise CommandError('--enviar exige --aplicar.')
        logs = list(LogAprovacao.objects.filter(
            pk__in=ids, acao=LogAprovacao.AcaoChoices.CANCELAMENTO_SISTEMA,
        ).order_by('solicitacao_id', 'pk'))
        if len(logs) != len(ids) or len({log.solicitacao_id for log in logs}) != len(ids):
            raise CommandError('Informe um cancelamento automático por solicitação.')

        chaves = []
        resultados = Counter()
        with transaction.atomic():
            solicitacoes = Solicitacao.objects.select_for_update().in_bulk(
                log.solicitacao_id for log in logs
            )
            for log in logs:
                sol = solicitacoes[log.solicitacao_id]
                correcao = sol.logs.filter(decisao_anulada=log).first()
                if correcao and correcao.acao != LogAprovacao.AcaoChoices.COMENTARIO:
                    raise CommandError(f'Solicitação #{sol.pk} já tem outro registro de reversão.')
                if not correcao and (
                    sol.status != Solicitacao.StatusChoices.CANCELADO
                    or sol.logs.exclude(acao=LogAprovacao.AcaoChoices.COMENTARIO)
                    .order_by('-data_acao', '-pk').first() != log
                ):
                    raise CommandError(f'Solicitação #{sol.pk} mudou após o cancelamento.')
                destino = self.status_anterior(sol, log)
                self.stdout.write(f'#{sol.pk} {sol.tipo_documento}: {destino.label}')
                resultados['já restauradas' if correcao else 'a restaurar'] += 1
                if options['aplicar']:
                    chaves.extend(self.restaurar(sol, log, destino, correcao))

        self.stdout.write(f'Solicitações: {dict(resultados)}')
        if options['enviar']:
            self.enviar(chaves)

    def status_anterior(self, sol, log):
        acoes = LogAprovacao.AcaoChoices
        status = Solicitacao.StatusChoices
        etapa = sol.decisoes_validas().filter(data_acao__lt=log.data_acao).first()
        destinos = {
            acoes.APROVADO_DP: status.LANCAMENTO,
            acoes.APROVADO_DIRETOR: status.PENDENTE_DP,
            acoes.APROVADO_GESTOR: (
                status.PENDENTE_DIRETOR if sol.tipo_documento.requer_aprovacao_diretor
                else status.PENDENTE_DP
            ),
        }
        if not etapa or etapa.acao not in destinos or sol.tem_reversao_sem_vinculo():
            raise CommandError(f'Solicitação #{sol.pk} sem etapa anterior confirmada.')
        return destinos[etapa.acao]

    def restaurar(self, sol, log, destino, correcao):
        mensagem = (
            f'A solicitação #{sol.pk} ({sol.tipo_documento}) não está cancelada. '
            'Devido a um ajuste na regra de cancelamento automático, o cancelamento foi revertido. '
            f'A solicitação continua no fluxo e ainda poderá ser aprovada. Status restaurado: {destino.label}.'
        )
        if not correcao:
            sol.status = destino
            sol.aprovador_atual_id = None
            sol.arquivado = False
            sol.save(update_fields=['status', 'aprovador_atual', 'arquivado'])
            sol.logs.create(
                ator_id=log.ator_id, acao=LogAprovacao.AcaoChoices.COMENTARIO,
                detalhes=mensagem, decisao_anulada=log,
            )
        elif not correcao.detalhes.startswith(f'A solicitação #{sol.pk} ('):
            raise CommandError(f'Solicitação #{sol.pk} já foi corrigida por outro procedimento.')

        avisos = Notificacao.todos_objetos
        chaves = []
        for destinatario_id in {sol.colaborador_id, sol.colaborador_secundario_id} - {None}:
            chave = f'restauracao-prazo:{log.pk}:{destinatario_id}'
            chaves.append(chave)
            if not avisos.filter(chave__in=(chave, f'{chave}:enviando', f'{chave}:enviado')).exists():
                avisos.create(
                    chave=chave, destinatario_id=destinatario_id, solicitacao=sol,
                    tipo=Notificacao.TipoChoices.COMENTARIO,
                    titulo=f'Cancelamento revertido na solicitação #{sol.pk}', mensagem=mensagem,
                )
        return chaves

    def enviar(self, chaves):
        avisos = Notificacao.todos_objetos
        resultado = Counter()
        pendentes = []
        for chave in chaves:
            aviso = avisos.select_related('destinatario__cargo').get(
                chave__in=(chave, f'{chave}:enviando', f'{chave}:enviado'),
            )
            if aviso.chave.endswith(':enviado'):
                resultado['já enviado'] += 1
            elif aviso.chave.endswith(':enviando'):
                resultado['sem confirmação'] += 1
            elif not aviso.destinatario.email or not deve_enviar_email_notificacao(aviso):
                resultado['sem e-mail elegível'] += 1
            else:
                pendentes.append(aviso)

        if pendentes:
            with get_connection(timeout=15) as conexao:
                for aviso in pendentes:
                    chave = aviso.chave
                    if not avisos.filter(pk=aviso.pk, chave=chave).update(chave=f'{chave}:enviando'):
                        continue
                    if not enviar_email_notificacao(aviso.pk, connection=conexao):
                        raise CommandError(f'E-mail da notificação {aviso.pk} sem confirmação SMTP.')
                    avisos.filter(pk=aviso.pk).update(chave=f'{chave}:enviado')
                    resultado['enviado'] += 1
        self.stdout.write(f'E-mails: {dict(resultado)}')
