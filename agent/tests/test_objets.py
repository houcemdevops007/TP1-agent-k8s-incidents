"""Alertes qui ne parlent pas d'un pod : Service, nœud, volume, Deployment, tâche, certificat."""
import json

import pytest

from app import enquete, k8s, llm, main, store
from tests.test_agent import env, lus  # noqa: F401


def alerte(cle, **labels):
    return {"alerts": [{"status": "firing", "fingerprint": cle, "labels": {"alertname": "X", **labels}, "annotations": {"summary": "s"}}]}


@pytest.fixture()
def simule(env, monkeypatch):
    monkeypatch.setattr(k8s, "faits_d_un_objet", lambda o, ns, n: {
        "objet": o, "namespace": ns, "nom": n, "deployment": n if o == "Deployment" else None, "conteneurs": [], "limites": {},
        "evenements": [], "logs": "", "a_savoir": "aucune action"})
    monkeypatch.setattr(k8s, "revisions", lambda *_: [])
    vus = []
    monkeypatch.setattr(llm, "_demande", lambda m, *_: vus.append(m[1]["content"]) or json.dumps(
        {"cause": "sélecteur faux", "action": "redemarrer", "commande_manuelle": "kubectl patch"}))
    return (*env, vus)


@pytest.mark.parametrize("labels,cible", [
    ({"objet": "Service", "namespace": "demo", "service": "boutique"}, "Service demo/boutique"),
    ({"objet": "Certificat", "namespace": "demo", "service": "vitrine"}, "Certificat demo/vitrine"),
    ({"objet": "Node", "node": "srv-1"}, "Node srv-1"),
    ({"objet": "PersistentVolumeClaim", "namespace": "demo", "persistentvolumeclaim": "journaux"}, "PersistentVolumeClaim demo/journaux"),
    ({"objet": "CronJob", "namespace": "demo", "cronjob": "sauvegarde"}, "CronJob demo/sauvegarde"),
])
def test_incident_sans_pod(simule, labels, cible):
    client, boite, appels, vus = simule
    cle = "o-" + labels["objet"]
    client.post("/alertmanager", json=alerte(cle, **labels))
    f = client.get(f"/api/incidents/{cle}").json()
    assert store.lire(cle).cible == cible and cible in f["chronologie"][0]["detail"] and labels["objet"] in vus[0]
    assert "pas d'action automatique" in f["diagnostic"]["refus"] and not appels      # le modèle proposait de redémarrer
    assert lus(boite)[-1][0] == f"[INCIDENT] X — {cible}"
    client.post("/alertmanager", json={"alerts": [{"status": "resolved", "fingerprint": cle, "labels": labels}]})
    assert lus(boite)[-1][0] == f"[RÉSOLU] X — {cible}"


def test_deployment_garde_ses_actions(simule):
    client, *_ = simule
    client.post("/alertmanager", json=alerte("d1", objet="Deployment", namespace="demo", deployment="web"))
    i = next(x for x in client.get("/api/incidents").json() if x["objet"] == "Deployment")      # la clé change avec l'exercice 8.3
    assert i["pod"] == "web" and "refus" not in i["diagnostic"]


@pytest.mark.parametrize("labels", [{"namespace": "demo", "service": "x"}, {"objet": "Service", "namespace": "demo"},
                                    {"objet": "Secret", "namespace": "demo", "secret": "x"}, {"objet": "Service", "service": "x"}])
def test_alerte_incomplete_ignoree(simule, labels):
    simule[0].post("/alertmanager", json=alerte("ign", **labels))
    assert store.lire("ign") is None


def test_enquete_et_commande_de_secours():
    faits = {"objet": "Service", "nom": "boutique", "namespace": "demo", "deployment": None, "a_savoir": "x"}
    vu = enquete.faits_pour_diagnostic({"observations": [], "resume": ""}, faits)
    assert vu["objet"] == "Service" and vu["nom"] == "boutique" and "pod" not in vu
    from app import mail
    assert mail._describe(store.Incident("e", "a", "", "srv-1", objet="Node")) == "kubectl describe node srv-1"
    assert mail._describe(store.Incident("e", "a", "demo", "v", objet="Certificat")) == "kubectl -n demo describe service v"
    assert main.objet_en_cause({"pod": "p", "service": "ksm"}) == ("Pod", "p")
