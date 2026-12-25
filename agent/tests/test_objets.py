"""Alertes qui ne parlent pas d'un pod : Service, nœud, volume, Deployment, tâche, certificat."""
import json

import pytest

from app import enquete, k8s, llm, main, store
from tests.test_agent import env, lus  # noqa: F401

APPLIQUER = k8s.appliquer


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


# ---------- corriger le sélecteur d'un Service
from types import SimpleNamespace as N  # noqa: E402


class FauxCore:
    def __init__(self, selecteur, pods):
        self.selecteur, self.pods, self.patchs = selecteur, pods, []

    def read_namespaced_service(self, nom, ns):
        return N(spec=N(selector=self.selecteur))

    def list_namespaced_pod(self, ns):
        return N(items=[N(metadata=N(labels={"app": a}), status=N(conditions=[N(type="Ready", status=str(p))])) for a, p in self.pods])

    def patch_namespaced_service(self, nom, ns, corps):
        self.patchs.append((ns, nom, corps))
        self.selecteur = corps["spec"]["selector"]


SERVICE = {"objet": "Service", "namespace": "demo", "nom": "boutique", "deployment": None}


@pytest.fixture()
def coeur(monkeypatch):
    c = FauxCore({"app": "boutiqe"}, [("boutique", True), ("web", True), ("boutiqes", False)])
    monkeypatch.setattr(k8s, "_core", lambda: c)
    return c


@pytest.mark.parametrize("valeur", [{"app": "boutique"}, "app=boutique", "app: boutique"])
def test_selecteur_corrige(env, coeur, valeur):
    assert k8s.valider("corriger_selecteur", {"selecteur": valeur}, SERVICE) == {"selecteur": {"app": "boutique"}}


@pytest.mark.parametrize("valeur,raison", [
    ({"app": "web"}, "autre application"), ({"app": "boutiqes"}, "aucun pod prêt"), ({"app": "boutiqe"}, "déjà"),
    ({"tier": "boutique"}, "jamais les clés"), ({"app": "boutique", "x": "y"}, "jamais les clés"), ({}, "sans donner"), (None, "sans donner"), ({"app": 3}, "sans donner")])
def test_selecteur_refuse(env, coeur, valeur, raison):
    with pytest.raises(k8s.ActionRefusee, match=raison):
        k8s.valider("corriger_selecteur", {"selecteur": valeur}, SERVICE)


def test_selecteur_seulement_sur_un_service_casse(env, coeur):
    with pytest.raises(k8s.ActionRefusee, match="qu'à un Service"):
        k8s.valider("corriger_selecteur", {"selecteur": {"app": "boutique"}}, {**SERVICE, "objet": "Deployment", "deployment": "boutique"})
    with pytest.raises(k8s.ActionRefusee):
        k8s.valider("corriger_selecteur", {"selecteur": {"app": "boutique"}}, {**SERVICE, "namespace": "kube-system"})
    coeur.selecteur = {"app": "web"}
    with pytest.raises(k8s.ActionRefusee, match="trouve déjà des pods"):
        k8s.valider("corriger_selecteur", {"selecteur": {"app": "boutique"}}, SERVICE)


def test_service_de_l_alerte_a_la_correction(simule, coeur, monkeypatch):
    """Le modèle répond d'abord « aucune » : l'agent lui rappelle l'action, puis applique après l'accord."""
    client, boite, *_ = simule
    reponses = [{"cause": "Le label est incorrect", "action": "aucune"},
                {"cause": "Sélecteur mal écrit", "action": "corriger_selecteur", "parametres": {"selecteur": {"app": "boutique"}}}]
    demandes = []
    monkeypatch.setattr(llm, "_demande", lambda m, *_: demandes.append(m[-1]["content"]) or json.dumps(reponses[len(demandes) - 1]))
    client.post("/alertmanager", json=alerte("svc1", objet="Service", namespace="demo", service="boutique"))
    d = client.get("/api/incidents/svc1").json()["diagnostic"]
    assert "corriger_selecteur existe" in demandes[1] and d["parametres"] == {"selecteur": {"app": "boutique"}} and "refus" not in d
    assert not coeur.patchs                                                      # rien avant l'accord
    monkeypatch.setattr(k8s, "appliquer", APPLIQUER)
    inc = store.lire("svc1")
    assert client.get(f"/approuver/svc1?jeton={inc.jeton}").status_code == 200
    assert coeur.patchs == [("demo", "boutique", {"spec": {"selector": {"app": "boutique"}}})]


def test_un_seul_rappel_puis_le_modele_decide():
    vus = []
    d = llm.diagnostiquer({"nom": "x"}, {"objet": "Service"}, {"modele": "m", "temperature": 0, "memoire_max_mi": 512},
                          demande=lambda m, *_: vus.append(1) or '{"cause": "label de la sonde", "action": "aucune"}')
    assert len(vus) == 2 and d["action"] == "aucune"
