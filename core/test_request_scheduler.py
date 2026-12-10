from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from core.models import CustomUser, Lotacao, Solicitacao, TipoDocumento


class EscalonamentoGestorInativoTests(TestCase):
    def setUp(self):
        self.gestor = CustomUser.objects.create_user(username='gestor_inativo', is_active=False)
        self.lotacao = Lotacao.objects.create(nome_lotacao='Contabilidade', chefia=self.gestor)
        colaborador = CustomUser.objects.create_user(username='solicitante', lotacao=self.lotacao)
        tipo = TipoDocumento.objects.create(nome_documento='Solicitação', definicao_formulario=[])
        self.solicitacao = Solicitacao.objects.create(
            colaborador=colaborador, tipo_documento=tipo,
            status=Solicitacao.StatusChoices.PENDENTE_GESTOR, aprovador_atual=self.gestor,
        )

    def executar_escalonador(self):
        with patch('core.management.commands.request_scheduler.timezone.localdate',
                   return_value=date(2026, 12, 10)):
            call_command('request_scheduler', stdout=StringIO())
        self.solicitacao.refresh_from_db()

    def test_escalona_para_chefia_ativa_da_lotacao_pai(self):
        substituto = CustomUser.objects.create_user(username='gestor_ativo')
        self.lotacao.lotacao_pai = Lotacao.objects.create(nome_lotacao='Gerência', chefia=substituto)
        self.lotacao.save(update_fields=['lotacao_pai'])

        self.executar_escalonador()
        self.executar_escalonador()

        self.assertEqual(self.solicitacao.aprovador_atual, substituto)
        self.assertEqual(self.solicitacao.status, Solicitacao.StatusChoices.PENDENTE_GESTOR)
        self.assertEqual(self.solicitacao.logs.filter(detalhes__contains='está inativo').count(), 1)
        self.lotacao.refresh_from_db()
        self.assertEqual(self.lotacao.chefia, self.gestor)

    def test_escalona_para_dp_sem_chefia_disponivel(self):
        self.executar_escalonador()

        self.assertEqual(self.solicitacao.status, Solicitacao.StatusChoices.PENDENTE_DP)
        self.assertIsNone(self.solicitacao.aprovador_atual)
