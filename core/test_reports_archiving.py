from datetime import datetime, timedelta
from types import SimpleNamespace

from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Cargo, CustomUser, LogAprovacao, Lotacao, Solicitacao, TipoDocumento
from .reports import horas_solicitacao, minutos_duracao


class HorasRelatorioTests(SimpleTestCase):
    def sol(self, schema, values):
        return SimpleNamespace(dados_preenchidos={'schema': schema, 'values': values},
                               tipo_documento=SimpleNamespace(nome_documento='Pagamento de Hora Extra em Folha'))

    def test_duracao_assinada_e_minutos_invalidos(self):
        self.assertEqual(minutos_duracao('-25:30'), -1530)
        for value in ('01:75', '1-0:00', 'texto', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                minutos_duracao(value)

    def test_compensacao_usa_total_compensado_sem_perder_duracao_negativa(self):
        schema = [{'name': name, 'type': 'calculated', 'calc_format': 'time'}
                  for name in ('total_ocorrencia', 'total_compensacao')]
        for origem, plano in (('10:00', '-08:00'), ('-10:00', '08:00')):
            self.assertEqual(horas_solicitacao(self.sol(schema, {
                'total_ocorrencia': origem, 'total_compensacao': plano,
            })), (0, 480))

    def test_ajuste_dp_na_compensacao_nao_e_limitado_ao_saldo_da_ocorrencia(self):
        schema = [{'name': name, 'type': 'calculated', 'calc_format': 'time'}
                  for name in ('total_ocorrencia', 'total_compensacao')]
        for origem, compensacao in (('-00:31', '00:38'), ('00:31', '-00:38'), ('-00:31', '-00:38')):
            with self.subTest(origem=origem, compensacao=compensacao):
                self.assertEqual(horas_solicitacao(self.sol(schema, {
                    'total_ocorrencia': origem, 'total_compensacao': compensacao,
                })), (0, 38))

    def test_total_compensado_independe_de_saldo_da_ocorrencia_ausente(self):
        schema = [{'name': 'total_compensacao', 'type': 'calculated', 'calc_format': 'time'}]
        self.assertEqual(horas_solicitacao(self.sol(schema, {'total_compensacao': '26:15'})), (0, 1575))

    def test_total_salvo_pelo_dp_prevalece_sobre_linhas(self):
        schema = [{'name': 'total_geral_horas', 'type': 'calculated', 'calc_format': 'time'},
                  {'name': 'cronograma_he', 'type': 'repeater'}]
        self.assertEqual(horas_solicitacao(self.sol(schema, {
            'total_geral_horas': '02:00', 'cronograma_he': [{'hora_inicio': '08:00', 'hora_fim': '20:00'}],
        })), (120, 0))

    def test_intervalo_fora_da_jornada_nao_produz_total_incorreto(self):
        with self.assertRaises(ValueError):
            horas_solicitacao(self.sol([{'name': 'cronograma_he', 'type': 'repeater'}], {
                'cronograma_he': [{'hora_inicio': '08:00', 'hora_fim': '17:00',
                                   'inicio_intervalo': '20:00', 'fim_intervalo': '21:00'}],
            }))


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class RelatorioArquivamentoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lotacao = Lotacao.objects.create(nome_lotacao='Histórico', arquivado=True)
        cls.colab = CustomUser.objects.create_user(username='murilo_teste', cpf='52998224725',
                                                   matricula='1915', lotacao=cls.lotacao)
        cls.doc = TipoDocumento.objects.create(nome_documento='Documento', definicao_formulario=[])
        cls.cargo = Cargo.objects.create(nome_cargo='Direção', hierarquia=Cargo.HierarquiaChoices.DIRETOR)
        cls.diretor = CustomUser.objects.create_user(username='diretor', cpf='11122233396', cargo=cls.cargo)
        cls.dp = CustomUser.objects.create_user(username='dp', cpf='12345678909', lotacao=cls.lotacao)
        cls.dp.groups.add(Group.objects.create(name='DP'))
        cls.tic = CustomUser.objects.create_user(username='tic', cpf='11144477735', lotacao=cls.lotacao)
        cls.tic.groups.add(Group.objects.create(name='SYSTEM_ADMIN'))
        cls.gestor = CustomUser.objects.create_user(username='gestor', cpf='00000000191', lotacao=cls.lotacao,
            cargo=Cargo.objects.create(nome_cargo='Gerência', hierarquia=Cargo.HierarquiaChoices.GERENTE))
        cls.lotacao.chefia = cls.gestor
        cls.lotacao.save()
        cls.data = timezone.make_aware(datetime(2026, 10, 31, 23, 59, 59, 999999))
        for i in range(25):
            sol = Solicitacao.objects.create(colaborador=cls.colab, tipo_documento=cls.doc,
                arquivado=i < 24, status='RECUSADO' if i < 2 else 'FINALIZADO')
            Solicitacao.objects.filter(pk=sol.pk).update(data=cls.data)

    def report(self, **params):
        return self.client.get(reverse('relatorio_geral'), {
            'data_inicio': '2026-10-01', 'data_fim': '2026-10-31', **params,
        })

    def test_filtros_mantem_rankings_consistentes(self):
        self.client.force_login(self.dp)
        outro = TipoDocumento.objects.create(nome_documento='Outro documento')
        s = Solicitacao.objects.create(colaborador=self.colab, tipo_documento=outro, status='FINALIZADO')
        Solicitacao.objects.filter(pk=s.pk).update(data=self.data)
        resposta = self.report(setor=self.lotacao.pk, documento=self.doc.pk)
        self.assertEqual(resposta.context['total_solicitacoes'], 23)
        self.assertEqual(resposta.context['ranking_setores'], [{'nome': 'Histórico', 'total': 23}])
        self.assertEqual(resposta.context['ranking_documentos'], [{'nome': 'Documento', 'total': 23}])
        self.assertEqual(resposta.context['ranking_data'][0]['total'], 23)
        self.assertEqual(self.report(setor='inválido').context['total_solicitacoes'], 0)

    def test_individual_completo_inclui_arquivadas_recusas_e_participacao(self):
        self.client.force_login(self.dp)
        sol = Solicitacao.objects.create(colaborador=self.tic, colaborador_secundario=self.colab,
                                         tipo_documento=self.doc, status='CANCELADO', arquivado=True)
        url = reverse('relatorio_colaborador', args=[self.colab.pk])
        resposta = self.client.get(url)
        self.assertEqual(len(resposta.context['solicitacoes']), 26)
        self.assertContains(resposta, 'Colaborador secundário')
        self.assertContains(resposta, reverse('relatorio_solicitacao_detalhe', args=[self.colab.pk, sol.pk]))
        self.assertContains(resposta, 'Recusado')
        resposta = self.client.get(url, {'periodo': 'personalizado', 'data_inicio': '2026-10-31', 'data_fim': '2026-10-31'})
        self.assertEqual(len(resposta.context['solicitacoes']), 25)
        busca = self.client.get(reverse('relatorio_colaborador_busca'), {'q': '1915'})
        self.assertContains(busca, url)

    def test_gestor_nao_acessa_detalhe_de_solicitacao_de_outro_setor(self):
        externo = CustomUser.objects.create_user(username='externo_relatorio')
        sol = Solicitacao.objects.create(colaborador=externo, colaborador_secundario=self.colab,
                                         tipo_documento=self.doc, status='FINALIZADO')
        self.client.force_login(self.gestor)
        url = reverse('relatorio_colaborador', args=[self.colab.pk])
        self.assertNotIn(sol, self.client.get(url).context['solicitacoes'])
        self.assertEqual(self.client.get(reverse('relatorio_solicitacao_detalhe',
                                                 args=[self.colab.pk, sol.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('relatorio_colaborador', args=[externo.pk])).status_code, 404)

    def test_impressao_consolidada_inclui_historico_e_respeita_sigilo(self):
        self.client.force_login(self.dp)
        sol = Solicitacao.objects.filter(colaborador=self.colab).first()
        sol.dados_preenchidos = {
            'schema': [{'name': 'motivo', 'type': 'text', 'label': 'Motivo registrado'}],
            'values': {'motivo': 'Detalhe histórico preservado'},
        }
        sol.save()
        sol.logs.create(ator=self.colab, acao=LogAprovacao.AcaoChoices.COMENTARIO,
                        detalhes='Comentário para conferência')
        sol.logs.create(ator=self.diretor, acao=LogAprovacao.AcaoChoices.APROVADO_DIRETOR,
                        detalhes='Observação protegida da direção')
        url = reverse('relatorio_colaborador', args=[self.colab.pk])
        self.assertContains(self.client.get(url), 'Imprimir com todos os detalhes')
        resposta = self.client.get(url, {'detalhes': '1'})
        self.assertEqual(len(resposta.context['detalhes_solicitacoes']), 25)
        self.assertContains(resposta, 'Detalhe histórico preservado')
        self.assertContains(resposta, 'Comentário para conferência')
        self.assertNotContains(resposta, 'Observação protegida da direção')
        self.assertContains(resposta, '<html', count=1)
        self.assertContains(resposta, 'window.print()', count=1)
        invalido = self.client.get(url, {'detalhes': '1', 'periodo': 'personalizado',
                                        'data_inicio': 'invalido'})
        self.assertEqual(invalido.context['detalhes_solicitacoes'], [])

    def test_25_solicitacoes_com_arquivadas_status_e_ultimo_instante_do_dia(self):
        self.client.force_login(self.diretor)
        resposta = self.report()
        self.assertEqual(resposta.context['total_solicitacoes'], 23)
        self.assertEqual(resposta.context['total_arquivadas'], 22)
        self.assertEqual(resposta.context['ranking_data'][0]['total'], 23)
        self.assertEqual(self.report(status=['FINALIZADO', 'RECUSADO']).context['total_solicitacoes'], 25)
        self.assertEqual(self.report(status_filter_applied='1').context['total_solicitacoes'], 0)
        self.assertEqual(self.report(data_inicio='2026-11-01', data_fim='2026-11-30').context['total_solicitacoes'], 0)
        self.assertContains(resposta, '31/10/2026')

    def test_datas_invalidas_nao_usam_outro_periodo_silenciosamente(self):
        self.client.force_login(self.diretor)
        for params in ({'data_inicio': 'invalida'}, {'data_inicio': '2026-11-01'}):
            resposta = self.report(**params)
            self.assertEqual(resposta.context['total_solicitacoes'], 0)
            self.assertContains(resposta, 'Informe um período válido')

    def test_graficos_ranking_e_total_fecham_com_mais_de_cinco_grupos(self):
        self.client.force_login(self.diretor)
        for i in range(7):
            lot = Lotacao.objects.create(nome_lotacao=f'Lotação {i}')
            autor = CustomUser.objects.create_user(username=f'autor{i}', cpf=f'{10000000000+i}', lotacao=lot)
            doc = TipoDocumento.objects.create(nome_documento=f'Doc {i}', definicao_formulario=[])
            sol = Solicitacao.objects.create(colaborador=autor, tipo_documento=doc, status='FINALIZADO')
            Solicitacao.objects.filter(pk=sol.pk).update(data=self.data)
        context = self.report().context
        self.assertEqual(context['total_solicitacoes'], 30)
        self.assertEqual(sum(context['chart_docs_data']), 30)
        self.assertEqual(sum(context['chart_lot_data']), 30)
        self.assertEqual(sum(item['total'] for item in context['ranking_data']), 30)
        self.assertIn('Outros', context['chart_docs_labels'])

    def test_gestor_nao_obtem_dados_fora_da_hierarquia_no_relatorio(self):
        externo = CustomUser.objects.create_user(username='externo', cpf='00000000272',
            lotacao=Lotacao.objects.create(nome_lotacao='Externa'))
        sol = Solicitacao.objects.create(colaborador=externo, tipo_documento=self.doc, status='FINALIZADO')
        Solicitacao.objects.filter(pk=sol.pk).update(data=self.data)
        self.client.force_login(self.gestor)
        self.assertEqual(self.report().context['total_solicitacoes'], 23)

    def test_controle_apenas_dp_tic_direcao_e_filtros_aplicados_no_servidor(self):
        for user, namespace in ((self.dp, 'administracao'), (self.tic, 'administracao'),
                                (self.diretor, 'gestor'), (self.colab, 'colaborador'), (self.gestor, 'gestor')):
            self.client.force_login(user)
            permitido = user in (self.dp, self.tic, self.diretor)
            for condicao, expected in (('ocultar', 1), ('incluir', 25), ('somente', 24), ('invalida', 1)):
                response = self.client.get(reverse(f'{namespace}:solicitacoes'), {
                    'arquivadas': condicao, 'sort': 'data', 'q': 'Documento',
                }, headers={'HX-Request': 'true'})
                self.assertEqual(response.status_code, 200)
                lista = response.context['solicitacoes']
                total = lista.paginator.count if hasattr(lista, 'paginator') else lista.count()
                self.assertEqual(total, expected if permitido else 1, (user.username, condicao))
                if permitido:
                    self.assertContains(response, 'name="arquivadas"')
                    self.assertContains(response, 'há mais de 30 dias')
                else:
                    self.assertNotContains(response, 'name="arquivadas"')
            response = self.client.get(reverse(f'{namespace}:solicitacoes'), headers={'HX-Request': 'true'})
            self.assertFalse(any(s.arquivado for s in response.context['solicitacoes']))

    def test_paginacao_preserva_condicao_e_busca(self):
        self.client.force_login(self.dp)
        response = self.client.get(reverse('administracao:solicitacoes'), {
            'arquivadas': 'somente', 'q': 'Documento', 'sort': 'data', 'page': '2',
        }, headers={'HX-Request': 'true'})
        self.assertEqual(len(response.context['solicitacoes']), 9)
        self.assertIn('arquivadas=somente', response.context['url_params'])
        self.assertContains(response, 'Arquivada')

    def test_horas_so_de_finalizadas_e_avisos_sem_perder_volume(self):
        self.client.force_login(self.diretor)
        doc = TipoDocumento.objects.create(nome_documento='Hora Extra', definicao_formulario=[])
        for status, valor, arquivado in (('FINALIZADO', '25:30', True), ('RECUSADO', '10:00', False),
                                         ('FINALIZADO', '01:99', False)):
            sol = Solicitacao.objects.create(colaborador=self.colab, tipo_documento=doc,
                status=status, arquivado=arquivado, dados_preenchidos={
                    'schema': [{'name': 'total_geral_horas', 'type': 'calculated', 'calc_format': 'time'}],
                    'values': {'total_geral_horas': valor},
                })
            Solicitacao.objects.filter(pk=sol.pk).update(data=self.data)
        response = self.report(status=['FINALIZADO', 'RECUSADO'])
        self.assertEqual(response.context['total_solicitacoes'], 28)
        self.assertEqual(response.context['horas_extras'], '25:30')
        self.assertEqual(response.context['avisos_horas'], [sol.pk])
        self.assertContains(response, f'Revisar códigos: {sol.pk}')

    def test_mobile_controle_restrito_e_escopo_pessoal_preservado(self):
        for user in (self.colab, self.dp, self.tic, self.diretor):
            sol = Solicitacao.objects.create(colaborador=user, tipo_documento=self.doc,
                status='FINALIZADO', arquivado=True)
            self.client.force_login(user)
            response = self.client.get(reverse('mobile:home'), {'arquivadas': 'somente', 'q': 'Documento'},
                                       headers={'HX-Request': 'true'})
            self.assertEqual(response.status_code, 200)
            if user == self.colab:
                self.assertNotContains(response, 'name="arquivadas"')
                self.assertFalse(any(s.arquivado for s in response.context['solicitacoes_totais']))
            else:
                self.assertContains(response, 'name="arquivadas"')
                self.assertEqual(list(response.context['solicitacoes_totais']), [sol])

    def test_relatorio_respeita_ajustes_reais_do_dp_em_arquivadas(self):
        from .services import editar_solicitacao
        comp = TipoDocumento.objects.create(nome_documento='Compensação de Jornada', definicao_formulario=[])
        he = TipoDocumento.objects.create(nome_documento='Pagamento de Hora Extra em Folha', definicao_formulario=[])
        for tipo, schema, values, ajuste in (
            (comp, [{'name': name, 'type': 'calculated', 'calc_format': 'time'}
                    for name in ('total_ocorrencia', 'total_compensacao')],
             {'total_ocorrencia': '-00:31', 'total_compensacao': '00:10'}, {'total_compensacao': '00:38'}),
            (he, [{'name': 'total_geral_horas', 'type': 'calculated', 'calc_format': 'time'}],
             {'total_geral_horas': '08:00'}, {'total_geral_horas': '06:42'}),
        ):
            sol = Solicitacao.objects.create(colaborador=self.colab, tipo_documento=tipo,
                status='PENDENTE_DP', dados_preenchidos={'schema': schema, 'values': values})
            editar_solicitacao(sol, self.dp, ajuste)
            self.assertTrue(sol.logs.filter(acao='EDICAO', detalhes__contains='Departamento Pessoal').exists())
            Solicitacao.objects.filter(pk=sol.pk).update(status='FINALIZADO', arquivado=True, data=self.data)
            for status in ('RECUSADO', 'CANCELADO'):
                sol.pk = None
                sol.status = status
                sol.arquivado = True
                sol.save()
                Solicitacao.objects.filter(pk=sol.pk).update(data=self.data)
        self.client.force_login(self.diretor)
        response = self.report()
        self.assertEqual(response.context['horas_extras'], '06:42')
        self.assertEqual(response.context['horas_compensadas'], '00:38')
        self.assertEqual(response.context['total_solicitacoes'], 25)
        self.assertEqual(response.context['total_arquivadas'], 24)
