"""Tests de la console et de l'opérateur, sans cluster : API Kubernetes, Prometheus et Ollama simulés."""
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace as N

import pytest

RACINE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [RACINE, os.path.join(RACINE, "agent")]
os.environ["BASE_SQLITE"] = tempfile.mktemp()
os.environ["FICHIER_REGLAGES"] = tempfile.mktemp()

import kubernetes  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import llm  # noqa: E402
from console import operateur, regles, web  # noqa: E402


class FauxCRD:
    """Remplace CustomObjectsApi : garde les objets en mémoire."""
    def __init__(self):
        self.objets = {}

    def list_namespaced_custom_object(self, g, v, ns, pluriel):
        return {"items": [o for (p, _), o in self.objets.items() if p == pluriel]}

    def create_namespaced_custom_object(self, g, v, ns, pluriel, corps):
        cle = (pluriel, corps["metadata"]["name"])
        if cle in self.objets:
            raise kubernetes.client.ApiException(status=409, reason="Conflict")
        self.objets[cle] = corps

    def get_namespaced_custom_object(self, g, v, ns, pluriel, nom):
        if (pluriel, nom) not in self.objets:
            raise kubernetes.client.ApiException(status=404, reason="Not Found")
        return self.objets[(pluriel, nom)]

    def patch_namespaced_custom_object(self, g, v, ns, pluriel, nom, patch):
        self.objets[(pluriel, nom)]["spec"].update(patch["spec"])

    def delete_namespaced_custom_object(self, g, v, ns, pluriel, nom):
        if self.objets.pop((pluriel, nom), None) is None:
            raise kubernetes.client.ApiException(status=404, reason="Not Found")


@pytest.fixture()
def console(monkeypatch):
    crd = FauxCRD()
    monkeypatch.setattr(web, "_crd", lambda: crd)
    maintenant = time.time()
    incidents = [
        {"empreinte": "a", "alerte": "PodOOMKilled", "namespace": "demo", "pod": "lots-1", "debut": maintenant - 600,
         "fin": maintenant - 300, "etat": "resolu", "diagnostic": {"cause": "OOM", "action": "augmenter_memoire"},
         "action_appliquee": "Limite portée à 64Mi"},
        {"empreinte": "b", "alerte": "PodCrashLoop", "namespace": "demo", "pod": "api-1", "debut": maintenant - 60,
         "fin": 0, "etat": "ouvert", "diagnostic": {"cause": "DB_HOST absente", "action": "aucune"}, "action_appliquee": ""},
    ]
    reponses = {
        "/api/incidents": incidents,
        "/api/etat": {"reglages": {"modele": "qwen2.5:7b", "temperature": 0.1, "consignes": "", "lignes_logs": 40,
                                   "memoire_max_mi": 1024, "replicas_max": 5, "namespaces_autorises": ["demo"]}},
        "/api/tags": {"models": [{"name": "qwen2.5:7b"}, {"name": "llama3.1:8b"}]},
        "/api/v1/status/buildinfo": {"status": "success"},
        "/api/v1/rules?type=alert": {"data": {"groups": [{"rules": [
            {"name": "PodOOMKilled", "query": "x == 1", "duration": 60, "state": "inactive", "labels": {"source": "tp-agent", "severity": "critical"}, "alerts": []},
            {"name": "PodPending", "query": "y == 1", "duration": 180, "state": "firing", "labels": {"source": "tp-agent", "geree_par": "console"}, "alerts": [{}]},
            {"name": "Watchdog", "query": "vector(1)", "duration": 0, "state": "firing", "labels": {}, "alerts": [{}]},
        ]}]}},
    }
    monkeypatch.setattr(web, "_llm_modeles", lambda api, url, cle="": (True, ["qwen2.5:7b", "llama3.1:8b"]))
    monkeypatch.setattr(web, "_get", lambda url, timeout=5: next(((True, v) for k, v in reponses.items() if url.endswith(k)), (False, "injoignable")))
    monkeypatch.setattr(regles, "tester_promql", lambda e, timeout=10: {"ok": False, "erreur": "parse error"} if "((" in e
                        else {"ok": True, "series": 1, "exemples": [{"namespace": "demo", "pod": "p"}]})
    with TestClient(web.app) as client:
        yield client, crd


def test_page_et_resume(console):
    client, _ = console
    assert "Agent IA · Console" in client.get("/").text
    r = client.get("/api/resume").json()
    assert r["chiffres"]["ouverts"] == 1 and r["chiffres"]["resolus_24h"] == 1 and r["chiffres"]["mttr_median_s"] == pytest.approx(300, abs=2)
    assert r["chiffres"]["actions"] == 1 and sum(r["activite_24h"]) == 2
    assert r["ollama"]["modeles"] == ["qwen2.5:7b", "llama3.1:8b"]


def test_regles(console):
    client, crd = console
    assert client.post("/api/regles", json={"nom": "Pod_Pending", "expression": "up == 0"}).status_code == 422
    assert client.post("/api/regles", json={"nom": "pod-pending", "expression": "sum((up"}).status_code == 422
    r = client.post("/api/regles", json={"nom": "pod-pending", "expression": "up == 0", "duree": "3m"})
    assert r.status_code == 201 and r.json()["alerte"] == "PodPending"
    assert client.post("/api/regles", json={"nom": "pod-pending", "expression": "up == 0"}).status_code == 409
    liste = client.get("/api/regles").json()
    assert [g["alerte"] for g in liste["base"]] == ["PodOOMKilled"]
    assert liste["console"][0]["prometheus"]["etat"] == "firing"
    assert client.delete("/api/regles/pod-pending").status_code == 200
    assert client.delete("/api/regles/pod-pending").status_code == 404


def test_configuration_et_bac_a_sable(console, monkeypatch):
    client, crd = console
    assert client.get("/api/configuration").json()["spec"] == {}
    conf = {"modele": "llama3.1:8b", "temperature": 0.2, "consignes": "Double toujours la mémoire.", "replicasMax": 3}
    assert client.put("/api/configuration", json=conf).status_code == 200
    assert client.put("/api/configuration", json={**conf, "temperature": 0.3}).status_code == 200
    assert crd.objets[("configurationagents", "agent")]["spec"]["temperature"] == 0.3
    assert client.put("/api/configuration", json={**conf, "temperature": 3}).status_code == 422

    vus = []
    monkeypatch.setattr(llm, "_demande", lambda m, modele, t: vus.append((m[0]["content"], modele)) or json.dumps(
        {"cause": "Mémoire", "action": "augmenter_memoire", "parametres": {"conteneur": "stress", "memoire": "64Mi"}}))
    r = client.post("/api/bac-a-sable", json={"scenario": "oom", "modele": "llama3.1:8b", "temperature": 0.2,
                                              "consignes": "Double toujours la mémoire."}).json()
    assert r["ok"] and r["garde_fous"]["accepte"] is True and vus[-1][1] == "llama3.1:8b"
    assert "Double toujours" in vus[-1][0] and "Double toujours" in r["prompt"]
    assert r["memoire"] == {"proposee": "64Mi", "limite": "32Mi", "facteur": 2.0}
    monkeypatch.setattr(llm, "_demande", lambda *a: json.dumps({"cause": "x", "action": "supprimer_namespace"}))
    r = client.post("/api/bac-a-sable", json={"scenario": "config", "modele": "m", "temperature": 0}).json()
    assert r["garde_fous"]["accepte"] is False


def test_operateur(monkeypatch):
    appliques = []

    class FauxDyn:
        resources = N(get=lambda api_version, kind: N(kind=kind, delete=lambda name, namespace: appliques.append(("delete", name))))

        def server_side_apply(self, api, body, namespace, field_manager, force_conflicts):
            appliques.append((api.kind, body))

    monkeypatch.setattr(operateur, "_dyn", FauxDyn)
    log = N(info=lambda *a: None)
    monkeypatch.setattr(regles, "tester_promql", lambda e: {"ok": True, "series": 0, "exemples": []})
    patch = N(status={})
    operateur.reconcilier_regle(spec={"expression": "up == 0", "duree": "2m", "severite": "critical"},
                                name="pod-pending", namespace="agent-ia", patch=patch, logger=log)
    kind, pr = appliques[-1]
    regle = pr["spec"]["groups"][0]["rules"][0]
    assert kind == "PrometheusRule" and pr["metadata"]["namespace"] == "monitoring"
    assert regle["alert"] == "PodPending" and regle["labels"]["source"] == "tp-agent" and regle["for"] == "2m"
    assert patch.status["etat"] == "Appliquee"

    monkeypatch.setattr(regles, "tester_promql", lambda e: {"ok": False, "erreur": "bad_data: parse error"})
    patch = N(status={})
    log = N(info=lambda *a: None, warning=lambda *a: None)
    operateur.reconcilier_regle(spec={"expression": "sum((", "duree": "1m"}, name="cassee", namespace="agent-ia", patch=patch, logger=log)
    assert patch.status["etat"] == "Erreur" and len(appliques) == 1

    patch = N(status={})
    monkeypatch.setattr(operateur, "lire_historique", lambda ns: [])
    operateur.reconcilier_configuration(spec={"modele": "m", "temperature": 0.2, "memoireMaxMi": 512, "namespacesAutorises": ["demo"]},
                                        name="agent", namespace="agent-ia", patch=patch, logger=log)
    cms = {b["metadata"]["name"]: b for k, b in appliques if k == "ConfigMap"}
    assert json.loads(cms["agent-ia-reglages"]["data"]["reglages.json"]) == {
        "modele": "m", "temperature": 0.2, "memoire_max_mi": 512, "namespaces_autorises": ["demo"]}
    assert json.loads(cms["agent-ia-historique"]["data"]["versions.json"])[0]["version"] == 1
    assert patch.status["version"] == 1
    operateur.supprimer_regle(name="pod-pending", namespace="agent-ia", logger=log)
    assert appliques[-1] == ("delete", "agent-ia-agent-ia-pod-pending")


def test_moteur_sans_liste_de_modeles(monkeypatch):
    """Amazon Bedrock répond 404 sur /v1/models : le moteur est joignable, la liste est simplement vide."""
    class Reponse:
        status_code = 404
        def raise_for_status(self):
            raise AssertionError("ne doit pas être appelé sur un 404")
    vus = []
    monkeypatch.setattr(web.httpx, "get", lambda url, **k: vus.append((url, k.get("headers"))) or Reponse())
    ok, modeles = web._llm_modeles("openai", "https://bedrock-runtime.us-west-2.amazonaws.com/openai/", "cle-test")
    assert (ok, modeles) == (True, [])
    assert vus == [("https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1/models", {"Authorization": "Bearer cle-test"})]


def test_banc_valeur_memoire(console, monkeypatch):
    """Le banc montre la mémoire proposée par variante : 32Mi → 64Mi pour l'une, → 128Mi pour l'autre."""
    from console import banc

    def fausse_demande(messages, modele, temperature, url):
        double = "64Mi de marge" in messages[0]["content"]          # la consigne de la variante B
        limite = 128 if "128Mi" in messages[1]["content"] else 32
        memoire = f"{limite * 2 + (64 if double else 0)}Mi"
        conteneur = "rapports" if limite == 128 else "stress"
        return json.dumps({"cause": "OOM", "action": "augmenter_memoire",
                           "parametres": {"conteneur": conteneur, "memoire": memoire}})
    monkeypatch.setattr(llm, "demande_ollama", fausse_demande)
    b = banc.Banc(variantes=[banc.Variante(nom="A", modele="m"),
                             banc.Variante(nom="B", modele="m", consignes="Ajoute 64Mi de marge au double.")],
                  scenarios=["oom", "oom-128"])
    job = banc.lire(banc.lancer(b, en_arriere_plan=False))
    resume = {r["variante"]: r for r in job["resume"]}
    assert resume["A"]["memoires"] == {"oom": ["64Mi"], "oom-128": ["256Mi"]}
    assert resume["B"]["memoires"] == {"oom": ["128Mi"], "oom-128": ["320Mi"]}
    assert all(x["bonne_action"] for x in job["resultats"])
    assert job["resultats"][0]["memoire"]["facteur"] == 2.0
