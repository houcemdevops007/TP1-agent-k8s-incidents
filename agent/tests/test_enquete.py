"""TP2 dans l'agent : enquête avec les outils MCP. Vrai protocole MCP (serveur en mémoire), vrai LangGraph, modèle simulé."""
import json
import time
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("langgraph")      # les tests du TP1 passent sans les bibliothèques du TP2
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from app import config, enquete, llm, store  # noqa: E402
from tests.test_agent import alerte, env, lus  # noqa: E402, F401  (env est une fixture)

serveur = FastMCP("faux-k8s")
SUPPRIMES = []


@serveur.tool(annotations=ToolAnnotations(readOnlyHint=True))
def decrire_pod(namespace: str, pod: str) -> str:
    """Faits sur un pod."""
    return json.dumps({"dernier_arret": "OOMKilled", "limite": "32Mi"})


@serveur.tool(annotations=ToolAnnotations(readOnlyHint=True))
def logs_pod(namespace: str, pod: str) -> str:
    """Logs d'un pod."""
    return "allocating 96M " + "x" * 5000


@serveur.tool(annotations=ToolAnnotations(readOnlyHint=False))
def supprimer_pod(namespace: str, pod: str) -> str:
    """Écriture : ne doit jamais être proposé au modèle."""
    SUPPRIMES.append(pod)
    return "supprimé"


class ModeleScripte(BaseChatModel):
    reponses: list
    outils: list = []

    @property
    def _llm_type(self):
        return "scripte"

    def bind_tools(self, outils, **_):
        self.outils.extend(t.name for t in outils)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **_):
        r = self.reponses.pop(0) if len(self.reponses) > 1 else self.reponses[0]
        r = AIMessage(r.content, tool_calls=[{**t, "id": f"{t['id']}-{time.time_ns()}"} for t in r.tool_calls])
        return ChatResult(generations=[ChatGeneration(message=r)])


def appel(*outils):
    return AIMessage("", tool_calls=[{"name": o, "args": {"namespace": "demo", "pod": "p"}, "id": f"{o}-{time.time_ns()}"} for o in outils])


@pytest.fixture()
def mcp_actif(monkeypatch):
    @asynccontextmanager
    async def session():
        async with create_connected_server_and_client_session(serveur) as s:
            yield s
    monkeypatch.setenv("MCP_ACTIF", "oui")
    monkeypatch.setattr(enquete, "session_mcp", session)
    vus = []
    monkeypatch.setattr(llm, "_demande", lambda m, *_: vus.append(m[1]["content"]) or json.dumps(
        {"cause": "Mémoire", "action": "augmenter_memoire", "parametres": {"conteneur": "stress", "memoire": "64Mi"}}))

    def installer(*reponses):
        modele = ModeleScripte(reponses=list(reponses), outils=[])
        monkeypatch.setattr(enquete, "modele", lambda r: modele)
        return modele, vus
    return installer


def test_l_agent_enquete_puis_propose(env, mcp_actif):
    client, boite, appels = env
    en_texte = AIMessage('```json\n{"name": "logs_pod", "arguments": {"namespace": "demo", "pod": "p"}}\n```')
    modele, vus = mcp_actif(appel("decrire_pod", "logs_pod"), en_texte, AIMessage("OOMKilled : limite de 32Mi trop basse."))
    client.post("/alertmanager", json=alerte("firing", "e1"))
    f = client.get("/api/incidents/e1").json()
    assert set(modele.outils) == {"decrire_pod", "logs_pod"} and not SUPPRIMES           # lecture seule
    assert [e["etape"] for e in f["chronologie"]][:6] == [
        "alerte_recue", "faits_collectes", "enquete_tour", "enquete_tour", "enquete_terminee", "diagnostic"]
    assert f["chronologie"][2]["detail"] == "tour 1 : decrire_pod, logs_pod"
    assert f["trace"]["enquete"]["tours"] == 2 and f["trace"]["enquete"]["fin"]
    assert '"outil": "decrire_pod"' in vus[0] and "limite de 32Mi trop basse" in vus[0]   # le diagnostic lit l'enquête
    assert '"redemarrages"' not in vus[0] and len(vus[0]) < 14000                          # et plus les faits choisis par le code
    assert "decrire_pod(namespace=demo, pod=p)" in lus(boite)[-1][1]
    # même garde-fous, même validation humaine qu'au TP1 : rien n'est appliqué sans accord
    assert f["diagnostic"]["parametres"] == {"memoire": "64Mi", "conteneur": "stress"} and f["etat"] == "ouvert" and not appels


def test_desactive_par_defaut(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setattr(enquete, "mener", lambda *a: 1 / 0)
    monkeypatch.setattr(llm, "_demande", lambda *_: json.dumps({"cause": "x", "action": "aucune"}))
    client.post("/alertmanager", json=alerte("firing", "e2"))
    f = client.get("/api/incidents/e2").json()
    assert "enquete" not in f["trace"] and f["etat"] == "ouvert"


@pytest.mark.parametrize("panne", ["serveur", "aucun_outil"])
def test_repli_sur_les_faits_du_tp1(env, mcp_actif, monkeypatch, panne):
    client, _, _ = env
    _, vus = mcp_actif(AIMessage("Je pense que c'est la mémoire."))
    if panne == "serveur":
        @asynccontextmanager
        async def absent():
            raise ExceptionGroup("g", [OSError("connexion refusée")])
            yield
        monkeypatch.setattr(enquete, "session_mcp", absent)
    client.post("/alertmanager", json=alerte("firing", f"e3-{panne}"))
    f = client.get(f"/api/incidents/e3-{panne}").json()
    note = next(e for e in f["chronologie"] if e["etape"] == "enquete_impossible")
    assert ("connexion refusée" if panne == "serveur" else "sans appeler d'outil") in note["detail"]
    assert f["etat"] == "ouvert" and '"redemarrages"' in vus[0]


def test_limite_de_tours(env, mcp_actif, monkeypatch):
    client, _, _ = env
    monkeypatch.setenv("MCP_TOURS", "2")
    mcp_actif(appel("decrire_pod"))                       # un modèle qui ne s'arrête jamais
    client.post("/alertmanager", json=alerte("firing", "e4"))
    f = client.get("/api/incidents/e4").json()
    assert f["trace"]["enquete"]["tours"] == 2 and f["trace"]["enquete"]["evenements"][-1]["type"] == "limite"
    assert f["diagnostic"]["action"] == "augmenter_memoire"


def test_alerte_resolue_pendant_l_enquete(env, mcp_actif, monkeypatch):
    """L'incident ne doit être ni rouvert, ni suivi d'un email avec un bouton « Appliquer »."""
    client, boite, _ = env
    mcp_actif(appel("decrire_pod"), AIMessage("fini"))
    avant = enquete.mener

    def mener(*a):
        res = avant(*a)
        client.post("/alertmanager", json=alerte("resolved", "e5"))
        return res
    monkeypatch.setattr(enquete, "mener", mener)
    client.post("/alertmanager", json=alerte("firing", "e5"))
    inc = store.lire("e5")
    assert inc.etat == "resolu" and inc.diagnostic["cause"] == "Mémoire"
    assert {"enquete_terminee", "resolue"} <= {e["etape"] for e in inc.chronologie}
    assert not [s for s, _ in lus(boite) if s.startswith("[INCIDENT]")]


def test_moteurs_et_adresse(monkeypatch, tmp_path):
    r = {**config.reglages(), "llm_api": "openai", "llm_url": "https://openrouter.ai/api", "modele": "m"}
    assert str(enquete.modele(r).openai_api_base) == "https://openrouter.ai/api/v1"
    assert enquete.modele({**r, "llm_api": "ollama", "llm_url": "http://o:11434"}).num_ctx == 8192
    f = tmp_path / "integrations.json"
    f.write_text(json.dumps({"mcp": {"url": "http://autre:8080/mcp"}}))
    monkeypatch.setattr(config, "FICHIER_INTEGRATIONS", str(f))
    assert config.adresse_mcp() == "http://autre:8080/mcp"
