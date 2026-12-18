from collections import defaultdict

from django.http import Http404
from django.shortcuts import get_object_or_404

from .models import Cargo, Lotacao, Solicitacao


def tem_acesso_integral(user):
    return (
        user.cargo_id and user.cargo.hierarquia == Cargo.HierarquiaChoices.DIRETOR
    ) or user.groups.filter(name__in=('DP', 'SYSTEM_ADMIN', 'TIC')).exists()


def lotacoes_visiveis_por_chefia(user):
    hierarquia = user.cargo.hierarquia if user.cargo_id else None
    lotacoes = list(Lotacao.objects.select_related(
        'chefia__cargo', 'chefia_secundaria__cargo',
    ).order_by('nome_lotacao', 'pk'))
    subordinadas = defaultdict(list)
    raizes = []
    for lotacao in lotacoes:
        subordinadas[lotacao.lotacao_pai_id].append(lotacao)
        if lotacao.chefia_id == user.pk:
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


def obter_solicitacao_visivel(user, solicitacao_id):
    solicitacao = get_object_or_404(
        Solicitacao.objects.select_related('colaborador'), pk=solicitacao_id,
    )
    if user.pk in (solicitacao.colaborador_id, solicitacao.colaborador_secundario_id):
        return solicitacao
    if solicitacao.aprovador_atual_id == user.pk and solicitacao.status in (
        Solicitacao.StatusChoices.PENDENTE_GESTOR,
        Solicitacao.StatusChoices.PENDENTE_DIRETOR,
    ):
        return solicitacao
    if tem_acesso_integral(user):
        return solicitacao
    if not solicitacao.arquivado and any(
        lotacao.pk == solicitacao.colaborador.lotacao_id
        for lotacao in lotacoes_visiveis_por_chefia(user)
    ):
        return solicitacao
    raise Http404
