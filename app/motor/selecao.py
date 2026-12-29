"""
Férias AI — seleção dos trechos para caber na duração pedida do filme.

Quota por dia (proporcional ao material do dia, mínimo 1 min), bónus para fala, penalização para
planos longos e parados, e pelo menos um trecho de cada classe presente em cada dia.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

MINIMO_DIA_S = 60.0
BONUS_FALA = 0.25
PENALIZACAO_PARADO = 0.15


@dataclass
class Item:
    chave: tuple
    dia: str
    classe: str
    dur: float
    score: float
    fala: float = 0.0
    parado: bool = False      # pertence a um plano longo (> 60 s) quase sem movimento


def _valor(i: Item) -> float:
    return i.score + BONUS_FALA * i.fala - (PENALIZACAO_PARADO if i.parado else 0.0)


def selecionar(itens: list[Item], alvo_s: float | None) -> list[tuple]:
    ordem = [i.chave for i in itens]
    total = sum(i.dur for i in itens)
    if not alvo_s or alvo_s <= 0 or alvo_s >= total:
        return ordem
    por_dia: dict[str, list[Item]] = defaultdict(list)
    for i in itens:
        por_dia[i.dia].append(i)
    dur_dia = {d: sum(i.dur for i in lst) for d, lst in por_dia.items()}
    minimo = {d: min(MINIMO_DIA_S, v) for d, v in dur_dia.items()}
    quota = {d: max(minimo[d], alvo_s * v / total) for d, v in dur_dia.items()}
    fica = {i.chave: i for i in itens}

    def protegido(i: Item) -> bool:
        # último trecho da sua classe nesse dia: só sai se não houver mais nada para tirar
        return sum(1 for j in fica.values() if j.dia == i.dia and j.classe == i.classe) <= 1

    def tirar_do_dia(d: str, limite: float) -> None:
        soma = sum(i.dur for i in fica.values() if i.dia == d)
        while soma > limite:
            cand = [i for i in fica.values() if i.dia == d]
            livres = [i for i in cand if not protegido(i)] or cand
            if len(cand) <= 1:
                return
            pior = min(livres, key=_valor)
            del fica[pior.chave]
            soma -= pior.dur

    for d in por_dia:
        tirar_do_dia(d, quota[d])
    soma = sum(i.dur for i in fica.values())
    while soma > alvo_s:
        dur_atual = defaultdict(float)
        for i in fica.values():
            dur_atual[i.dia] += i.dur
        cand = [i for i in fica.values() if dur_atual[i.dia] - i.dur >= minimo[i.dia] and not protegido(i)]
        if not cand:
            break
        pior = min(cand, key=_valor)
        del fica[pior.chave]
        soma -= pior.dur
    return [k for k in ordem if k in fica]
