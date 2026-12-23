"""Module Langfuse : vrai client langfuse, spans gardés en mémoire au lieu d'être envoyés."""
import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import config, llm, suivi
from tests.test_agent import alerte, env, lus  # noqa: F401
from tests.test_console_agent import DIAG, jeton  # noqa: F401
from tests.test_enquete import appel, mcp_actif  # noqa: F401
from langchain_core.messages import AIMessage


@pytest.fixture()
def langfuse_actif(monkeypatch, tmp_path):
    import langfuse
    (tmp_path / "integrations.json").write_text(json.dumps({"langfuse": {"url": "http://langfuse:3000", "candidat": "alice", "incidents": "oui"}}))
    monkeypatch.setattr(config, "FICHIER_INTEGRATIONS", str(tmp_path / "integrations.json"))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-{tmp_path.name}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setattr(suivi, "_clients", {})
    memoire, scores, Vrai = InMemorySpanExporter(), [], langfuse.Langfuse
    monkeypatch.setattr(Vrai, "auth_check", lambda self: True)
    monkeypatch.setattr(Vrai, "_get_project_id", lambda self: "p1")
    monkeypatch.setattr(Vrai, "create_score", lambda self, **k: scores.append(k))
    monkeypatch.setattr(langfuse, "Langfuse", lambda **k: Vrai(span_exporter=memoire, **k))

    def spans():
        next(iter(suivi._clients.values())).flush()
        return memoire.get_finished_spans()
    return spans, scores


def test_un_incident_une_trace(env, langfuse_actif, mcp_actif, jeton, monkeypatch):
    client, _, _ = env
    spans, scores = langfuse_actif
    mcp_actif(appel("decrire_pod"), AIMessage("CONCLUSION : la limite est trop basse. DB_PASSWORD=hunter2secret"))
    client.post("/alertmanager", json=alerte("firing", "s1"))
    f = client.get("/api/incidents/s1").json()
    vus = spans()
    noms = [s.name for s in vus]
    assert {"incident", "diagnostic", "garde-fous", "decrire_pod"} <= set(noms) and len({s.context.trace_id for s in vus}) == 1
    assert f["trace"]["langfuse"]["url"] == f"http://langfuse:3000/project/p1/traces/{f['trace']['langfuse']['trace_id']}"
    attributs = json.dumps([dict(s.attributes) for s in vus], default=str)
    assert "alice" in attributs and "hunter2secret" not in attributs and "DB_PASSWORD=***" in attributs
    # le jugement humain rejoint la trace
    client.post("/api/incidents/s1/avis", json={"note": -1, "vraie_cause": "fuite mémoire"}, headers=jeton)
    client.post("/api/incidents/s1/decision", json={"decision": "refuser", "raison": "pas maintenant"}, headers=jeton)
    assert [(s["name"], s["value"], s["comment"]) for s in scores] == [("diagnostic_juste", 0, "fuite mémoire"), ("approuvee", 0, "pas maintenant")]
    assert all(s["trace_id"] == f["trace"]["langfuse"]["trace_id"] for s in scores)


def test_langfuse_en_panne_n_arrete_pas_l_agent(env, langfuse_actif, monkeypatch):
    import langfuse
    client, _, _ = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)
    monkeypatch.setattr(langfuse, "Langfuse", lambda **k: (_ for _ in ()).throw(OSError("connexion refusée")))
    client.post("/alertmanager", json=alerte("firing", "s2"))
    f = client.get("/api/incidents/s2").json()
    assert f["etat"] == "ouvert" and f["diagnostic"]["action"] == "augmenter_memoire" and "langfuse" not in f["trace"]
    assert "connexion refusée" in next(e["detail"] for e in f["chronologie"] if e["etape"] == "suivi_indisponible")


def test_eteint_par_defaut(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)
    client.post("/alertmanager", json=alerte("firing", "s3"))
    f = client.get("/api/incidents/s3").json()
    assert "langfuse" not in f["trace"] and not any(e["etape"] == "suivi_indisponible" for e in f["chronologie"])


@pytest.mark.parametrize("texte,cache", [
    ("postgres://app:s3cr3t@db/prod", "s3cr3t"), ("Authorization: Bearer abcdef123456", "abcdef123456"), ('{"api_key": "xyz987"}', "xyz987"),
    ("clé sk-proj-abcdefghijklmnop1234", "abcdefghijklmnop")])
def test_masquer(texte, cache):
    assert cache not in suivi.masquer({"a": [texte]})["a"][0] and "***" in suivi.masquer(texte)


def test_masquer_laisse_les_faits():
    texte = "stress --vm-bytes 64M ; dernier arrêt OOMKilled, code 137 ; secret db-credentials introuvable"
    assert suivi.masquer(texte) == texte
