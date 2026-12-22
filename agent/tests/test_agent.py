"""Tests de bout en bout sans cluster : Kubernetes et Ollama simulés, vrai serveur SMTP local."""
import email
import email.policy
import json
import os
import re
import tempfile

import pytest
from aiosmtpd.controller import Controller

os.environ["BASE_SQLITE"] = tempfile.mktemp(suffix=".db")
os.environ["SMTP_HOTE"] = "127.0.0.1"
os.environ["SMTP_PORT"] = "8025"
os.environ["URL_PUBLIQUE"] = "http://testserver"
os.environ["FICHIER_REGLAGES"] = tempfile.mktemp(suffix=".json")

from fastapi.testclient import TestClient  # noqa: E402

from app import k8s, llm, main  # noqa: E402


class Boite:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(envelope.content.decode("utf-8", "replace"))
        return "250 OK"


FAITS_OOM = {
    "namespace": "demo", "pod": "traitement-lots-abc", "phase": "Running", "deployment": "traitement-lots",
    "conteneurs": [{"nom": "stress", "image": "polinux/stress", "pret": False, "redemarrages": 4,
                    "dernier_arret": {"raison": "OOMKilled", "code_sortie": 137}}],
    "limites": {"stress": {"memory": "32Mi"}}, "evenements": ["Warning BackOff: Back-off restarting"], "logs": "",
}


@pytest.fixture()
def env(monkeypatch):
    boite = Boite()
    ctl = Controller(boite, hostname="127.0.0.1", port=8025)
    ctl.start()
    appels = []
    monkeypatch.setattr(k8s, "connecter", lambda: None)
    monkeypatch.setattr(k8s, "faits_du_pod", lambda ns, pod, *_: dict(FAITS_OOM, namespace=ns, pod=pod))
    monkeypatch.setattr(k8s, "appliquer", lambda a, p, ns, dep: appels.append((a, p, ns, dep)) or f"{a} {p}")
    with TestClient(main.app) as client:
        yield client, boite, appels
    ctl.stop()


def alerte(statut, empreinte="f1"):
    return {"alerts": [{"status": statut, "fingerprint": empreinte,
                        "labels": {"alertname": "PodOOMKilled", "namespace": "demo", "pod": "traitement-lots-abc"},
                        "annotations": {"summary": "OOM"}}]}


def lus(boite):
    """(sujet, html) de chaque message reçu."""
    out = []
    for brut in boite.messages:
        m = email.message_from_string(brut, policy=email.policy.default)
        out.append((str(m["Subject"]), m.get_body(("html",)).get_content()))
    return out


def test_cycle_complet(env, monkeypatch):
    client, boite, appels = env
    reponses = iter(["pas du json", json.dumps({
        "cause": "Mémoire insuffisante", "explication": "OOMKilled code 137", "action": "augmenter_memoire",
        "parametres": {"conteneur": "stress", "memoire": "128Mi"}, "commande_manuelle": "kubectl ...", "confiance": 0.9})])
    monkeypatch.setattr(llm, "_demande", lambda messages, *_: next(reponses))

    assert client.post("/alertmanager", json=alerte("firing")).status_code == 200
    client.post("/alertmanager", json=alerte("firing"))  # renvoi : ignoré
    assert len(boite.messages) == 1
    sujet, corps = lus(boite)[0]
    assert sujet.startswith("[INCIDENT] PodOOMKilled")
    assert "Mémoire insuffisante" in corps

    lien = re.search(r'href="http://testserver(/approuver/[^"]+)"', corps)
    assert lien, "lien d'approbation absent"
    chemin = lien.group(1).replace("&amp;", "&")
    assert client.get(chemin).status_code == 200
    assert appels == [("augmenter_memoire", {"memoire": "128Mi", "conteneur": "stress"}, "demo", "traitement-lots")]
    assert client.get(chemin).text.startswith("<p>Rien à faire")  # une seule fois

    client.post("/alertmanager", json=alerte("resolved"))
    assert [s.split("]")[0] + "]" for s, _ in lus(boite)] == ["[INCIDENT]", "[ACTION]", "[RÉSOLU]"]
    print("\n".join(s for s, _ in lus(boite)))
    assert client.get("/").status_code == 200

    # la même panne revient plus tard : nouvel incident, nouvel email
    client.post("/alertmanager", json=alerte("firing"))
    assert len(boite.messages) == 4 and lus(boite)[3][0].startswith("[INCIDENT]")


def test_garde_fous(env, monkeypatch):
    client, boite, appels = env
    monkeypatch.setattr(llm, "_demande", lambda m, *_: json.dumps({
        "cause": "x", "action": "augmenter_memoire", "parametres": {"conteneur": "stress", "memoire": "64Gi"}}))
    client.post("/alertmanager", json=alerte("firing", "f2"))
    assert "refus" in main.store.lire("f2").diagnostic
    assert client.get(f"/approuver/f2?jeton={main.store.lire('f2').jeton}").status_code == 400
    assert client.get("/approuver/f2?jeton=faux").status_code == 403
    assert appels == []


def test_valider():
    with pytest.raises(k8s.ActionRefusee):
        k8s.valider("supprimer_namespace", {}, FAITS_OOM)
    with pytest.raises(k8s.ActionRefusee):
        k8s.valider("redemarrer", {}, dict(FAITS_OOM, namespace="kube-system"))
    assert k8s.valider("ajuster_replicas", {"replicas": 2}, FAITS_OOM) == {"replicas": 2}
    with pytest.raises(k8s.ActionRefusee):
        k8s.valider("ajuster_replicas", {"replicas": 50}, FAITS_OOM)
    assert k8s.valider("augmenter_memoire", {"memoire": "1Gi"}, FAITS_OOM)["memoire"] == "1024Mi"
    with pytest.raises(k8s.ActionRefusee, match="n'augmente pas"):
        k8s.valider("augmenter_memoire", {"memoire": "32Mi"}, FAITS_OOM)


def test_faits_et_rollback(monkeypatch):
    """faits_du_pod et images_precedentes sur des objets API simulés."""
    import datetime as dt
    from types import SimpleNamespace as N

    from kubernetes import client as kc

    t = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    pod = N(metadata=N(owner_references=[N(kind="ReplicaSet", name="web-2")]),
            status=N(phase="Pending", container_statuses=[N(
                name="web", image="nginx:9.9", ready=False, restart_count=0,
                state=N(waiting=N(reason="ImagePullBackOff", message="not found")), last_state=None)]),
            spec=N(containers=[N(name="web", resources=N(limits={"memory": "64Mi"}))]))

    def rs(nom, rev, image):
        return N(metadata=N(name=nom, annotations={"deployment.kubernetes.io/revision": str(rev)},
                            owner_references=[N(kind="Deployment", name="web")]),
                 spec=N(template=N(spec=N(containers=[N(name="web", image=image)]))))

    class Core:
        def read_namespaced_pod(self, n, ns): return pod
        def list_namespaced_event(self, ns, field_selector): return N(items=[
            N(type="Warning", reason="Failed", message="pull failed", last_timestamp=t, event_time=None),
            N(type="Normal", reason="Scheduled", message="ok", last_timestamp=None, event_time=None)])
        def read_namespaced_pod_log(self, n, ns, previous, tail_lines):
            raise kc.ApiException(status=400)

    class Apps:
        def read_namespaced_replica_set(self, n, ns): return rs("web-2", 2, "nginx:9.9")
        def read_namespaced_deployment(self, n, ns): return N(spec=N(selector=N(match_labels={"app": "web"})))
        def list_namespaced_replica_set(self, ns, label_selector):
            return N(items=[rs("web-2", 2, "nginx:9.9"), rs("web-1", 1, "nginx:1.27")])

    monkeypatch.setattr(k8s, "_core", Core)
    monkeypatch.setattr(k8s, "_apps", Apps)
    f = k8s.faits_du_pod("demo", "web-2-xyz")
    assert f["deployment"] == "web"
    assert f["conteneurs"][0]["en_attente"]["raison"] == "ImagePullBackOff"
    assert f["evenements"][-1].startswith("Warning Failed")
    assert k8s.images_precedentes("demo", "web") == {"web": "nginx:1.27"}
    # le modèle choisit la version, le code la vérifie : conteneur mal nommé accepté, version absente ou inventée refusée
    for p in ({"images": {"web": "nginx:1.27"}}, {"images": {"nginx": "nginx:1.27"}}, {"image": "nginx:1.27"}, {"images": ["nginx:1.27"]}):
        assert k8s.valider("revenir_version_precedente", p, f) == {"images": {"web": "nginx:1.27"}}
    for p, raison in (({}, "sans dire"), ({"images": {"web": "nginx:1.26"}}, "connues : nginx:1.27"), ({"image": "nginx:9.9"}, "absente")):
        with pytest.raises(k8s.ActionRefusee, match=raison):
            k8s.valider("revenir_version_precedente", p, f)


def test_reglages_a_chaud(env, monkeypatch):
    """Le fichier écrit par l'opérateur change modèle, consignes et garde-fous sans redémarrage."""
    from app import config
    client, boite, _ = env
    vus = []
    monkeypatch.setattr(llm, "_demande", lambda messages, modele, temp: vus.append((messages[0]["content"], modele, temp)) or json.dumps(
        {"cause": "x", "action": "ajuster_replicas", "parametres": {"replicas": 4}}))
    with open(config.FICHIER_REGLAGES, "w") as f:
        json.dump({"modele": "llama3.1:8b", "temperature": 0.3, "consignes": "Ne propose jamais plus de 3 réplicas.",
                   "replicas_max": 3}, f)
    client.post("/alertmanager", json=alerte("firing", "f3"))
    prompt, modele, temp = vus[-1]
    assert modele == "llama3.1:8b" and temp == 0.3 and "jamais plus de 3" in prompt
    assert "replicas doit être entre 1 et 3" in main.store.lire("f3").diagnostic["refus"]
    etat = client.get("/api/etat").json()
    assert etat["reglages"]["replicas_max"] == 3
    incidents = client.get("/api/incidents").json()
    assert incidents and all("jeton" not in i for i in incidents)
    os.remove(config.FICHIER_REGLAGES)
    assert config.reglages()["modele"] == config.OLLAMA_MODELE


def test_calcul_memoire_verifie(monkeypatch):
    """Cas réel : besoin de 64M bien lu, mais 128Mi proposés. Le code refait l'addition et laisse le modèle corriger, une fois."""
    def rep(memoire, **k):
        return json.dumps({"cause": "OOM", "action": "augmenter_memoire", "parametres": {"conteneur": "stress", "memoire": memoire, "besoin": "64M", **k}})
    recus = []

    def essai(*reponses, **reglages):
        file = list(reponses)
        monkeypatch.setattr(llm, "_demande", lambda m, *_: recus.append([x["content"] for x in m]) or file.pop(0))
        return llm.diagnostiquer({"nom": "x"}, FAITS_OOM, {"modele": "m", "temperature": 0, **reglages})["parametres"]["memoire"]
    assert essai(rep("128Mi"), rep("80Mi")) == "80Mi" and "= 80Mi" in recus[-1][-1]
    assert '"memoire_max_autorisee": "1024Mi"' in recus[0][1]
    assert essai(rep("96Mi")) == "96Mi" and essai(rep("128Mi"), "pas du json") == "128Mi"     # arrondi accepté ; jamais de diagnostic perdu
    assert essai(rep("128Mi"), rep("80Mi"), consignes="Lis toujours le PVC.") == "80Mi"        # une consigne sans rapport ne change rien
    assert essai(rep("128Mi"), consignes="Le double plus 64Mi.") == "128Mi"                    # la règle de l'équipe l'emporte
