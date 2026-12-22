"""TP3 dans l'agent : chercher les runbooks avant de diagnostiquer. La base et Ollama sont simulés."""
import json

import httpx

from app import config, llm, main, runbooks
from tests.test_agent import FAITS_OOM, alerte, env, lus  # noqa: F401  (env est une fixture)

SYMPTOMES = ("rb-02-oomkilled.md", "Runbook : OOMKilled", "Symptômes", "Raison OOMKilled, code 137", 0.9)
CORRECTION = ("rb-02-oomkilled.md", "Runbook : OOMKilled", "Correction", "Le double plus 64Mi de marge", 0)
DNS = ("rb-08-dns.md", "Runbook : DNS", "Symptômes", "Name or service not known", 0.1)


class FausseBase:
    """Ce que renverrait pgvector : le runbook OOM d'abord, sans sa section « Correction »."""
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, p):
        lignes = [CORRECTION] if "correction" in sql else [SYMPTOMES, DNS]
        return type("Curseur", (), {"fetchall": lambda s: lignes, "fetchone": lambda s: lignes[0]})()


def activer(monkeypatch, cite="rb-02-oomkilled.md"):
    monkeypatch.setenv("RAG_ACTIF", "oui")
    monkeypatch.setattr(runbooks, "connexion", lambda conf, mdp: FausseBase())
    monkeypatch.setattr(httpx, "post", lambda url, **k: httpx.Response(
        200, json={"embeddings": [[0.1]]}, request=httpx.Request("POST", url)))
    vus = []
    monkeypatch.setattr(llm, "_demande", lambda m, *_: vus.append(m[1]["content"]) or json.dumps(
        {"cause": "Mémoire", "action": "augmenter_memoire", "runbook": cite,
         "parametres": {"conteneur": "stress", "memoire": "128Mi"}}))
    return vus


def test_desactive_par_defaut(env, monkeypatch):
    client, boite, _ = env
    monkeypatch.setattr(runbooks, "connexion", lambda *a: 1 / 0)      # ne doit jamais être appelée
    monkeypatch.setattr(llm, "_demande", lambda *_: json.dumps({"cause": "x", "action": "aucune"}))
    client.post("/alertmanager", json=alerte("firing", "r0"))
    fiche = client.get("/api/incidents/r0").json()
    assert "runbook" not in fiche["diagnostic"] and "RUNBOOKS" not in fiche["trace"]["message"]
    assert not [e for e in fiche["chronologie"] if e["etape"].startswith("runbooks")]
    assert "Runbooks" not in lus(boite)[-1][1]


def test_runbooks_dans_le_prompt_la_fiche_et_l_email(env, monkeypatch):
    client, boite, _ = env
    vus = activer(monkeypatch)
    client.post("/alertmanager", json=alerte("firing", "r1"))
    # la section « Correction » du meilleur document est ajoutée même si la recherche ne l'a pas remontée
    assert "[rb-02-oomkilled.md] Correction" in vus[0] and "64Mi de marge" in vus[0]
    fiche = client.get("/api/incidents/r1").json()
    assert [e["etape"] for e in fiche["chronologie"]][:4] == ["alerte_recue", "faits_collectes", "runbooks_cherches", "diagnostic"]
    assert fiche["diagnostic"]["runbook"] == "rb-02-oomkilled.md" and len(fiche["trace"]["runbooks"]) == 3
    corps = lus(boite)[-1][1]
    assert "Suivi par l'agent" in corps.replace("&#x27;", "'") and "rb-02-oomkilled.md" in corps


def test_source_inventee_retiree(env, monkeypatch):
    client, _, _ = env
    activer(monkeypatch, cite="rb-99-invente.md")
    client.post("/alertmanager", json=alerte("firing", "r2"))
    assert client.get("/api/incidents/r2").json()["diagnostic"]["runbook"] is None


def test_base_en_panne_le_diagnostic_continue(env, monkeypatch):
    client, boite, _ = env
    activer(monkeypatch)

    def panne(*a):
        raise OSError("connection refused")
    monkeypatch.setattr(runbooks, "connexion", panne)
    client.post("/alertmanager", json=alerte("firing", "r3"))
    fiche = client.get("/api/incidents/r3").json()
    assert fiche["etat"] == "ouvert" and fiche["diagnostic"]["action"] == "augmenter_memoire"
    assert any(e["etape"] == "runbooks_indisponibles" for e in fiche["chronologie"])
    assert lus(boite)[-1][0].startswith("[INCIDENT]")


def test_embeddings_indisponibles_recherche_par_mots(monkeypatch):
    activer(monkeypatch)

    def absent(url, **k):
        raise httpx.ConnectError("refusé")
    monkeypatch.setattr(httpx, "post", absent)
    extraits, remarque = runbooks.chercher("OOMKilled", 2, config.reglages())
    assert extraits[0]["source"] == "rb-02-oomkilled.md" and "mots seulement" in remarque


def test_requete_et_connexion(monkeypatch, tmp_path):
    q = runbooks.requete({"nom": "PodOOMKilled"}, FAITS_OOM)
    assert "PodOOMKilled" in q and "code 137" in q
    f = tmp_path / "integrations.json"
    f.write_text(json.dumps({"rag": {"hote": "base.outils", "port": ""}, "n8n": {"url": "x"}}))
    monkeypatch.setattr(config, "FICHIER_INTEGRATIONS", str(f))
    conf = config.integration_rag()
    assert conf["hote"] == "base.outils" and conf["port"] == "5432" and "url" not in conf


def test_contexte_ollama_agrandi_si_message_long(monkeypatch):
    vus = []
    monkeypatch.setattr(httpx, "post", lambda url, **k: vus.append(k["json"]["options"]) or httpx.Response(
        200, json={"message": {"content": "{}"}}, request=httpx.Request("POST", url)))
    llm.demande_ollama([{"role": "user", "content": "court"}], "m", 0.1, "http://o")
    llm.demande_ollama([{"role": "user", "content": "x" * 9500}], "m", 0.1, "http://o")
    assert "num_ctx" not in vus[0] and vus[1]["num_ctx"] == 8192
