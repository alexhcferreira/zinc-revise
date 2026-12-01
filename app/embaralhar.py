"""Alternativas embaralhadas na sessão.

O banco guarda a questão sempre na ordem original, com o gabarito original. Cada vez que a questão
entra numa sessão, ela recebe uma ordem sorteada (guardada no item da sessão). O que importa é o
conteúdo da alternativa, não a letra: a mesma resposta pode ser B num dia e D no outro.

A resposta do estudante é traduzida de volta para a letra original antes de corrigir, então
estatísticas, revisão espaçada e histórico continuam iguais.
"""
from __future__ import annotations

import json
import random
import re

LETRAS = "ABCDEFGHIJ"

# alternativas que citam outras alternativas pela letra ou pela posição: embaralhar quebraria a questão
L = r"(?-i:[A-J])"  # letra de alternativa: só maiúscula ("apenas a lei" não é a alternativa A)
RE_CITA_OUTRAS = re.compile(
    rf"\b(alternativas?|letras?|itens)\s+{L}\b"
    r"|\b(todas|nenhuma)\s+(as|das)\s+(alternativas|anteriores|acima|op[çc][õo]es)\b"
    r"|\b(as|das)\s+(alternativas\s+)?anteriores\b"
    rf"|\b{L}\s*(,\s*{L}\s*)*\s+e\s+{L}\b"
    rf"|\b(apenas|somente)\s+(a\s+)?{L}\b",
    re.IGNORECASE,
)

# menções a letras em textos de justificativa ("a alternativa B está errada", "gabarito: C")
RE_MENCAO = re.compile(
    rf"(\b(?:alternativas?|letras?|assertivas?|op[çc][ãa]o|gabarito:?)\s+\(?)({L})(?![A-Za-zÀ-ú])", re.IGNORECASE)


def embaralhavel(alternativas: list[dict]) -> bool:
    """Questões Certo/Errado e alternativas que se referem umas às outras ficam na ordem original."""
    letras = [a["letra"] for a in alternativas]
    if len(alternativas) < 3:
        return False
    if set(letras) <= {"C", "E"}:
        return False
    if letras != list(LETRAS[: len(letras)]):
        return False
    return not any(RE_CITA_OUTRAS.search(a.get("texto", "")) for a in alternativas)


def sortear_ordem(alternativas_json: str, rng: random.Random) -> str:
    """Ordem de apresentação: lista das letras ORIGINAIS na ordem em que aparecem na tela. "" = original."""
    alts = json.loads(alternativas_json or "[]")
    if not embaralhavel(alts):
        return ""
    ordem = [a["letra"] for a in alts]
    rng.shuffle(ordem)
    return json.dumps(ordem)


def mapas(ordem_json: str) -> tuple[dict, dict]:
    """(original -> tela, tela -> original). Vazio quando a questão está na ordem original."""
    if not ordem_json:
        return {}, {}
    ordem = json.loads(ordem_json)
    orig_para_tela = {orig: LETRAS[i] for i, orig in enumerate(ordem)}
    return orig_para_tela, {v: k for k, v in orig_para_tela.items()}


def trocar_mencoes(texto: str, orig_para_tela: dict) -> str:
    if not texto or not orig_para_tela:
        return texto
    return RE_MENCAO.sub(lambda m: m.group(1) + orig_para_tela.get(m.group(2).upper(), m.group(2)), texto)


def apresentar(q: dict, ordem_json: str) -> dict:
    """Versão da questão como aparece na tela: alternativas na ordem sorteada, renomeadas A, B, C…,
    e gabarito, explicações e justificativa com as letras da tela."""
    o2t, _ = mapas(ordem_json)
    if not o2t:
        return q
    q = dict(q)
    por_letra = {a["letra"]: a for a in q["alternativas"]}
    ordem = json.loads(ordem_json)
    q["alternativas"] = [{"letra": o2t[orig], "texto": por_letra[orig]["texto"]} for orig in ordem if orig in por_letra]
    if q.get("gabarito"):
        q["gabarito"] = o2t.get(q["gabarito"], q["gabarito"])
    if q.get("explicacoes"):
        exps = [{**e, "letra": o2t.get(e.get("letra", ""), e.get("letra", ""))} for e in q["explicacoes"]]
        q["explicacoes"] = sorted(exps, key=lambda e: e["letra"])
    if q.get("justificativa"):
        q["justificativa"] = trocar_mencoes(q["justificativa"], o2t)
    if q.get("marcada_no_tec"):
        q["marcada_no_tec"] = ""  # não revela nada da ordem original
    # a explicação guardada na questão foi escrita com as letras originais
    q["explicacao_detalhada"] = ""
    q["embaralhada"] = True
    return q


def para_original(letra_tela: str, ordem_json: str) -> str:
    _, t2o = mapas(ordem_json)
    letra = (letra_tela or "").strip().upper()[:1]
    return t2o.get(letra, letra)


def para_tela(letra_original: str | None, ordem_json: str) -> str | None:
    if letra_original is None:
        return None
    o2t, _ = mapas(ordem_json)
    return o2t.get(letra_original, letra_original)
