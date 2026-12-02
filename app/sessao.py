"""Sessão diária: montagem, respostas e fechamento com a regra adaptativa."""
from __future__ import annotations

import json
import random
from datetime import date, timedelta

from . import config, db, embaralhar, srs
from .questoes import ids_vistos_recentes, questao_publica, srs_cfg


def modo_teste() -> bool:
    return bool(config.get("modo_teste_sessao"))


def sessao_aberta(teste: bool | None = None) -> dict | None:
    """Sessão aberta do modo atual (normal ou teste)."""
    if teste is None:
        teste = modo_teste()
    return db.row("SELECT * FROM sessao WHERE status = 'aberta' AND teste = ? ORDER BY id LIMIT 1", (int(teste),))


def descartar_sessoes_teste() -> None:
    db.get_conn().execute("DELETE FROM sessao WHERE teste = 1")


def topicos_com_questoes() -> list[dict]:
    return db.rows(
        """SELECT t.*, m.nome AS materia FROM topico t JOIN materia m ON m.id = t.materia_id
           WHERE EXISTS (SELECT 1 FROM questao q WHERE q.topico_id = t.id AND q.status = 'ativa')
           ORDER BY m.nome, t.nome""")


def topicos_vencidos(hoje: date | None = None) -> list[dict]:
    hoje = hoje or db.hoje()
    desde = (hoje - timedelta(days=30)).isoformat()
    return db.rows(
        """SELECT t.*, m.nome AS materia,
                  (julianday(?) - julianday(t.proxima_revisao)) AS atraso,
                  (SELECT COUNT(*) FROM sessao_item si JOIN sessao s ON s.id = si.sessao_id
                     WHERE si.topico_id = t.id AND si.correta = 0 AND si.invalidada = 0 AND s.teste = 0 AND s.data >= ?)
                + (SELECT COUNT(*) FROM questao q
                     WHERE q.topico_id = t.id AND q.resultado_no_tec = 'errou' AND q.criado_em >= ?) AS erros_recentes
           FROM topico t JOIN materia m ON m.id = t.materia_id
           WHERE t.proxima_revisao <= ?
           ORDER BY atraso DESC, erros_recentes DESC, t.id""",
        (hoje.isoformat(), desde, desde, hoje.isoformat()),
    )


def escolher_questoes(topico_id: int, n: int, rng: random.Random) -> list[int]:
    """Reais primeiro (o máximo possível); geradas só completam o que faltar.
    Entre as reais: erradas no Tec na frente e, entre elas, as mais difíceis.
    Evita as vistas nas últimas 2 revisões quando há alternativa."""
    qs = db.rows(
        """SELECT q.id, q.origem, q.resultado_no_tec, q.vezes_vista, q.dificuldade,
                  (SELECT COUNT(*) FROM sessao_item si JOIN sessao s ON s.id = si.sessao_id
                    WHERE si.questao_id = q.id AND si.correta = 0 AND si.invalidada = 0 AND s.teste = 0) AS erros,
                  (SELECT COUNT(*) FROM sessao_item si JOIN sessao s ON s.id = si.sessao_id
                    WHERE si.questao_id = q.id AND si.correta = 1 AND si.invalidada = 0 AND s.teste = 0) AS acertos
           FROM questao q WHERE q.topico_id = ? AND q.status = 'ativa'""",
        (topico_id,),
    )
    if not qs:
        return []
    vistos = ids_vistos_recentes(topico_id)
    rng.shuffle(qs)  # desempate aleatório

    def peso_dificuldade(q) -> float:
        # nota do Claude na leitura (1 a 5; sem nota = 3) + o histórico do próprio estudante na revisão
        return (q["dificuldade"] or 3) + 2 * q["erros"] - q["acertos"]

    reais = sorted((q for q in qs if q["origem"] == "real"),
                   key=lambda q: (q["resultado_no_tec"] != "errou", -peso_dificuldade(q), q["vezes_vista"]))
    geradas = sorted((q for q in qs if q["origem"] == "gerada"), key=lambda q: q["vezes_vista"])

    def frescas(lista):
        return [q for q in lista if q["id"] not in vistos]

    def repetidas(lista):
        return [q for q in lista if q["id"] in vistos]

    ordem = frescas(reais) + frescas(geradas) + repetidas(reais) + repetidas(geradas)
    return [q["id"] for q in ordem[:n]]


def montar_sessao(rng: random.Random | None = None) -> dict:
    """Abre a sessão do dia com todos os tópicos vencidos. Se já houver uma aberta, devolve ela."""
    aberta = sessao_aberta()
    if aberta:
        return estado(aberta["id"])
    rng = rng or random.Random()
    if modo_teste():
        return _montar_sessao_teste(rng)
    cfg = srs_cfg()
    vencidos = topicos_vencidos()
    limite = int(cfg["limite_diario"] or 0)
    itens: list[tuple[int, int]] = []
    sem_questoes = []
    usados = 0
    for t in vencidos:
        if limite and usados >= limite:
            break
        n = srs.questoes_por_revisao(t["etapa"], cfg)
        ids = escolher_questoes(t["id"], n, rng)
        if not ids:
            sem_questoes.append(t["id"])
            continue
        itens += [(t["id"], qid) for qid in ids]
        usados += 1
    if not itens:
        return {"sessao": None, "sem_questoes": sem_questoes}
    rng.shuffle(itens)
    with db.tx() as conn:
        sid = conn.execute(
            "INSERT INTO sessao(data, iniciada_em) VALUES(?, ?)", (db.hoje().isoformat(), db.agora())
        ).lastrowid
        _inserir_itens(conn, sid, itens, rng)
    return estado(sid)


def _inserir_itens(conn, sid: int, itens: list[tuple[int, int]], rng: random.Random) -> None:
    """Grava os itens da sessão com a ordem sorteada das alternativas de cada questão."""
    alts = {r["id"]: r["alternativas_json"] for r in db.rows(
        f"SELECT id, alternativas_json FROM questao WHERE id IN ({','.join('?' * len(itens))})",
        tuple(q for _, q in itens))}
    conn.executemany(
        "INSERT INTO sessao_item(sessao_id, topico_id, questao_id, ordem, ordem_alts) VALUES(?, ?, ?, ?, ?)",
        [(sid, tid, qid, i, embaralhar.sortear_ordem(alts.get(qid, "[]"), rng)) for i, (tid, qid) in enumerate(itens)],
    )


def _montar_sessao_teste(rng: random.Random, limite: int = 60) -> dict:
    """Modo de teste: todas as questões ativas, de todos os assuntos, sem olhar a data de revisão."""
    itens = [(q["topico_id"], q["id"]) for q in db.rows(
        "SELECT q.id, q.topico_id FROM questao q WHERE q.status = 'ativa'")]
    if not itens:
        return {"sessao": None, "sem_questoes": []}
    rng.shuffle(itens)
    itens = itens[:limite]
    with db.tx() as conn:
        sid = conn.execute(
            "INSERT INTO sessao(data, iniciada_em, teste) VALUES(?, ?, 1)", (db.hoje().isoformat(), db.agora())
        ).lastrowid
        _inserir_itens(conn, sid, itens, rng)
    return estado(sid)


def estado(sessao_id: int) -> dict:
    s = db.row("SELECT * FROM sessao WHERE id = ?", (sessao_id,))
    if not s:
        return {"sessao": None}
    itens = db.rows(
        """SELECT si.*, t.nome AS topico, t.assunto AS topico_assunto, m.nome AS materia, q.*,
                  si.id AS item_id, q.id AS questao_id
           FROM sessao_item si
           JOIN questao q ON q.id = si.questao_id
           JOIN topico t ON t.id = si.topico_id
           JOIN materia m ON m.id = t.materia_id
           WHERE si.sessao_id = ? ORDER BY si.ordem""",
        (sessao_id,),
    )
    out = []
    for it in itens:
        respondida = it["resposta"] is not None
        q = questao_publica({**it, "id": it["questao_id"]}, com_gabarito=respondida or bool(it["invalidada"]))
        q = embaralhar.apresentar(q, it["ordem_alts"])
        if it["ordem_alts"] and it["explicacao"]:
            q["explicacao_detalhada"] = it["explicacao"]
        out.append({
            "item_id": it["item_id"], "topico_id": it["topico_id"], "topico": it["topico"], "materia": it["materia"],
            "assunto": it["assunto"] or it["topico_assunto"] or "",
            "resposta": embaralhar.para_tela(it["resposta"], it["ordem_alts"]),
            "correta": None if it["correta"] is None else bool(it["correta"]),
            "invalidada": bool(it["invalidada"]), "questao": q,
        })
    resumo = resumo_sessao(sessao_id) if s["status"] == "concluida" else None
    return {"sessao": s, "itens": out, "resumo": resumo}


def responder(item_id: int, resposta: str) -> dict:
    it = db.row(
        """SELECT si.*, s.status AS sessao_status FROM sessao_item si JOIN sessao s ON s.id = si.sessao_id
           WHERE si.id = ?""", (item_id,))
    if not it:
        raise ValueError("Item não encontrado.")
    if it["sessao_status"] != "aberta":
        raise ValueError("A sessão já foi concluída.")
    if it["resposta"] is not None:
        raise ValueError("Questão já respondida.")
    q = db.row("SELECT * FROM questao WHERE id = ?", (it["questao_id"],))
    resposta = embaralhar.para_original(resposta, it["ordem_alts"])  # guarda sempre a letra original
    correta = int(resposta == q["gabarito"])
    db.get_conn().execute(
        "UPDATE sessao_item SET resposta = ?, correta = ?, respondida_em = ? WHERE id = ?",
        (resposta, correta, db.agora(), item_id),
    )
    pub = embaralhar.apresentar(questao_publica(q), it["ordem_alts"])
    if it["ordem_alts"] and it["explicacao"]:
        pub["explicacao_detalhada"] = it["explicacao"]
    return {"correta": bool(correta), "questao": pub}


def pendentes(sessao_id: int) -> int:
    return db.row(
        "SELECT COUNT(*) AS n FROM sessao_item WHERE sessao_id = ? AND resposta IS NULL AND invalidada = 0",
        (sessao_id,),
    )["n"]


def concluir(sessao_id: int) -> dict:
    """Aplica a regra adaptativa a cada tópico da sessão e fecha a sessão."""
    s = db.row("SELECT * FROM sessao WHERE id = ?", (sessao_id,))
    if not s or s["status"] != "aberta":
        raise ValueError("Sessão não está aberta.")
    if pendentes(sessao_id):
        raise ValueError("Ainda há questões sem resposta.")
    if s["teste"]:
        # modo de teste: fecha sem mexer em etapas, datas nem contagem de vezes vista
        db.get_conn().execute("UPDATE sessao SET status = 'concluida', concluida_em = ? WHERE id = ?",
                              (db.agora(), sessao_id))
        return estado(sessao_id)
    cfg = srs_cfg()
    hoje = db.hoje()
    por_topico = db.rows(
        """SELECT si.topico_id, SUM(CASE WHEN si.invalidada = 0 THEN 1 ELSE 0 END) AS total,
                  SUM(CASE WHEN si.invalidada = 0 AND si.correta = 1 THEN 1 ELSE 0 END) AS acertos
           FROM sessao_item si WHERE si.sessao_id = ? GROUP BY si.topico_id""",
        (sessao_id,),
    )
    with db.tx() as conn:
        for p in por_topico:
            t = db.row("SELECT etapa, proxima_revisao FROM topico WHERE id = ?", (p["topico_id"],))
            if not p["total"]:
                continue  # todas invalidadas: o tópico continua vencido para a próxima sessão
            nova, proxima = srs.agendar(hoje, t["etapa"], p["acertos"], p["total"], cfg)
            conn.execute(
                "UPDATE topico SET etapa = ?, proxima_revisao = ?, ultima_revisao = ? WHERE id = ?",
                (nova, proxima.isoformat(), hoje.isoformat(), p["topico_id"]),
            )
            conn.execute(
                """INSERT INTO revisao(topico_id, sessao_id, data, etapa_antes, etapa_depois, acertos, total, proxima)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (p["topico_id"], sessao_id, hoje.isoformat(), t["etapa"], nova, p["acertos"], p["total"],
                 proxima.isoformat()),
            )
        conn.execute(
            """UPDATE questao SET vezes_vista = vezes_vista + 1
               WHERE id IN (SELECT questao_id FROM sessao_item WHERE sessao_id = ? AND invalidada = 0)""",
            (sessao_id,),
        )
        conn.execute("UPDATE sessao SET status = 'concluida', concluida_em = ? WHERE id = ?", (db.agora(), sessao_id))
    return estado(sessao_id)


def resumo_sessao(sessao_id: int) -> dict:
    s = db.row("SELECT teste FROM sessao WHERE id = ?", (sessao_id,))
    if s and s["teste"]:
        revs = db.rows(
            """SELECT si.topico_id, t.nome AS topico, m.nome AS materia, t.etapa AS etapa_antes, t.etapa AS etapa_depois,
                      t.proxima_revisao AS proxima,
                      SUM(CASE WHEN si.invalidada = 0 AND si.correta = 1 THEN 1 ELSE 0 END) AS acertos,
                      SUM(CASE WHEN si.invalidada = 0 THEN 1 ELSE 0 END) AS total
               FROM sessao_item si JOIN topico t ON t.id = si.topico_id JOIN materia m ON m.id = t.materia_id
               WHERE si.sessao_id = ? GROUP BY si.topico_id ORDER BY m.nome, t.nome""", (sessao_id,))
        revs = [r for r in revs if r["total"]]
    else:
        revs = _revisoes(sessao_id)
    return _montar_resumo(sessao_id, revs, bool(s and s["teste"]))


def _revisoes(sessao_id: int) -> list[dict]:
    return db.rows(
        """SELECT r.*, t.nome AS topico, m.nome AS materia FROM revisao r
           JOIN topico t ON t.id = r.topico_id JOIN materia m ON m.id = t.materia_id
           WHERE r.sessao_id = ? ORDER BY m.nome, t.nome""",
        (sessao_id,),
    )


def _montar_resumo(sessao_id: int, revs: list[dict], teste: bool) -> dict:
    acertos = sum(r["acertos"] for r in revs)
    total = sum(r["total"] for r in revs)
    erradas = db.rows(
        """SELECT si.id AS item_id, si.resposta, si.ordem_alts, q.id FROM sessao_item si JOIN questao q ON q.id = si.questao_id
           WHERE si.sessao_id = ? AND si.correta = 0 AND si.invalidada = 0 ORDER BY si.ordem""",
        (sessao_id,),
    )
    return {
        "topicos": revs, "acertos": acertos, "total": total, "teste": teste,
        "pct": round(100 * acertos / total, 1) if total else 0,
        "erradas": [{"item_id": e["item_id"], "resposta": embaralhar.para_tela(e["resposta"], e["ordem_alts"]),
                     "questao_id": e["id"]} for e in erradas],
    }


def proximos_dias(dias: int = 14) -> list[dict]:
    hoje = db.hoje()
    fim = (hoje + timedelta(days=dias)).isoformat()
    cont = {r["d"]: r["n"] for r in db.rows(
        "SELECT proxima_revisao AS d, COUNT(*) AS n FROM topico WHERE proxima_revisao > ? AND proxima_revisao <= ? "
        "GROUP BY proxima_revisao", (hoje.isoformat(), fim))}
    return [{"data": (hoje + timedelta(days=i)).isoformat(), "topicos": cont.get((hoje + timedelta(days=i)).isoformat(), 0)}
            for i in range(1, dias + 1)]


def _json(x):
    return json.dumps(x, ensure_ascii=False)
