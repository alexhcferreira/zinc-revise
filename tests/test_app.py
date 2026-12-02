"""Testes do ZincRevise. A IA é substituída por respostas fixas (nenhuma chamada real ao Claude)."""
from __future__ import annotations

import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ZINC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ZINC_HOJE", "2026-11-23")
    from app import db

    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    db.reset_thread_conn()
    db.init_db()
    from app import auth, jobs

    auth.garantir_senha()
    jobs._parar.clear()  # outro teste pode ter encerrado o worker
    yield tmp_path
    db.reset_thread_conn()


def letra_na_tela(item_id: int, letra_original: str | None = None) -> str:
    """Letra que aparece na tela para a alternativa certa (ou para letra_original) desse item da sessão."""
    from app import db, embaralhar

    it = db.row("SELECT si.ordem_alts, q.gabarito FROM sessao_item si JOIN questao q ON q.id = si.questao_id "
                "WHERE si.id = ?", (item_id,))
    return embaralhar.para_tela(letra_original or it["gabarito"], it["ordem_alts"])


# ---------------------------------------------------------------------------
# Regras puras
# ---------------------------------------------------------------------------

CFG = {"intervalos": [1, 3, 7, 15, 30, 60], "intervalo_manutencao": 30, "limiar_avancar": 80, "limiar_repetir": 50,
       "questoes_primeira": 3, "questoes_demais": 5}


def test_escada_completa_ate_manutencao():
    from app import srs

    d = date(2026, 1, 1)
    etapa = 0
    vistos = []
    for _ in range(9):
        etapa, prox = srs.agendar(d, etapa, 5, 5, CFG)
        vistos.append(((prox - d).days, etapa))
        d = prox
    # 3, 7, 15, 30, 60 e depois manutenção a cada 30 dias para sempre
    assert [v[0] for v in vistos] == [3, 7, 15, 30, 60, 30, 30, 30, 30]
    assert vistos[-1][1] == 6


def test_regra_adaptativa():
    from app import srs

    d = date(2026, 1, 1)
    assert srs.agendar(d, 3, 4, 5, CFG) == (4, d + timedelta(days=30))   # 80% avança
    assert srs.agendar(d, 3, 3, 5, CFG) == (3, d + timedelta(days=15))   # 60% repete
    assert srs.agendar(d, 3, 2, 5, CFG) == (0, d + timedelta(days=1))    # 40% volta para a etapa 0, 1 dia
    assert srs.agendar(d, 6, 5, 5, CFG) == (6, d + timedelta(days=30))   # manutenção continua


def test_questoes_por_revisao():
    from app import srs

    assert srs.questoes_por_revisao(0, CFG) == 3
    assert srs.questoes_por_revisao(2, CFG) == 5


# ---------------------------------------------------------------------------
# Leis
# ---------------------------------------------------------------------------

TEXTO_LEI = """CONSTITUIÇÃO DA REPÚBLICA FEDERATIVA DO BRASIL
Art. 5º Todos são iguais perante a lei, sem distinção de qualquer natureza:
I - homens e mulheres são iguais em direitos e obrigações, nos termos desta Constituição;
XI - a casa é asilo inviolável do indivíduo, ninguém nela podendo penetrar sem consentimento do morador, salvo em caso
de flagrante delito ou desastre, ou para prestar socorro, ou, durante o dia, por determinação judicial;
§ 1º As normas definidoras dos direitos e garantias fundamentais têm aplicação imediata.
Art. 6º São direitos sociais a educação, a saúde.
Parágrafo único. Todo brasileiro em situação de vulnerabilidade social terá direito a uma renda básica familiar.
Art. 37. A administração pública direta e indireta obedecerá aos princípios de legalidade:
II - a investidura em cargo ou emprego público depende de aprovação prévia em concurso público;
a) primeira alínea;
Art. 1.000. Artigo grande.
"""


def test_divide_dispositivos():
    from app import leis

    d = leis.dividir_dispositivos(TEXTO_LEI)
    chaves = [x["chave"] for x in d]
    assert chaves == ["5", "5|I", "5|XI", "5|P1", "6", "6|PU", "37", "37|II", "37|II|a", "1000"]
    xi = next(x for x in d if x["chave"] == "5|XI")
    assert "flagrante delito" in xi["texto"]  # continuação de linha juntada
    assert xi["referencia"] == "art. 5º, XI"


@pytest.mark.parametrize("ref,esperado", [
    ("CF/88, art. 5º, XI", ("cf88", "5|XI")),
    ("CF, art. 5º, § 1º", ("cf", "5|P1")),
    ("CPC, art. 219, parágrafo único", ("cpc", "219|PU")),
    ("art. 37, II, alínea a, CF/88", ("cf88", "37|II|a")),
    ("Lei 8.112/90, art. 10", ("lei811290", "10")),
])
def test_parse_referencia(ref, esperado):
    from app import leis

    assert leis.parse_referencia(ref) == esperado


def test_texto_base_marca_dispositivo(app_env):
    from app import db, leis, questoes

    leis.importar_lei("Constituição Federal", "CF/88", app_env / "cf.pdf", TEXTO_LEI)
    r = questoes.salvar_real({
        "materia": "Direito Constitucional", "lei_seca": True, "topico": "Art. 5º, XI – domicílio",
        "dispositivo_ref": "CF, art. 5º, XI", "enunciado": "Sobre a casa…",
        "alternativas": [{"letra": "A", "texto": "x"}, {"letra": "B", "texto": "y"}],
        "situacao": "errou", "marcada": "A", "gabarito": "B",
    })
    t = db.row("SELECT * FROM topico WHERE id = ?", (r["topico_id"],))
    assert t["lei_id"] and t["dispositivo_chave"] == "5|XI"
    tb = leis.texto_base(t)
    assert ">>> XI - a casa é asilo inviolável" in tb
    assert "Art. 5º Todos são iguais" in tb


# ---------------------------------------------------------------------------
# Fluxo completo com a IA simulada
# ---------------------------------------------------------------------------

def _q(i, gab="A"):
    return {"enunciado": f"Questão gerada {i}", "alternativas": [{"letra": l, "texto": f"alt {l}"} for l in "ABCDE"],
            "gabarito": gab, "justificativa": "art. 5º", "dispositivo_ref": "art. 5º, XI",
            "explicacoes_erradas": [{"letra": "B", "motivo": "troca"}], "trecho_base": "a casa é asilo"}


def test_fluxo_cadastro_geracao_sessao(app_env, monkeypatch):
    from app import db, ia, jobs, questoes, sessao

    chamadas = []

    def falso_gerar(ctx, modo=None):
        chamadas.append(ctx)
        return {"gabaritos": [{"questao_id": i, "gabarito": "C", "justificativa": "conferido"} for i in ctx["conferir"]],
                "questoes": [_q(i) for i in range(ctx["n_gerar"])], "fonte_externa": False, "fontes": ""}

    monkeypatch.setattr(ia, "gerar_banco", falso_gerar)

    base = {"materia": "Direito Constitucional", "lei_seca": True, "topico": "Art. 5º, XI", "dispositivo_ref": "",
            "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    r1 = questoes.salvar_real({**base, "enunciado": "Q1", "situacao": "errou", "marcada": "A", "gabarito": "B"})
    r2 = questoes.salvar_real({**base, "enunciado": "Q2", "situacao": "nao_respondeu", "gabarito": "D"})
    assert r1["topico_novo"] and not r2["topico_novo"]
    tid = r1["topico_id"]
    t = db.row("SELECT * FROM topico WHERE id = ?", (tid,))
    assert t["etapa"] == 0 and t["proxima_revisao"] == "2026-11-24"

    # nada é gerado automaticamente
    assert db.row("SELECT COUNT(*) AS n FROM questao WHERE origem = 'gerada'")["n"] == 0

    jobs.enfileirar_geracao()
    assert jobs.ciclo() is True
    ctx = chamadas[0]
    assert ctx["n_gerar"] == 3          # padrão 5: 2 reais + 3 geradas
    assert ctx["conferir"] == [r2["questao_id"]]
    q2 = db.row("SELECT * FROM questao WHERE id = ?", (r2["questao_id"],))
    assert q2["gabarito"] == "C" and q2["gabarito_origem"] == "claude_conferido"
    assert db.row("SELECT COUNT(*) AS n FROM questao WHERE origem = 'gerada'")["n"] == 3
    assert db.row("SELECT COUNT(*) AS n FROM questao WHERE origem = 'real' AND no_banco = 0")["n"] == 0

    # amanhã: sessão com 3 questões (primeira revisão), mirando metade reais
    os.environ["ZINC_HOJE"] = "2026-11-24"
    st = sessao.montar_sessao(random.Random(1))
    itens = st["itens"]
    assert len(itens) == 3
    assert sum(1 for i in itens if i["questao"]["origem"] == "real") == 2
    assert all("gabarito" not in i["questao"] for i in itens)  # gabarito escondido antes de responder

    # nova sessão não é criada enquanto houver uma aberta
    assert sessao.montar_sessao()["sessao"]["id"] == st["sessao"]["id"]

    # responde tudo certo
    for it in itens:
        sessao.responder(it["item_id"], letra_na_tela(it["item_id"]))
    fim = sessao.concluir(st["sessao"]["id"])
    assert fim["resumo"]["pct"] == 100
    t = db.row("SELECT * FROM topico WHERE id = ?", (tid,))
    assert t["etapa"] == 1 and t["proxima_revisao"] == "2026-11-27"

    # novo erro no Tec num tópico existente: volta para a etapa 0 (revisão em 1 dia)
    r3 = questoes.salvar_real({**base, "enunciado": "Q3", "situacao": "errou", "marcada": "C", "gabarito": "E"})
    assert r3["voltou_etapa_0"]
    t = db.row("SELECT * FROM topico WHERE id = ?", (tid,))
    assert t["etapa"] == 0 and t["proxima_revisao"] == "2026-11-25"
    # acerto no Tec não mexe na etapa
    r4 = questoes.salvar_real({**base, "enunciado": "Q4", "situacao": "acertou", "marcada": "A", "gabarito": "A"})
    assert not r4["voltou_etapa_0"]


def test_topico_sem_banco_usa_reais_e_sem_questoes_fica_fora(app_env):
    from app import db, questoes, sessao

    base = {"lei_seca": False, "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    questoes.salvar_real({**base, "materia": "Língua Portuguesa", "topico": "Crase", "enunciado": "Q",
                          "situacao": "errou", "marcada": "A", "gabarito": "B"})
    # tópico vazio vencido
    mid = questoes.obter_ou_criar_materia("Matemática", False)
    tid_vazio, _ = questoes.obter_ou_criar_topico(mid, "Regra de três", "")
    os.environ["ZINC_HOJE"] = "2026-11-24"
    st = sessao.montar_sessao(random.Random(2))
    assert len(st["itens"]) == 1 and st["itens"][0]["questao"]["origem"] == "real"
    assert db.row("SELECT proxima_revisao FROM topico WHERE id = ?", (tid_vazio,))["proxima_revisao"] == "2026-11-24"


def test_invalidada_nao_conta(app_env, monkeypatch):
    from app import db, questoes, sessao

    base = {"materia": "Direito Penal", "lei_seca": True, "topico": "Art. 121", "dispositivo_ref": "",
            "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    for i in range(3):
        questoes.salvar_real({**base, "enunciado": f"Q{i}", "situacao": "errou", "marcada": "A", "gabarito": "B"})
    os.environ["ZINC_HOJE"] = "2026-11-24"
    st = sessao.montar_sessao(random.Random(3))
    itens = st["itens"]
    questoes.invalidar(itens[0]["questao"]["id"], "ambígua")
    sessao.responder(itens[1]["item_id"], letra_na_tela(itens[1]["item_id"]))
    sessao.responder(itens[2]["item_id"], letra_na_tela(itens[2]["item_id"]))
    fim = sessao.concluir(st["sessao"]["id"])
    assert fim["resumo"]["total"] == 2 and fim["resumo"]["acertos"] == 2
    assert db.row("SELECT status FROM questao WHERE id = ?", (itens[0]["questao"]["id"],))["status"] == "invalidada"


def test_api_login_bloqueio_e_rotas(app_env, monkeypatch):
    from fastapi.testclient import TestClient

    from app import jobs
    from app.main import app

    monkeypatch.setattr(jobs, "iniciar_worker", lambda: None)
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/api/painel").status_code == 401
        assert c.post("/api/login", json={"senha": "9993"}).status_code == 200
        assert c.get("/api/painel").status_code == 200
        r = c.get("/api/config").json()
        assert "api_key" not in r and r["modo_ia"] == "assinatura"
        c.put("/api/config", json={"api_key": "sk-ant-api03-abcdefghijklmnop1234"})
        r = c.get("/api/config").json()
        assert r["api_key_mascarada"] == "sk-ant-…1234" and "abcdefghij" not in str(r)
        assert c.get("/api/estatisticas").status_code == 200
        assert c.get("/").status_code == 200
        c.post("/api/logout")
        for _ in range(3):
            assert c.post("/api/login", json={"senha": "0000"}).status_code == 401
        r = c.post("/api/login", json={"senha": "9993"})
        assert r.status_code == 429  # bloqueado por 1 h mesmo com a senha certa
        # o bloqueio é por endereço: outro aparelho continua conseguindo entrar
        r = c.post("/api/login", json={"senha": "9993"}, headers={"X-Forwarded-For": "100.64.0.9"})
        assert r.status_code == 200


def test_assinatura_remove_api_key_do_ambiente(monkeypatch):
    from app import ia

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    env = ia._ambiente_assinatura()
    assert "ANTHROPIC_API_KEY" not in env


def test_estatisticas_por_materia(app_env):
    from app import questoes, stats

    base = {"lei_seca": True, "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"], "dispositivo_ref": ""}
    questoes.salvar_real({**base, "materia": "Direito Penal", "topico": "Art. 121", "enunciado": "a", "situacao": "errou", "marcada": "A", "gabarito": "B"})
    questoes.salvar_real({**base, "materia": "Direito Penal", "topico": "Art. 155", "enunciado": "b", "situacao": "acertou", "marcada": "B", "gabarito": "B"})
    r = stats.estatisticas("2026-11-01", "2099-12-31", fonte="tec")
    assert r["geral"]["resolvidas"] == 2 and r["geral"]["acertos"] == 1
    assert r["materias"][0]["sigla"] == "DP" and len(r["materias"][0]["topicos"]) == 2
    assert stats.sigla_materia("Direito Processual Civil") == "DPC"


def test_modo_teste_nao_mexe_na_revisao(app_env):
    from app import config, db, questoes, sessao, stats

    base = {"materia": "Direito Penal (Parte Geral)", "lei_seca": True, "assunto": "Do Crime (arts. 13 a 25)",
            "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    for i in range(3):
        questoes.salvar_real({**base, "enunciado": f"Q{i}", "situacao": "acertou", "marcada": "A", "gabarito": "A"})
    t = db.row("SELECT * FROM topico")
    assert t["nome"] == "Do Crime (arts. 13 a 25)"
    assert db.row("SELECT tema FROM materia")["tema"] == "Direito Penal"
    antes = (t["etapa"], t["proxima_revisao"])

    # hoje nada vence (primeira revisão é amanhã), mas o modo de teste traz todas as questões
    assert sessao.montar_sessao()["sessao"] is None
    config.set("modo_teste_sessao", True)
    st = sessao.montar_sessao(random.Random(1))
    assert st["sessao"]["teste"] == 1 and len(st["itens"]) == 3
    for it in st["itens"]:
        sessao.responder(it["item_id"], "B")
    fim = sessao.concluir(st["sessao"]["id"])
    assert fim["resumo"]["teste"] and fim["resumo"]["total"] == 3
    t = db.row("SELECT * FROM topico")
    assert (t["etapa"], t["proxima_revisao"]) == antes
    assert db.row("SELECT SUM(vezes_vista) AS n FROM questao")["n"] == 0
    assert stats.estatisticas("2026-11-01", "2099-12-31", fonte="app")["geral"]["resolvidas"] == 0

    # desligar volta ao normal e descarta as sessões de teste
    config.set("modo_teste_sessao", False)
    sessao.descartar_sessoes_teste()
    assert db.row("SELECT COUNT(*) AS n FROM sessao")["n"] == 0


def test_migracao_topico_vira_assunto(app_env):
    from app import config, db, questoes

    mid = questoes.obter_ou_criar_materia("Direito Administrativo (Doutrina e Leis Federais)", True)
    db.get_conn().execute("UPDATE materia SET tema = '' WHERE id = ?", (mid,))
    a, _ = questoes.obter_ou_criar_topico(mid, "Art. 1º – dolo", "", "Dos Atos de Improbidade")
    b, _ = questoes.obter_ou_criar_topico(mid, "Art. 9º – enriquecimento", "", "Dos Atos de Improbidade")
    for tid in (a, b):
        db.get_conn().execute(
            "INSERT INTO questao(topico_id, origem, enunciado, alternativas_json, criado_em) VALUES(?, 'real', 'x', '[]', 'x')",
            (tid,))
    config.set("migr_assunto_v1", False)
    questoes.migrar_assuntos()
    ts = db.rows("SELECT * FROM topico")
    assert len(ts) == 1 and ts[0]["nome"] == "Dos Atos de Improbidade"
    assert db.row("SELECT COUNT(*) AS n FROM questao WHERE topico_id = ?", (ts[0]["id"],))["n"] == 2
    assert db.row("SELECT tema FROM materia")["tema"] == "Direito Administrativo"


def test_quantidade_conta_reais_primeiro(app_env, monkeypatch):
    from app import ia, jobs, questoes

    chamadas = []
    monkeypatch.setattr(ia, "gerar_banco", lambda ctx, modo=None: chamadas.append(ctx) or
                        {"gabaritos": [], "questoes": [_q(i) for i in range(ctx["n_gerar"])], "fonte_externa": False, "fontes": ""})
    base = {"materia": "Direito Penal (Parte Geral)", "lei_seca": True, "assunto": "Do Crime",
            "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    for i in range(5):
        r = questoes.salvar_real({**base, "enunciado": f"Q{i}", "situacao": "errou", "marcada": "A", "gabarito": "B"})
    jobs.enfileirar_geracao(r["topico_id"], quantidade=15)
    jobs.ciclo()
    assert chamadas[0]["n_gerar"] == 10          # 15 pedidas: 5 reais + 10 geradas
    assert questoes.situacao_banco(r["topico_id"])["novas"] == 0

    chamadas.clear()
    questoes.salvar_real({**base, "enunciado": "Q9", "situacao": "errou", "marcada": "A", "gabarito": "B"})
    jobs.enfileirar_geracao(r["topico_id"], quantidade=4)
    jobs.ciclo()
    assert not chamadas                           # 6 reais já cobrem as 4 pedidas: não gera nada


def test_sessao_prefere_reais_erradas_e_dificeis(app_env):
    import random

    from app import db, questoes, sessao

    base = {"materia": "Língua Portuguesa (Português)", "lei_seca": False, "assunto": "Verbos",
            "alternativas": [{"letra": l, "texto": l} for l in "ABCDE"]}
    ids = {}
    for nome, sit, dif in [("acertou_dificil", "acertou", 5), ("errou_facil", "errou", 1),
                           ("errou_dificil", "errou", 5), ("errou_sem_nota", "errou", None),
                           ("acertou_facil", "acertou", 1)]:
        r = questoes.salvar_real({**base, "enunciado": nome, "situacao": sit, "marcada": "A",
                                  "gabarito": "A" if sit == "acertou" else "B", "dificuldade": dif})
        ids[nome] = r["questao_id"]
    tid = r["topico_id"]
    with db.tx() as conn:  # uma gerada no banco: não deve entrar enquanto houver reais
        conn.execute("""INSERT INTO questao(topico_id, origem, enunciado, alternativas_json, gabarito, gabarito_origem,
                        no_banco, criado_em) VALUES(?, 'gerada', 'g', '[]', 'A', 'claude', 1, ?)""", (tid, db.agora()))
    escolhidas = sessao.escolher_questoes(tid, 5, random.Random(1))
    assert escolhidas == [ids["errou_dificil"], ids["errou_sem_nota"], ids["errou_facil"],
                          ids["acertou_dificil"], ids["acertou_facil"]]
    # com mais vagas do que reais, a gerada completa
    assert len(sessao.escolher_questoes(tid, 6, random.Random(1))) == 6


def test_numeros_de_artigo_e_blocos():
    from app import leis

    texto = ("Art. 1.234 Com ponto.\nArt. 1235 Sem ponto.\nArt. 1248-A Com letra.\n"
             "Art. 1249 Fim.\nArt. 1º Transitória.\n")
    d = [x["chave"] for x in leis.dividir_dispositivos(texto) if x["nivel"] == "artigo"]
    assert d == ["1234", "1235", "1248-A", "1249", "1@2"]
    assert leis.parse_referencia("NSCGJ, art. 1235") == ("nscgj", "1235")
    assert leis.parse_referencia("CPC, art. 1.026") == ("cpc", "1026")


def test_alternativas_embaralhadas_sem_mudar_o_banco(app_env):
    import json

    from app import db, embaralhar, questoes, sessao

    base = {"materia": "Matemática", "lei_seca": False, "assunto": "Porcentagem", "situacao": "errou", "marcada": "A"}
    alts = [{"letra": l, "texto": t} for l, t in zip("ABCDE", ["61", "62", "63", "64", "65"])]
    for i in range(5):
        questoes.salvar_real({**base, "enunciado": f"Quanto é? {i}", "alternativas": alts, "gabarito": "C"})
    antes = db.rows("SELECT id, alternativas_json, gabarito FROM questao ORDER BY id")

    os.environ["ZINC_HOJE"] = "2026-11-24"
    st = sessao.montar_sessao(random.Random(7))
    itens = st["itens"]
    ordens = [db.row("SELECT ordem_alts FROM sessao_item WHERE id = ?", (it["item_id"],))["ordem_alts"] for it in itens]
    assert all(ordens) and len(set(ordens)) > 1          # cada questão com sua ordem sorteada
    for it in itens:
        # "63" continua sendo a resposta, mas a letra na tela muda conforme a ordem sorteada
        textos = [a["texto"] for a in it["questao"]["alternativas"]]
        assert sorted(textos) == ["61", "62", "63", "64", "65"]
        letra_63 = it["questao"]["alternativas"][textos.index("63")]["letra"]
        r = sessao.responder(it["item_id"], letra_63)
        assert r["correta"] and r["questao"]["gabarito"] == letra_63
    # o banco guarda a resposta com a letra ORIGINAL e a questão continua idêntica
    assert {x["resposta"] for x in db.rows("SELECT resposta FROM sessao_item")} == {"C"}
    assert db.rows("SELECT id, alternativas_json, gabarito FROM questao ORDER BY id") == antes
    fim = sessao.concluir(st["sessao"]["id"])
    assert fim["resumo"]["pct"] == 100

    # item antigo (sem ordem sorteada) aparece na ordem original
    q = questoes.questao_publica(db.row("SELECT * FROM questao LIMIT 1"))
    assert embaralhar.apresentar(q, "") is q


def test_embaralhar_remapeia_letras_e_preserva_certo_errado():
    from app import embaralhar

    q = {"alternativas": [{"letra": l, "texto": t} for l, t in zip("ABCD", ["um", "dois", "três", "quatro"])],
         "gabarito": "B", "explicacoes": [{"letra": "A", "motivo": "x"}, {"letra": "C", "motivo": "y"}],
         "justificativa": "A alternativa B reproduz a lei; a alternativa A troca o prazo."}
    ordem = '["C", "A", "D", "B"]'                       # na tela: A=três, B=um, C=quatro, D=dois
    p = embaralhar.apresentar(q, ordem)
    assert [a["texto"] for a in p["alternativas"]] == ["três", "um", "quatro", "dois"]
    assert p["gabarito"] == "D"
    assert p["explicacoes"] == [{"letra": "A", "motivo": "y"}, {"letra": "B", "motivo": "x"}]
    assert p["justificativa"] == "A alternativa D reproduz a lei; a alternativa B troca o prazo."
    assert embaralhar.para_original("D", ordem) == "B" and embaralhar.para_tela("B", ordem) == "D"
    assert embaralhar.sortear_ordem('[{"letra": "C", "texto": "Certo"}, {"letra": "E", "texto": "Errado"}]',
                                    random.Random(1)) == ""


def test_conversa_com_professor(app_env, monkeypatch):
    from fastapi.testclient import TestClient

    from app import config, db, ia, jobs, questoes, sessao
    from app.main import app

    monkeypatch.setattr(jobs, "iniciar_worker", lambda: None)
    recebido = []

    def falso_conversar(q, resposta, historico, pergunta, modo=None):
        recebido.append((q, resposta, list(historico), pergunta))
        return f"resposta {len(recebido)}"

    monkeypatch.setattr(ia, "conversar", falso_conversar)
    config.set("modelos", {"ler": {"modelo": "claude-haiku-5-5", "esforco": "low"}})   # config antiga sem "conversar"
    assert config.get("modelos")["conversar"] == {"modelo": "claude-opus-5-5", "esforco": "medium"}

    alts = [{"letra": l, "texto": t} for l, t in zip("ABCDE", ["61", "62", "63", "64", "65"])]
    r = questoes.salvar_real({"materia": "Matemática", "lei_seca": False, "assunto": "Porcentagem", "enunciado": "Quanto?",
                              "alternativas": alts, "situacao": "errou", "marcada": "A", "gabarito": "C"})
    os.environ["ZINC_HOJE"] = "2026-11-24"
    it = sessao.montar_sessao(random.Random(5))["itens"][0]
    with TestClient(app, base_url="https://t") as c:
        c.post("/api/login", json={"senha": "9993"})
        qid = r["questao_id"]
        assert c.post(f"/api/questoes/{qid}/conversa", json={"pergunta": "Por que 63?", "item_id": it["item_id"]}).json()["texto"] == "resposta 1"
        assert c.post(f"/api/questoes/{qid}/conversa", json={"pergunta": "Não entendi", "item_id": it["item_id"]}).status_code == 200
        hist = c.get(f"/api/questoes/{qid}/conversa?item_id={it['item_id']}").json()
        assert [m["papel"] for m in hist] == ["estudante", "professor", "estudante", "professor"]
        # a segunda pergunta levou o histórico da primeira, e a questão foi enviada como apareceu na tela
        assert [m["texto"] for m in recebido[1][2]] == ["Por que 63?", "resposta 1"]
        assert [a["texto"] for a in recebido[0][0]["alternativas"]] == [a["texto"] for a in it["questao"]["alternativas"]]
        assert c.post(f"/api/questoes/{qid}/conversa", json={"pergunta": "  "}).status_code == 400
    assert db.row("SELECT COUNT(*) AS n FROM conversa")["n"] == 4
