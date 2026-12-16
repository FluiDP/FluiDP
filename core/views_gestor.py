from .archiving import filtrar_arquivadas
from urllib import response
from collections import defaultdict
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import render, get_object_or_404, redirect
from django.views.decorators.http import require_POST
from django.urls import reverse
from .models import Cargo, Solicitacao, Lotacao, TipoDocumento
from django.core.paginator import Paginator
from django.contrib.auth import get_user_model
from .decorators import aprovador_required, check_is_aprovador, is_aprovador_solicitacao
from . import services 
from django.utils.safestring import mark_safe
from django.db.models import Q, Count
from django.utils import timezone

CustomUser = get_user_model()

@aprovador_required
def aprovador_painel_view(request):
    return redirect('gestor:dashboard')

@require_POST
@is_aprovador_solicitacao
def aprovar_solicitacao_view(request, solicitacao_id):
    """
    Chama o service.aprovar_solicitacao e retorna feedback visual
    """
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)
    
    try:
        services.aprovar_solicitacao(
            solicitacao, 
            ator=request.user, 
            request_user=request.user
        )
        
        msg = mark_safe('Solicitação <span class="text-slate-600 font-bold">aprovada</span> com sucesso!')
        
        response = render(request, 'partials/_message_sucess.html', {
            'message': msg
        })
        
        response['HX-Trigger'] = 'updateContent'
        
        return response
        
    except (ValidationError, PermissionDenied) as e:
        url_retry = reverse('colaborador:get_solicitacao_detalhes', args=[solicitacao.id])
        
        return render(request, 'partials/_message_error.html', {
            'message': e,
            'url_retry': url_retry
        })
        
    except Exception as e:
        url_retry = reverse('colaborador:get_solicitacao_detalhes', args=[solicitacao.id])
        
        return render(request, 'partials/_message_error.html', {
            'message': f"Erro inesperado: {e}",
            'url_retry': url_retry
        })


@require_POST
@is_aprovador_solicitacao
def recusar_solicitacao_view(request, solicitacao_id):
    """
    Chama o service.recusar_solicitacao e retorna feedback visual
    """
    solicitacao = get_object_or_404(Solicitacao, id=solicitacao_id)
    
    try:
        detalhes = request.POST.get('detalhes', '').strip()
        
        if not detalhes:
            raise ValidationError("A justificativa de recusa é obrigatória.")

        services.recusar_solicitacao(
            solicitacao, 
            ator=request.user, 
            detalhes=detalhes
        )

        msg = mark_safe('Solicitação <span class="text-slate-600 font-bold">recusada</span> com sucesso.')

        response = render(request, 'partials/_message_sucess.html', {
            'message': msg
        })
        
        response['HX-Trigger'] = 'updateContent'
        
        return response
        
    except ValidationError as e:
        url_retry = reverse('colaborador:get_solicitacao_detalhes', args=[solicitacao.id])
        
        msg_erro = e.message if hasattr(e, 'message') else str(e)
        if hasattr(e, 'messages'):
            msg_erro = " ".join(e.messages)

        return render(request, 'partials/_message_error.html', {
            'message': msg_erro,
            'url_retry': url_retry
        })
        
    except Exception as e:
        url_retry = reverse('colaborador:get_solicitacao_detalhes', args=[solicitacao.id])
        
        return render(request, 'partials/_message_error.html', {
            'message': f"Erro ao recusar: {e}",
            'url_retry': url_retry
        })

@aprovador_required
def gestor_dashboard_view(request):
    user = request.user

    # Identificar todas as lotações que o usuário é gestor (direto ou secundário) para os KPIs de equipe
    q_minhas_lotacoes = Lotacao.objects.filter(
        Q(chefia=user) |
        (
            Q(chefia__isnull=True) &
            Q(chefia_secundaria=user)
        )
    )

    minhas_lotacoes = set()
    for lotacao in q_minhas_lotacoes:
        minhas_lotacoes.add(lotacao)
        descendentes = lotacao.get_descendentes(include_self=True)
        minhas_lotacoes.update(descendentes)
        
    minha_equipe = CustomUser.objects.filter(
        lotacao__in=minhas_lotacoes,
        is_active=True
    )
    
    # ----------------------------------------------------------------------------------
    # UTILIZANDO A FUNÇÃO INTELIGENTE DO SERVICE PARA PEGAR PENDÊNCIAS
    # ----------------------------------------------------------------------------------
    solicitacoes_pendentes = services.obter_pendencias_do_usuario(user)

    # KPI 1: Pendências na minha mesa
    pendencias_comigo = solicitacoes_pendentes.count()

    is_diretor = request.user.cargo and request.user.cargo.hierarquia == Cargo.HierarquiaChoices.DIRETOR

    # Define a query base para os KPIs 2, 3 e 5 com base no nível hierárquico
    if is_diretor:
        q_kpi_base = Solicitacao.objects.all()
    else:
        q_kpi_base = Solicitacao.objects.filter(colaborador__in=minha_equipe)

    # KPI 2: Aguardando DP (Tanto os pendentes no DP, quanto os que aguardam lançamento)
    em_lancamento = q_kpi_base.filter(
        status__in=[Solicitacao.StatusChoices.PENDENTE_DP, Solicitacao.StatusChoices.LANCAMENTO]
    ).count()

    # KPI 3: Travados no Substituto
    travados_substituto = q_kpi_base.filter(
        status=Solicitacao.StatusChoices.PENDENTE_ACEITE_SECUNDARIO
    ).count()

    # KPI 5: Distribuição por Tipo (Gráfico)
    ranking_query = q_kpi_base.values('tipo_documento__nome_documento') \
        .annotate(total=Count('id')) \
        .order_by('-total')

    ranking_labels = [item['tipo_documento__nome_documento'] for item in ranking_query]
    ranking_data = [item['total'] for item in ranking_query]

    context = {
        'usuario': user,
        'usuario_tagname': request.user.first_name.split()[0] if request.user.first_name else request.user.username,
        'is_aprovador': True,
        'kpi_pendencias': pendencias_comigo,
        'kpi_lancamento_dp': em_lancamento,
        'kpi_travados': travados_substituto,
        'distribuicao_tipos': ranking_query,
        'solicitacoes_pendentes': solicitacoes_pendentes,
        'ranking_labels': ranking_labels,
        'ranking_data': ranking_data,
        'active_link': 'dashboard',
    }

    if request.htmx:
        return render(request, 'painel/gestor/_content_dashboard.html', context)

    return render(request, 'painel/gestor/dashboard.html', context)

def _lotacoes_visiveis_na_listagem(lotacoes, usuario, hierarquia):
    subordinadas = defaultdict(list)
    raizes = []
    for lotacao in lotacoes:
        subordinadas[lotacao.lotacao_pai_id].append(lotacao)
        if lotacao.chefia_id == usuario.pk:
            raizes.append(lotacao)

    visiveis = {lotacao.pk for lotacao in raizes}
    abertas = raizes.copy()
    while abertas:
        lotacao = abertas.pop()
        for filha in subordinadas[lotacao.pk]:
            if filha.pk in visiveis:
                continue
            chefia = next((
                pessoa for pessoa in (filha.chefia, filha.chefia_secundaria)
                if pessoa and pessoa.is_active and not pessoa.is_ausente
            ), None)
            if chefia and (
                hierarquia is None or not chefia.cargo_id or chefia.cargo.hierarquia <= hierarquia
            ):
                continue
            visiveis.add(filha.pk)
            abertas.append(filha)
    return [lotacao for lotacao in lotacoes if lotacao.pk in visiveis]


@login_required(login_url='login')
def gestor_solicitacoes_view(request):
    search_query = request.GET.get('q', '')
    status_filter = request.GET.get('status', '')
    documento_filter = request.GET.get('documento', '')
    lotacao_filter = request.GET.get('lotacao', '')
    data_inicio = request.GET.get('data_inicio', '')
    data_fim = request.GET.get('data_fim', '')
    page_number = request.GET.get('page')

    usuario = request.user
    hierarquia = usuario.cargo.hierarquia if usuario.cargo_id else None
    lotacoes = Lotacao.objects.order_by('nome_lotacao', 'pk')
    solicitacoes_list = Solicitacao.objects.all()
    acesso_total = hierarquia == Cargo.HierarquiaChoices.DIRETOR or usuario.groups.filter(
        name__in=('DP', 'SYSTEM_ADMIN', 'TIC'),
    ).exists()
    if not acesso_total:
        lotacoes = _lotacoes_visiveis_na_listagem(
            lotacoes.select_related('chefia__cargo', 'chefia_secundaria__cargo'),
            usuario, hierarquia,
        )
        if not lotacoes and not check_is_aprovador(request):
            raise PermissionDenied
        solicitacoes_list = solicitacoes_list.filter(colaborador__lotacao__in=lotacoes)

    solicitacoes_list, archive_context = filtrar_arquivadas(solicitacoes_list, request)

    if search_query:
        solicitacoes_list = solicitacoes_list.filter(
            Q(id__icontains=search_query) |
            Q(colaborador__first_name__icontains=search_query) |
            Q(colaborador_secundario__first_name__icontains=search_query) |
            Q(colaborador_secundario__last_name__icontains=search_query) |
            Q(colaborador_secundario__username__icontains=search_query) |
            Q(tipo_documento__nome_documento__icontains=search_query)
        )

    
    if status_filter:
        solicitacoes_list = solicitacoes_list.filter(status=status_filter)
        
    if documento_filter:
        solicitacoes_list = solicitacoes_list.filter(tipo_documento_id=documento_filter)

    if lotacao_filter:
        solicitacoes_list = solicitacoes_list.filter(colaborador__lotacao_id=lotacao_filter)

    if data_inicio:
        solicitacoes_list = solicitacoes_list.filter(data__date__gte=data_inicio)
        
    if data_fim:
        solicitacoes_list = solicitacoes_list.filter(data__date__lte=data_fim)

    
    tipos_documento = TipoDocumento.objects.filter(arquivado=False).order_by('nome_documento')
    status_choices = Solicitacao.StatusChoices.choices

    query_params = request.GET.copy()
    if 'page' in query_params:
        del query_params['page']
    
    url_params = f"&{query_params.urlencode()}" if query_params else ""

    sort_param = request.GET.get('sort', '-data')
    campos_permitidos = [
        'data', '-data', 
        'colaborador__first_name', '-colaborador__first_name',
        'tipo_documento__nome_documento', '-tipo_documento__nome_documento',
        'status', '-status',
        'colaborador__lotacao__nome_lotacao', '-colaborador__lotacao__nome_lotacao'
    ]
    
    if sort_param not in campos_permitidos:
        sort_param = '-data'

    solicitacoes_list = solicitacoes_list.select_related('colaborador_secundario').order_by(sort_param, 'pk')

    paginator = Paginator(solicitacoes_list, 15)
    page_obj = paginator.get_page(page_number)

    context = {
        **archive_context,
        'usuario': request.user,
        'usuario_tagname': request.user.first_name.split()[0] if request.user.first_name else request.user.username,
        'is_aprovador': True,
        'solicitacoes': page_obj,
        'num_pages': paginator.num_pages,
        'active_link': 'solicitacoes',
        'search_query': search_query,
        'status_filter': status_filter,
        'documento_filter': documento_filter,
        'lotacao_filter': lotacao_filter,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'tipos_documento': tipos_documento,
        'lotacoes': lotacoes,
        'status_choices': status_choices,
        'url_params': url_params,
        'current_sort': sort_param,
    }

    if request.htmx:
        return render(request, 'painel/gestor/_content_solicitacoes.html', context)
    
    return render(request, 'painel/gestor/solicitacoes.html', context)
