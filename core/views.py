import datetime
import json
import os
from pathlib import Path
from shutil import copy
import copy
import re
import logging

import dotenv
from django.conf import settings
from django.contrib.auth import views as auth_views
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import get_user_model
from django.contrib.auth import update_session_auth_hash
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy, reverse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from core import services
from core.services import get_config, set_config
from .decorators import dp_required
from .models import Cargo, CustomUser, Lotacao, Notificacao, Solicitacao, TipoDocumento
from .forms import CustomPasswordResetForm, SenhaDefinitivaForm, CustomSetPasswordForm
from .visibilidade_solicitacoes import obter_solicitacao_visivel

User = get_user_model()
BASE_DIR = getattr(settings, 'BASE_DIR', Path(__file__).resolve().parent.parent)


@login_required
@require_POST
def visualizar_notificacoes_view(request):
    return _renderizar_notificacoes(request)


def _renderizar_notificacoes(request):
    notificacoes = request.user.notificacoes.select_related(
        'solicitacao', 'solicitacao__tipo_documento'
    )[:50]
    response = render(request, 'partials/_notificacoes_lista.html', {'notificacoes': notificacoes})
    response['HX-Trigger'] = json.dumps({
        'notificacoesAtualizadas': {
            'temNaoLidas': request.user.notificacoes.filter(visualizada_em__isnull=True).exists()
        }
    })
    return response


@login_required
@require_POST
def marcar_notificacao_lida_view(request, notificacao_id):
    notificacao = get_object_or_404(Notificacao, pk=notificacao_id, destinatario=request.user)
    if notificacao.visualizada_em is None:
        notificacao.visualizada_em = timezone.now()
        notificacao.save(update_fields=['visualizada_em'])
    return _renderizar_notificacoes(request)


@login_required
@require_POST
def marcar_todas_notificacoes_lidas_view(request):
    request.user.notificacoes.filter(visualizada_em__isnull=True).update(
        visualizada_em=timezone.now()
    )
    return _renderizar_notificacoes(request)


@login_required
@require_POST
def confirmar_aviso_solicitacoes_login_view(request):
    ids = request.session.pop('aviso_solicitacoes_login', [])
    Notificacao.objects.filter(
        pk__in=ids,
        destinatario=request.user,
        solicitacao__colaborador=request.user,
    ).update(visualizada_em=timezone.now(), aviso_login_exibido_em=timezone.now())
    response = HttpResponse('')
    response['HX-Trigger'] = json.dumps({
        'notificacoesAtualizadas': {
            'temNaoLidas': request.user.notificacoes.filter(visualizada_em__isnull=True).exists()
        }
    })
    return response


@login_required
def excluir_notificacao_view(request, notificacao_id):
    notificacao = get_object_or_404(Notificacao, pk=notificacao_id, destinatario=request.user)
    if request.method != 'POST':
        return render(request, 'partials/_generic_confirm_modal.html', {
            'modal_title': 'Apagar notificação',
            'message': f'Deseja apagar a notificação <strong>{notificacao.titulo}</strong>?',
            'action_url': reverse('excluir_notificacao', args=[notificacao.id]),
            'submit_text': 'Apagar',
            'color': 'red',
            'icon_name': 'trash',
            'hx_target': '#lista-notificacoes',
            'after_request': "document.getElementById('notificacoes-modal-spot').innerHTML = ''",
        })
    notificacao.excluida_em = timezone.now()
    notificacao.save(update_fields=['excluida_em'])
    return _renderizar_notificacoes(request)


@login_required
@require_POST
def abrir_notificacao_view(request, notificacao_id):
    notificacao = get_object_or_404(
        Notificacao.objects.select_related('solicitacao'),
        pk=notificacao_id,
        destinatario=request.user,
    )
    if not notificacao.solicitacao_id:
        raise ValidationError('Esta notificação não possui uma solicitação relacionada.')
    if notificacao.visualizada_em is None:
        notificacao.visualizada_em = timezone.now()
        notificacao.save(update_fields=['visualizada_em'])

    from .views_colaborador import get_solicitacao_detalhes_view
    response = get_solicitacao_detalhes_view(request, notificacao.solicitacao_id)
    response['HX-Trigger'] = json.dumps({
        'notificacoesAtualizadas': {
            'temNaoLidas': request.user.notificacoes.filter(visualizada_em__isnull=True).exists()
        }
    })
    return response

def is_mobile(request):
    user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
    mobile_keywords = r'mobile|android|iphone|ipad|ipod|windows phone'
    return bool(re.search(mobile_keywords, user_agent))

class CustomLoginView(auth_views.LoginView):
    template_name = 'login/login.html'
    redirect_authenticated_user = True

    def get_success_url(self):
        if self.request.user.redefinicao_senha_obrigatoria:
            return reverse('senha_definitiva')
        return reverse_lazy('painel')

    def form_valid(self, form):
        response = super().form_valid(form)
        if not self.request.user.redefinicao_senha_obrigatoria:
            services.preparar_aviso_login(self.request, self.request.user)
        return response
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        env_path = BASE_DIR / '.env'
        if env_path.exists():
            dotenv.load_dotenv(env_path)
        instituicao_nome = os.environ.get('INSTITUICAO_NOME', 'FluiDP')
        context['instituicao'] = instituicao_nome
        return context

@sensitive_post_parameters('new_password1', 'new_password2')
@never_cache
@login_required
def senha_definitiva_view(request):
    if not request.user.redefinicao_senha_obrigatoria:
        return redirect('painel')
    form = SenhaDefinitivaForm(request.user, request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        user = form.save(commit=False)
        user.precisa_trocar_senha = False
        user.senha_provisoria_definida_em = None
        user.save(update_fields=['password', 'precisa_trocar_senha', 'senha_provisoria_definida_em'])
        update_session_auth_hash(request, user)
        services.preparar_aviso_login(request, user)
        return redirect('painel')
    return render(request, 'login/senha_definitiva.html', {'form': form})


class CustomPasswordResetView(auth_views.PasswordResetView):
    template_name = 'login/reset.html'
    form_class = CustomPasswordResetForm
    html_email_template_name = 'emails/_reset_password.html'
    subject_template_name = 'emails/_reset_password_subject.txt'
    success_url = reverse_lazy('password_reset_done')

    def get_template_names(self):
        if self.request.headers.get('HX-Request') == 'true':
            return ['login/_password_reset_panel.html']
        return super().get_template_names()
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['tema'] = get_config() 
        return context

    def form_valid(self, form):
        try:
            response = super().form_valid(form)
        except Exception:
            logging.getLogger(__name__).exception('Falha ao enfileirar recuperação de senha.')
            form.add_error(None, 'Não foi possível solicitar o envio agora. Tente novamente em instantes.')
            return self.form_invalid(form)
        if self.request.headers.get('HX-Request') == 'true':
            return render(self.request, 'login/_password_reset_panel.html', {'enviado': True, 'tema': get_config()})
        return response

class CustomPasswordResetDoneView(auth_views.PasswordResetDoneView):
    template_name = 'login/password_reset_done.html'

class CustomPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    form_class = CustomSetPasswordForm
    template_name = 'login/password_reset_confirm.html'
    success_url = reverse_lazy('password_reset_complete')

    def form_valid(self, form):
        response = super().form_valid(form)
        self.user.precisa_trocar_senha = False
        self.user.senha_provisoria_definida_em = None
        self.user.save(update_fields=['precisa_trocar_senha', 'senha_provisoria_definida_em'])
        return response

class CustomPasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    template_name = 'login/password_reset_complete.html'

def index_view(request):
    if request.user.is_authenticated:
        return redirect('painel')
    return redirect('login')

@login_required
def painel_view(request):
    hierarquia = request.user.cargo.hierarquia if request.user.cargo else Cargo.HierarquiaChoices.PADRAO

    if request.user.groups.filter(name='DP').exists() or request.user.groups.filter(name='SYSTEM_ADMIN').exists():
        return redirect('administracao:dashboard')
    elif hierarquia in [Cargo.HierarquiaChoices.GERENTE, Cargo.HierarquiaChoices.COORDENADOR, Cargo.HierarquiaChoices.DIRETOR]:
        return redirect('gestor:home')
    else:
        return redirect('colaborador:home')

@login_required
def perfil_view(request):
    context = {
        'usuario': request.user,
        'usuario_tagname': request.user.first_name.split()[0] if request.user.first_name else request.user.username,
    }
    hierarquia = Cargo.objects.get(id=request.user.cargo.id).hierarquia

    if request.htmx:
        return render(request, 'painel/_content_perfil.html', context)
    if request.user.groups.filter(name='DP').exists() or hierarquia == Cargo.HierarquiaChoices.DIRETOR:
        return render(request, 'painel/dp/perfil.html', context)
    if hierarquia in [2, 3]:
        return render(request, 'painel/colaborador/perfil.html', context)
    if hierarquia == 4:
        return render(request, 'painel/colaborador/perfil.html', context)
        
    return redirect('painel')

@require_POST
@login_required
def processar_lote_solicitacoes_view(request):
    user = request.user
    is_dp = user.groups.filter(name='DP').exists()
    is_diretor = user.cargo and user.cargo.hierarquia == Cargo.HierarquiaChoices.DIRETOR
    
    if not (is_dp or is_diretor):
        raise PermissionDenied("Você não possui permissão para executar ações em lote.")

    solicitacao_ids = request.POST.getlist('solicitacoes_ids')
    action = request.GET.get('acao') or request.POST.get('action_lote')

    if not solicitacao_ids:
        return render(request, 'partials/_message_error.html', {'message': 'Nenhuma solicitação foi selecionada.'})
    if action not in ['aprovar', 'recusar']:
        return render(request, 'partials/_message_error.html', {'message': 'Ação de lote inválida.'})

    sucessos = 0
    erros = 0

    for sig_id in solicitacao_ids:
        try:
            solicitacao = Solicitacao.objects.get(id=sig_id)
            if action == 'aprovar':
                services.aprovar_solicitacao(solicitacao, ator=user, request_user=user, detalhes="Aprovado via Painel")
            elif action == 'recusar':
                services.recusar_solicitacao(solicitacao, ator=user, detalhes="Recusado via Painel")
            sucessos += 1
        except Exception:
            erros += 1

    if sucessos > 0:
        msg = f"{sucessos} solicitações processadas com sucesso."
        if erros > 0:
            msg += f" ({erros} ignoradas por restrição de status ou permissão)."
        response = render(request, 'partials/_message_sucess.html', {'message': msg})
    else:
        msg = f"Nenhuma solicitação processada ({erros} falharam por restrição de status ou permissão)."
        response = render(request, 'partials/_message_error.html', {'message': msg})

    response['HX-Trigger'] = 'updateContent'
    return response

@dp_required
def config_view(request):
    config = get_config()
    nome_instituicao = config.nome_instituicao or "FluiDP"
    primary_color = config.primary_color
    secondary_color = config.secondary_color
    emphasis_color = config.emphasis_color
    logo = config.logo.url if config.logo else None

    context = {
        'usuario': request.user,
        'usuario_tagname': request.user.first_name.split()[0] if request.user.first_name else request.user.username,
        'primary_color': primary_color,
        'secondary_color': secondary_color,
        'emphasis_color': emphasis_color,
        'logo': logo,
        'nome_instituicao': nome_instituicao
    }

    if request.htmx:
        return render(request, 'painel/_content_config.html', context)
    return render(request, 'painel/dp/config.html', context)

@dp_required
def save_config_view(request):
    if request.method == 'POST':
        nome_instituicao = request.POST.get('nome_instituicao')
        primary_color = request.POST.get('primary_color')
        secondary_color = request.POST.get('secondary_color')
        emphasis_color = request.POST.get('emphasis_color')
        logo_file = request.FILES.get('logo') or None

        set_config(nome_instituicao, primary_color, secondary_color, emphasis_color, logo_file)
        config = get_config()
        
        context = {
            'primary_color': config.primary_color,
            'secondary_color': config.secondary_color,
            'emphasis_color': config.emphasis_color,
            'logo': config.logo.url if config.logo else None,
            'nome_instituicao': config.nome_instituicao,
            'sucesso': True 
        }

        if request.htmx:
            return render(request, 'painel/_content_config.html', context)
    return redirect('config')

@login_required
def logout_view(request):
    auth_logout(request)
    return redirect('login')

@login_required
def indisponibilidade_view(request):
    context = {
        'usuario': request.user,
        'usuario_tagname': request.user.first_name.split()[0] if request.user.first_name else request.user.username,
    }
    hierarquia = Cargo.objects.get(id=request.user.cargo.id).hierarquia

    if request.htmx:
        return render(request, 'painel/_content_indisponibilidade.html', context)
    if request.user.groups.filter(name='DP').exists() or hierarquia == Cargo.HierarquiaChoices.DIRETOR:
        return render(request, 'painel/dp/indisponibilidade.html', context)
    if hierarquia in [2, 3]:
        return render(request, 'painel/colaborador/indisponibilidade.html', context)
    if hierarquia == 4:
        return render(request, 'painel/colaborador/indisponibilidade.html', context)
    return redirect('painel')

@login_required
def gerar_pdf_solicitacao_view(request, solicitacao_id):
    solicitacao = obter_solicitacao_visivel(request.user, solicitacao_id)
    return render(request, 'pdf/_report_solicitacao.html', _contexto_impressao_solicitacao(request, solicitacao))


def _contexto_impressao_solicitacao(request, solicitacao):
    campos_schema = copy.deepcopy(solicitacao.dados_preenchidos.get('schema', []))
    dados_valores = solicitacao.dados_preenchidos.get('values', {})
    campos_formatados = []
    
    colaboradores_lotacao = {
        str(u.id): f"{u.first_name}".strip() or u.username 
        for u in User.objects.filter(lotacao=solicitacao.colaborador.lotacao)
    }

    for campo in campos_schema:
        nome_campo = campo.get('name')
        if nome_campo == 'colaborador_substituto' and solicitacao.colaborador_secundario_id:
            continue
        valor_bruto = dados_valores.get(nome_campo)
        valor_exibicao = valor_bruto

        if campo.get('type') in ['select', 'radio']:
            if campo.get('options_source') == 'colaboradores_lotacao':
                valor_exibicao = colaboradores_lotacao.get(str(valor_bruto), valor_bruto)
            elif 'options' in campo:
                for opcao in campo['options']:
                    if str(opcao['value']) == str(valor_bruto):
                        valor_exibicao = opcao['label']
                        break
        
        if campo.get('type') == 'checkbox':
            valor_exibicao = "Sim" if valor_bruto else "Não"

        if campo.get('type') == 'date' and valor_bruto:
            try:
                data_obj = datetime.datetime.strptime(valor_bruto, '%Y-%m-%d')
                valor_exibicao = data_obj.strftime('%d/%m/%Y')
            except ValueError:
                pass

        campo['valor_exibicao'] = valor_exibicao
        campos_formatados.append(campo)

    campos_rows = [campos_formatados[i:i+2] for i in range(0, len(campos_formatados), 2)]

    diretor = Cargo.HierarquiaChoices.DIRETOR
    logs = solicitacao.logs.exclude(
        Q(ator__cargo__hierarquia=diretor)
        | Q(acao__contains='DIRETOR')
        | Q(decisao_anulada__ator__cargo__hierarquia=diretor)
        | Q(decisao_anulada__acao__contains='DIRETOR')
    ).select_related('ator__cargo').order_by('data_acao', 'pk')
    usuario = request.user

    context = {
        'solicitacao': solicitacao,
        'campos_rows': campos_rows,
        'logs': logs,
        'exibir_responsavel': usuario.is_staff or usuario.is_superuser
        or (usuario.cargo and usuario.cargo.hierarquia == diretor),
        'data_impressao': timezone.now(), 
        'usuario_impressao': request.user
    }

    return context

def _lotacoes_do_relatorio(user):
    if user.is_adm:
        return Lotacao.objects.all()
    ids = set()
    chefias = Lotacao.objects.filter(
        Q(chefia=user) | Q(chefia_secundaria=user, chefia__isnull=True)
    )
    for lotacao in chefias:
        ids.update(item.pk for item in lotacao.get_descendentes(include_self=True))
    return Lotacao.objects.filter(pk__in=ids)


def _solicitacoes_do_relatorio(user):
    qs = Solicitacao.objects.all()
    if not user.is_adm:
        qs = qs.filter(colaborador__lotacao__in=_lotacoes_do_relatorio(user))
    return qs


@login_required
def relatorio_geral_view(request):
    from .reports import periodo_relatorio, resumir_solicitacoes

    user = request.user
    acesso_global = user.is_adm
    qs = _solicitacoes_do_relatorio(user)
    setores = _lotacoes_do_relatorio(user).order_by('nome_lotacao', 'pk')
    documentos = TipoDocumento.objects.filter(pk__in=qs.values('tipo_documento_id')).order_by('nome_documento', 'pk')
    setor = request.GET.get('setor', '')
    documento = request.GET.get('documento', '')
    if setor:
        if setor == 'sem-lotacao' and acesso_global:
            qs = qs.filter(colaborador__lotacao__isnull=True)
        elif setor.isascii() and setor.isdigit() and len(setor) <= 18:
            qs = qs.filter(colaborador__lotacao_id=setor)
        else:
            qs = qs.none()
    if documento:
        if documento.isascii() and documento.isdigit() and len(documento) <= 18:
            qs = qs.filter(tipo_documento_id=documento)
        else:
            qs = qs.none()

    inicio, fim_exclusivo, periodo = periodo_relatorio(request.GET)
    if inicio is None:
        qs = qs.none()
    else:
        qs = qs.filter(data__gte=inicio, data__lt=fim_exclusivo)
    status_selecionados = services.obter_status_relatorio(
        request.GET.getlist('status'),
        filtro_aplicado=request.GET.get('status_filter_applied') == '1' or 'status' in request.GET,
    )
    qs = qs.filter(status__in=status_selecionados).select_related(
        'colaborador__lotacao', 'tipo_documento'
    ).order_by('pk')
    context = {
        **periodo,
        **resumir_solicitacoes(qs.iterator()),
        'status_choices': Solicitacao.StatusChoices.choices,
        'status_selecionados': status_selecionados,
        'status_descricao': ', '.join(label for value, label in Solicitacao.StatusChoices.choices if value in status_selecionados) or 'Nenhum',
        'escopo_relatorio': 'Todas as lotações' if acesso_global else 'Lotações sob gestão e subordinadas',
        'acesso_global': acesso_global,
        'setores': setores,
        'documentos': documentos,
        'setor_selecionado': setor,
        'documento_selecionado': documento,
        'nome_setor': 'Sem lotação' if setor == 'sem-lotacao' and acesso_global else next(
            (item.nome_lotacao for item in setores if str(item.pk) == setor), '',
        ),
        'nome_documento': next((item.nome_documento for item in documentos if str(item.pk) == documento), ''),
        'data_impressao': timezone.now(),
    }
    return render(request, 'pdf/_report_geral.html', context)


@login_required
def relatorio_colaborador_view(request, colaborador_id=None):
    from .reports import periodo_relatorio

    qs = _solicitacoes_do_relatorio(request.user)
    colaboradores = CustomUser.objects.select_related('lotacao')
    if not request.user.is_adm:
        colaboradores = colaboradores.filter(lotacao__in=_lotacoes_do_relatorio(request.user))
    busca = request.GET.get('q', '').strip()[:100]
    context = {'busca': busca}
    if colaborador_id is None:
        if busca:
            context['resultados'] = colaboradores.annotate(
                nome_busca=Concat('first_name', Value(' '), 'last_name'),
            ).filter(
                Q(nome_busca__icontains=busca)
                | Q(matricula__icontains=busca) | Q(username__icontains=busca),
            ).order_by('first_name', 'pk')[:50]
        return render(request, 'pdf/_report_colaborador.html', context)

    colaborador = get_object_or_404(colaboradores, pk=colaborador_id)
    qs = qs.filter(Q(colaborador=colaborador) | Q(colaborador_secundario=colaborador))
    historico_completo = request.GET.get('periodo', 'todos') == 'todos'
    inicio, fim, periodo = periodo_relatorio(request.GET)
    if not historico_completo:
        qs = qs.filter(data__gte=inicio, data__lt=fim) if inicio is not None else qs.none()
    context.update(periodo)
    context.update(
        colaborador=colaborador, historico_completo=historico_completo,
        solicitacoes=qs.select_related('tipo_documento').order_by('-data', '-pk'),
    )
    if request.GET.get('detalhes') == '1':
        context['detalhes_solicitacoes'] = [
            _contexto_impressao_solicitacao(request, solicitacao)
            for solicitacao in qs.select_related(
                'tipo_documento', 'colaborador__cargo', 'colaborador__lotacao',
                'colaborador_secundario',
            ).order_by('data', 'pk')
        ]
        return render(request, 'pdf/_report_colaborador_completo.html', context)
    return render(request, 'pdf/_report_colaborador.html', context)


@login_required
def relatorio_solicitacao_detalhe_view(request, colaborador_id, solicitacao_id):
    if not request.user.is_adm:
        get_object_or_404(CustomUser.objects.filter(lotacao__in=_lotacoes_do_relatorio(request.user)), pk=colaborador_id)
    get_object_or_404(
        _solicitacoes_do_relatorio(request.user).filter(
            Q(colaborador_id=colaborador_id) | Q(colaborador_secundario_id=colaborador_id),
        ), pk=solicitacao_id,
    )
    return gerar_pdf_solicitacao_view(request, solicitacao_id)

# ==========================================
# VIEWS GENÉRICAS DE SOLICITAÇÕES
# ==========================================

@login_required
def comentar_solicitacao_modal_view(request, solicitacao_id):
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)

    if not solicitacao.can_comment(request.user):
         return render(request, 'partials/_message_error.html', {
             'message': 'Você não tem permissão para adicionar comentários nesta solicitação.'
         })

    if request.method == 'POST':
        comentario = request.POST.get('comentario', '').strip()

        if not comentario:
            return render(request, 'partials/_message_error.html', {'message': 'O comentário não pode estar vazio.'})

        try:
            services.comentar_solicitacao(solicitacao, request.user, comentario)
            msg = mark_safe('Comentário adicionado com sucesso!')
            response = render(request, 'partials/_message_sucess.html', {'message': msg})
            
            response['HX-Trigger'] = 'updateContent' 
            return response
            
        except ValidationError as e:
            return render(request, 'partials/_message_error.html', {'message': str(e)})
        except PermissionError as e:
            return render(request, 'partials/_message_error.html', {'message': str(e)})
        except Exception as e:
            return render(request, 'partials/_message_error.html', {'message': f'Erro ao adicionar comentário: {e}'})

    context = {
        'solicitacao': solicitacao,
        'action_url': reverse('comentar_solicitacao_modal', args=[solicitacao.id])
    }
    return render(request, 'partials/_solicitacao_comment_modal.html', context)

@login_required
def edit_solicitacao_modal_view(request, solicitacao_id):
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)
    user = request.user

    is_autor = solicitacao.colaborador == user
    is_dp = user.groups.filter(name='DP').exists() or user.is_superuser

    pode_editar_como_autor = is_autor and solicitacao.can_edit(user)
    pode_editar_como_dp = is_dp and solicitacao.can_edit_dp(user)

    if not (pode_editar_como_autor or pode_editar_como_dp):
        return render(request, 'partials/_message_error.html', {
            'message': 'Você não tem permissão para editar esta solicitação no status atual.'
        })

    tipo_doc = solicitacao.tipo_documento
    schema = solicitacao.dados_preenchidos.get('schema', tipo_doc.definicao_formulario)

    if request.method == 'POST':
        if pode_editar_como_autor:
            novos_valores = {}
            for campo in schema:
                campo_nome = campo.get('name')
                campo_tipo = campo.get('type')

                if campo_nome:
                    if campo_tipo == 'repeater':
                        lista_final_objetos = []
                        sub_campos = campo.get('sub_fields', [])
                        dados_crus = {}
                        qtd_linhas = 0

                        for sub in sub_campos:
                            chave_post = f"{campo_nome}_{sub['name']}[]"
                            valores_lista = request.POST.getlist(chave_post)
                            dados_crus[sub['name']] = valores_lista
                            if len(valores_lista) > qtd_linhas:
                                qtd_linhas = len(valores_lista)

                        for i in range(qtd_linhas):
                            linha_obj = {}
                            for sub in sub_campos:
                                lista_valores = dados_crus.get(sub['name'], [])
                                valor = lista_valores[i] if i < len(lista_valores) else ""
                                linha_obj[sub['name']] = valor
                            lista_final_objetos.append(linha_obj)

                        novos_valores[campo_nome] = lista_final_objetos
                    else:
                        novos_valores[campo_nome] = request.POST.get(campo_nome)

        elif pode_editar_como_dp:
            novos_valores = {}
            for campo in schema:
                if campo.get('type') == 'calculated':
                    nome_campo = campo.get('name')
                    if nome_campo in request.POST:
                        novos_valores[nome_campo] = request.POST.get(nome_campo)

        try:
            services.editar_solicitacao(
                solicitacao=solicitacao,
                ator=user,
                novos_valores=novos_valores
            )
            
            if pode_editar_como_dp:
                msg = mark_safe('Saldos da solicitação <span class="font-bold">corrigidos</span> com sucesso pelo DP!')
            else:
                msg = mark_safe('Solicitação <span class="font-bold">atualizada</span> com sucesso!')
                
            response = render(request, 'partials/_message_sucess.html', {'message': msg})
            response['HX-Trigger'] = 'updateContent'
            return response
            
        except ValidationError as ve:
            msg_erro = ve.message if hasattr(ve, 'message') else str(ve)
            return render(request, 'partials/_message_error.html', {'message': mark_safe(msg_erro)})
        except PermissionError as pe:
            return render(request, 'partials/_message_error.html', {'message': str(pe)})
        except Exception as e:
            return render(request, 'partials/_message_error.html', {'message': f'Erro ao editar: {e}'})

    # ========================================
    # GET (Preparação do formulário de edição)
    # ========================================
    dados_valores = solicitacao.dados_preenchidos.get('values', {})

    if pode_editar_como_dp and not pode_editar_como_autor:
        campos_formulario = []
        for campo in schema:
            if campo.get('type') == 'calculated':
                campo_name = campo.get('name')
                campo['value'] = dados_valores.get(campo_name)
                campos_formulario.append(campo)
        template_name = 'partials/_dp_solicitacao_edit_form.html'
        
    else:
        campos_formulario = []
        for campo in schema:
            campo_name = campo.get('name')
            campo['value'] = dados_valores.get(campo_name)
            
            # --- CORREÇÃO: Repopular opções dinâmicas para o dropdown na edição ---
            source = campo.get('options_source')
            if source == 'colaboradores_lotacao':
                users = User.objects.filter(
                    lotacao=solicitacao.colaborador.lotacao,
                    is_active=True
                ).exclude(id=solicitacao.colaborador.id).order_by('first_name')
                
                campo['options'] = [
                    {'value': str(u.id), 'label': u.first_name.strip() or u.username}
                    for u in users
                ]
                
            elif source == 'colaboradores_mesmo_cargo':
                users = User.objects.filter(
                    cargo=solicitacao.colaborador.cargo,
                    is_active=True
                ).exclude(id=solicitacao.colaborador.id).order_by('first_name')
                
                campo['options'] = [
                    {'value': str(u.id), 'label': f"{u.first_name} - {u.lotacao.nome_lotacao if u.lotacao else 'Sem Lotação'}"}
                    for u in users
                ]
            # ------------------------------------------------------------------------

            campos_formulario.append(campo)
            
        template_name = 'partials/_solicitacao_edit_form.html'

    context = {
        'solicitacao': solicitacao,
        'tipo_documento': tipo_doc,
        'campos_formulario': campos_formulario,
        'campos_exclusivos_dp': campos_formulario, 
        'action_url': reverse('edit_solicitacao_modal', args=[solicitacao.id])
    }
    return render(request, template_name, context)

@login_required
def cancelar_solicitacao_view(request, solicitacao_id):
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)
    if request.method != 'POST':
        if not solicitacao.can_cancel(request.user):
            raise PermissionDenied('Você não tem permissão para cancelar esta solicitação.')
        return render(request, 'partials/_generic_confirm_modal.html', {
            'modal_title': 'Cancelar solicitação',
            'message': f'Deseja cancelar a solicitação <strong>#{solicitacao.id}</strong>? Esta ação não poderá ser desfeita.',
            'action_url': reverse('cancelar_solicitacao', args=[solicitacao.id]),
            'submit_text': 'Cancelar solicitação',
            'color': 'red',
            'icon_name': 'ban',
        })
    detalhes = request.POST.get('detalhes', '').strip()

    try:
        services.cancelar_solicitacao(solicitacao, request.user, detalhes)
        msg = mark_safe('Solicitação <span class="font-bold">cancelada</span> com sucesso.')
        response = render(request, 'partials/_message_sucess.html', {'message': msg})
        response['HX-Trigger'] = 'updateContent'
        return response
    except ValidationError as e:
        return render(request, 'partials/_message_error.html', {'message': str(e)})
    except PermissionError as e:
        return render(request, 'partials/_message_error.html', {'message': str(e)})
    except Exception as e:
        return render(request, 'partials/_message_error.html', {'message': f"Erro ao cancelar: {e}"})


@require_POST
@login_required
def solicitacao_reverter_status_view(request, solicitacao_id):
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)
    detalhes = request.POST.get('detalhes', '').strip()

    try:
        services.reverter_status_solicitacao(solicitacao, request.user, detalhes)
        msg = mark_safe('Status da solicitação <span class="font-bold">revertido</span> com sucesso.')
        response = render(request, 'partials/_message_sucess.html', {'message': msg})
        response['HX-Trigger'] = 'updateContent'
        return response
    except ValidationError as e:
        return render(request, 'partials/_message_error.html', {'message': str(e)})
    except PermissionError as e:
        return render(request, 'partials/_message_error.html', {'message': str(e)})
    except Exception as e:
        return render(request, 'partials/_message_error.html', {'message': f"Erro ao reverter status: {e}"})
