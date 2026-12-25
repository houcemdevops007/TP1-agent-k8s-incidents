"""Tests des fonctions ajoutées à la console : rôles, santé, fiche incident, décisions, flux en direct, historique,
paramètres, silences, pannes, banc de test, aperçu PromQL et intégrations. Sans cluster ni réseau."""
import asyncio
import base64
import json
import time
from types import SimpleNamespace as N

import httpx
import kubernetes
import pytest
from fastapi.testclient import TestClient

from test_console import FauxCRD, console  # noqa: F401  (console est une fixture)

from app import llm  # noqa: E402
from console import agents, banc, integrations, mlops, operateur, pannes, regles, securite, web  # noqa: E402


class FauxCore:
    """CoreV1Api en mémoire : Secrets, ConfigMaps, pods."""
    def __init__(self):
        self.secrets, self.cms, self.pods = {}, {}, []

    def read_namespaced_secret(self, nom, ns):
        if nom not in self.secrets:
            raise kubernetes.client.ApiException(status=404)
        return N(data={k: base64.b64encode(v.encode()).decode() for k, v in self.secrets[nom].items()})

    def replace_namespaced_secret(self, nom, ns, corps):
        if nom not in self.secrets:
            raise kubernetes.client.ApiException(status=404)
        self.secrets[nom] = dict(corps["stringData"])

    def create_namespaced_secret(self, ns, corps):
        self.secrets[corps["metadata"]["name"]] = dict(corps["stringData"])

    def read_namespaced_config_map(self, nom, ns):
        if nom not in self.cms:
            raise kubernetes.client.ApiException(status=404)
        return N(data=self.cms[nom])

    def replace_namespaced_config_map(self, nom, ns, corps):
        if nom not in self.cms:
            raise kubernetes.client.ApiException(status=404)
        self.cms[nom] = corps["data"]

    def create_namespaced_config_map(self, ns, corps):
        self.cms[corps["metadata"]["name"]] = corps["data"]

    def list_namespaced_pod(self, ns, label_selector=""):
        return N(items=self.pods)


class Reponse:
    def __init__(self, statut=200, corps=None, texte=None, entetes=None):
        self.status_code, self._corps = statut, corps
        self.text = texte if texte is not None else json.dumps(corps)
        self.headers = entetes or {"content-type": "application/json"}

    def json(self):
        return self._corps if self._corps is not None else json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("erreur", request=None, response=self)


@pytest.fixture()
def plus(console, monkeypatch):
    client, crd = console
    core = FauxCore()
    monkeypatch.setattr(web, "_core", lambda: core)
    crd.replace_namespaced_custom_object = lambda g, v, ns, pl, nom, corps: crd.objets.__setitem__((pl, nom), corps)
    monkeypatch.setattr(web, "JETON_CONSOLE", "jeton-test")
    return client, crd, core


# ---------------------------------------------------------------- rôles

def test_roles(plus, monkeypatch):
    client, _, _ = plus
    assert client.get("/api/moi").json() == {"role": "formateur", "protege": False}   # sans mot de passe
    monkeypatch.setattr(securite, "MOT_DE_PASSE", "formateur-2026")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    assert client.get("/api/moi").json()["role"] == "candidat"
    assert client.put("/api/configuration", json={"modele": "m", "temperature": 0.1}).status_code == 403
    assert client.delete("/api/regles/x").status_code == 403
    assert client.post("/api/mlops/examens", json={"variantes": ["base"]}).status_code == 403
    assert client.post("/api/mlops/mettre-en-service", json={"run_id": "a" * 32}).status_code == 403
    assert client.post("/api/connexion", json={"mot_de_passe": "faux"}).status_code == 401
    assert client.post("/api/connexion", json={"mot_de_passe": "formateur-2026"}).status_code == 200
    assert client.get("/api/moi").json()["role"] == "formateur"
    assert client.put("/api/configuration", json={"modele": "m", "temperature": 0.1}).status_code == 200
    client.post("/api/deconnexion")
    assert client.get("/api/moi").json()["role"] == "candidat"
    assert client.get("/api/resume").status_code == 200        # la lecture reste ouverte


# ---------------------------------------------------------------- santé, indicateurs, fiche, décisions

def test_sante_des_composants(plus, monkeypatch):
    client, crd, core = plus
    monkeypatch.setattr(web, "_ping", lambda url, timeout=3, **kw: ("alertmanager" not in url, "HTTP 200"))
    core.pods = [N(status=N(container_statuses=[N(name="operateur", ready=True, restart_count=0)]))]
    crd.objets[("configurationagents", "agent")] = {"spec": {"modele": "qwen2.5:7b", "temperature": 0.1, "consignes": ""}}
    etats = {c["id"]: c for c in client.get("/api/sante").json()["composants"]}
    assert etats["agent"]["ok"] and etats["llm"]["ok"] and etats["prometheus"]["ok"] and etats["operateur"]["ok"]
    assert etats["alertmanager"]["ok"] is False and etats["synchro"]["ok"] is True
    crd.objets[("configurationagents", "agent")]["spec"]["temperature"] = 0.5
    assert "temperature" in {c["id"]: c for c in client.get("/api/sante").json()["composants"]}["synchro"]["detail"]


def test_indicateurs():
    t = 1000.0
    incidents = [
        {"alerte": "PodOOMKilled", "debut": t, "fin": t + 300, "etat": "resolu", "action_appliquee": "x",
         "diagnostic": {"action": "augmenter_memoire"}, "decision": {"decision": "approuvee"}, "avis": {"note": 1},
         "chronologie": [{"t": t, "etape": "alerte_recue"}, {"t": t + 20, "etape": "diagnostic"}]},
        {"alerte": "PodOOMKilled", "debut": t, "fin": 0, "etat": "refuse", "action_appliquee": "",
         "diagnostic": {"action": "redemarrer"}, "decision": {"decision": "refusee"}, "avis": {"note": -1},
         "chronologie": [{"t": t + 40, "etape": "diagnostic"}]},
        {"alerte": "PodCrashLoop", "debut": t, "fin": 0, "etat": "ouvert", "diagnostic": {"action": "aucune"},
         "chronologie": []},
    ]
    i = web.indicateurs(incidents)
    assert i["analyse_moyenne_s"] == 30 and i["actions_proposees"] == 2 and i["part_approuvee"] == 50
    assert i["actions_refusees_humain"] == 1 and i["part_avis_positifs"] == 50
    assert i["par_alerte"] == {"PodOOMKilled": 2, "PodCrashLoop": 1} and i["resolution_mediane_s"] == 300


def test_decision_et_avis_relayes_avec_le_jeton(plus, monkeypatch):
    client, _, _ = plus
    envoyes = []
    monkeypatch.setattr(httpx, "post", lambda url, json=None, timeout=None, headers=None:
                        envoyes.append((url, json, headers)) or Reponse(corps={"etat": "refuse"}))
    r = client.post("/api/incidents/abc/decision", json={"decision": "refuser", "raison": "démo"})
    assert r.json() == {"etat": "refuse"}
    url, corps, entetes = envoyes[-1]
    assert url.endswith("/api/incidents/abc/decision") and entetes == {"X-Jeton-Console": "jeton-test"}
    assert corps["par"] == "console (formateur)"
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Reponse(409, {"detail": "plus de décision possible"}))
    r = client.post("/api/incidents/abc/decision", json={"decision": "approuver"})
    assert r.status_code == 409 and "plus de décision" in r.json()["detail"]
    monkeypatch.setattr(web, "JETON_CONSOLE", "")
    assert client.post("/api/incidents/abc/avis", json={"note": 1}).status_code == 503


def test_flux_en_direct(monkeypatch):
    listes = iter([[{"empreinte": "a", "etat": "ouvert", "alerte": "A", "namespace": "demo", "pod": "p"}],
                   [{"empreinte": "a", "etat": "ouvert", "alerte": "A", "namespace": "demo", "pod": "p"}],
                   [{"empreinte": "a", "etat": "resolu", "alerte": "A", "namespace": "demo", "pod": "p"},
                    {"empreinte": "b", "etat": "en_analyse", "alerte": "B", "namespace": "demo", "pod": "q"}]])
    monkeypatch.setattr(web, "_incidents", lambda: next(listes))

    async def recolter():
        return [m async for m in web.evenements(intervalle=0, tours=3)]
    messages = asyncio.run(recolter())
    assert messages[0].startswith("event: incidents") and '"initial": true' in messages[0]
    assert messages[1] == ": ping\n\n"
    donnees = json.loads(messages[2].split("data: ")[1])
    assert donnees["nouveaux"][0]["alerte"] == "B" and donnees["changes"] == ["a"] and donnees["ouverts"] == 1


# ---------------------------------------------------------------- historique, paramètres

def test_historique_et_retour_arriere(plus):
    client, crd, core = plus
    from console import operateur
    v = operateur.ajouter_version([], {"modele": "a", "temperature": 0.1, "consignes": ""}, "d1", "console")
    v = operateur.ajouter_version(v, {"modele": "a", "temperature": 0.1, "consignes": ""}, "d2")   # identique : ignorée
    v = operateur.ajouter_version(v, {"modele": "b", "temperature": 0.3, "consignes": "Sois bref.\nCite les faits."}, "d3")
    assert [x["version"] for x in v] == [1, 2]
    core.cms["agent-ia-historique"] = {"versions.json": json.dumps(v)}
    h = client.get("/api/configuration/historique").json()["versions"]
    assert h[0]["version"] == 2 and "+modele : \"b\"" in h[0]["ecart"] and "+  Sois bref." in h[0]["ecart"]
    crd.objets[("configurationagents", "agent")] = {"metadata": {"name": "agent"}, "spec": {"modele": "b"}}
    assert client.post("/api/configuration/restaurer/1").json() == {"restauree": 1}
    cr = crd.objets[("configurationagents", "agent")]
    assert cr["spec"]["modele"] == "a" and "retour à la version 1" in cr["metadata"]["annotations"][f"{regles.GROUPE}/modifie-par"]
    assert client.post("/api/configuration/restaurer/9").status_code == 404


def test_parametres_llm_et_smtp(plus, monkeypatch):
    client, crd, core = plus
    p = client.get("/api/parametres").json()
    assert p["llm"]["api"] == "ollama" and p["secrets"] == {"llm_cle": False, "smtp_mot_de_passe": False}
    corps = {"llm": {"api": "openai", "url": "https://openrouter.ai/api"},
             "smtp": {"hote": "smtp.gmail.com", "port": 587, "tls": True, "utilisateur": "a@gmail.com",
                      "expediteur": "a@gmail.com", "destinataire": "astreinte@exemple.com"},
             "llm_cle": "sk-or-1", "smtp_mot_de_passe": "abcd"}
    assert client.put("/api/parametres", json=corps).status_code == 200
    cr = crd.objets[("configurationagents", "agent")]
    assert cr["spec"]["llm"]["api"] == "openai" and cr["spec"]["modele"] == "qwen2.5:7b"   # créée à partir de l'agent
    assert "sk-or-1" not in json.dumps(cr)                                                 # jamais dans la CR
    assert core.secrets["agent-ia-secrets"] == {"llm_cle": "sk-or-1", "smtp_mot_de_passe": "abcd"}
    client.put("/api/parametres", json={**corps, "llm_cle": "", "smtp_mot_de_passe": ""})   # vides : inchangés
    assert core.secrets["agent-ia-secrets"]["llm_cle"] == "sk-or-1"
    client.put("/api/parametres", json={**corps, "llm_cle": "", "smtp_mot_de_passe": "", "effacer": ["smtp_mot_de_passe"]})
    assert core.secrets["agent-ia-secrets"] == {"llm_cle": "sk-or-1"}
    assert client.get("/api/parametres").json()["llm"]["url"] == "https://openrouter.ai/api"
    corps_mauvais = {**corps, "llm": {"api": "autre", "url": "ftp://x"}}
    assert client.put("/api/parametres", json=corps_mauvais).status_code == 422
    vus = {}
    monkeypatch.setattr(web, "_llm_modeles", lambda api, url, cle="": vus.update(cle=cle) or (True, ["m1", "m2"]))
    r = client.post("/api/parametres/tester-llm", json={"api": "openai", "url": "https://openrouter.ai/api"}).json()
    assert r == {"ok": True, "modeles": ["m1", "m2"], "total": 2} and vus["cle"] == "sk-or-1"   # clé enregistrée
    client.post("/api/parametres/tester-llm", json={"api": "openai", "url": "https://autre.exemple.com"})
    assert vus["cle"] == ""                                       # jamais envoyée à un autre serveur que le sien


def test_parametres_moteur_et_modele_ensemble(plus, monkeypatch):
    client, crd, _ = plus
    corps = {"llm": {"api": "openai", "url": "https://api.openai.com"}, "modele": " gpt-5.4-mini ",
             "smtp": {"hote": "mailpit", "port": 1025, "expediteur": "a@lab", "destinataire": "b@lab"}}
    assert client.put("/api/parametres", json=corps).status_code == 200
    spec = crd.objets[("configurationagents", "agent")]["spec"]
    assert spec["modele"] == "gpt-5.4-mini" and spec["llm"]["url"] == "https://api.openai.com"
    assert client.get("/api/parametres").json()["modele"] == "gpt-5.4-mini"
    client.put("/api/parametres", json={**corps, "modele": ""})                                   # vide : inchangé
    assert crd.objets[("configurationagents", "agent")]["spec"]["modele"] == "gpt-5.4-mini"
    monkeypatch.setattr(web, "_llm_modeles", lambda *a: (True, ["gpt-5.4-mini", "text-embedding-3-small", "whisper-1", "nomic-embed-text:latest"]))
    assert client.post("/api/parametres/tester-llm", json=corps["llm"]).json()["modeles"] == ["gpt-5.4-mini"]
    monkeypatch.setattr(web, "_llm_modeles", lambda *a: (False, "HTTPStatusError : Client error '401 Unauthorized'"))
    r = client.post("/api/parametres/tester-llm", json=corps["llm"]).json()
    assert r["cle_refusee"] and "clé d'API absente" in r["erreur"]


def test_pastille_modele_sans_liste(plus, monkeypatch):
    monkeypatch.setattr(web, "_reglages_en_vigueur", lambda: {"llm_api": "openai", "llm_url": "https://bedrock", "modele": "openai.gpt-oss-20b-1:0"})
    monkeypatch.setattr(web, "_llm_modeles", lambda *a: (True, []))
    assert web._verif_composant("llm")["ok"] is True


# ---------------------------------------------------------------- silences, pannes, aperçu PromQL

def test_silences(plus, monkeypatch):
    client, _, _ = plus
    envoyes = []
    monkeypatch.setattr(httpx, "post", lambda url, timeout=None, json=None: envoyes.append(json) or Reponse(corps={"silenceID": "s1"}))
    assert client.post("/api/silences", json={"commentaire": "rien"}).status_code == 422
    r = client.post("/api/silences", json={"namespace": "demo", "alerte": "PodCrashLoop", "duree_min": 30,
                                           "commentaire": "maintenance de la base"})
    assert r.json() == {"id": "s1"}
    m = {x["name"]: x["value"] for x in envoyes[0]["matchers"]}
    assert m == {"alertname": "PodCrashLoop", "namespace": "demo"} and "formateur" in envoyes[0]["createdBy"]


def test_pannes(plus, monkeypatch):
    client, _, _ = plus
    deploiements, actions = {}, []

    class FauxApps:
        def read_namespaced_deployment(self, nom, ns):
            if nom not in deploiements:
                raise kubernetes.client.ApiException(status=404)
            d = deploiements[nom]
            return N(metadata=N(resource_version="7"), spec=N(replicas=1, template=N(spec=N(containers=[N(image=d)]))),
                     status=N(ready_replicas=0))

        def create_namespaced_deployment(self, ns, corps):
            actions.append(("create", corps["metadata"]["name"]))
            deploiements[corps["metadata"]["name"]] = corps["spec"]["template"]["spec"]["containers"][0]["image"]

        def replace_namespaced_deployment(self, nom, ns, corps):
            actions.append(("replace", nom, corps["metadata"]["resourceVersion"]))

        def patch_namespaced_deployment(self, nom, ns, corps):
            deploiements[nom] = corps["spec"]["template"]["spec"]["containers"][0]["image"]
            actions.append(("patch", nom, deploiements[nom]))

        def delete_namespaced_deployment(self, nom, ns):
            deploiements.pop(nom)
            actions.append(("delete", nom))

    monkeypatch.setattr(pannes, "_apps", FauxApps)
    monkeypatch.setattr(pannes, "_core", lambda: N(list_namespaced_pod=lambda ns, label_selector: N(items=[N(status=N(
        container_statuses=[N(state=N(waiting=N(reason="ImagePullBackOff")), last_state=None)]))])))
    monkeypatch.setattr(web, "_charger_k8s", lambda: None)
    monkeypatch.setattr(pannes.objets, "lire", lambda *a: None)
    assert {p["cle"]: p["etat"] for p in client.get("/api/pannes").json()["pannes"]}["image"] == "absente"
    client.post("/api/pannes/image/casser")
    assert actions[:2] == [("create", "web"), ("patch", "web", pannes.IMAGE_CASSEE)]
    etat = {p["cle"]: p for p in client.get("/api/pannes").json()["pannes"]}["image"]
    assert etat["etat"] == "en_panne" and "ImagePullBackOff" in etat["detail"]
    client.post("/api/pannes/image/reparer")
    assert actions[-1] == ("patch", "web", pannes.IMAGE_SAINE)
    client.post("/api/pannes/oom/casser"); client.post("/api/pannes/oom/casser")   # noqa: E702
    assert ("create", "traitement-lots") in actions and ("replace", "traitement-lots", "7") in actions
    client.post("/api/pannes/oom/reparer")
    assert actions[-1] == ("delete", "traitement-lots")
    assert client.post("/api/pannes/inconnue/casser").status_code == 404


def test_apercu_promql(monkeypatch):
    fin = 10_000.0
    monkeypatch.setattr(time, "time", lambda: fin)
    debut = fin - 3600
    # une série présente 10 min d'affilée (déclenche avec for=5m), une autre 2 min seulement (ne déclenche pas)
    longue = [[debut + 600 + 30 * k, "1"] for k in range(21)]
    courte = [[debut + 2400 + 30 * k, "1"] for k in range(5)]
    corps = {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": {"namespace": "demo", "pod": "a", "job": "x"}, "values": longue},
        {"metric": {"namespace": "demo", "pod": "b"}, "values": courte}]}}
    monkeypatch.setattr(httpx, "get", lambda url, timeout=None, params=None: Reponse(corps=corps))
    r = regles.apercu_promql("up == 0", "5m")
    assert r["ok"] and r["series"] == 2 and len(r["declenchements"]) == 1
    assert r["declenchements"][0]["serie"] == {"namespace": "demo", "pod": "a"}
    assert r["declenchements"][0]["declenche_a"] == debut + 600 + 300
    assert max(n for _, n in r["points"]) == 1 and len(r["points"]) == 121


# ---------------------------------------------------------------- banc de test

def test_banc(monkeypatch):
    def faux_ollama(messages, modele, t, url):
        if modele == "petit":   # invente une action et rate le JSON la première fois
            return "pas du json" if "Réponse invalide" not in messages[-1]["content"] else json.dumps(
                {"cause": "?", "action": "redemarrer"})
        attendu = {"PodImageIntrouvable": "revenir_version_precedente", "PodOOMKilled": "augmenter_memoire",
                   "PodCrashLoop": "aucune"}
        nom = json.loads(messages[1]["content"].split("\n")[1])["nom"]
        return json.dumps({"cause": "ok", "action": attendu[nom],
                           "parametres": {"memoire": "64Mi", "conteneur": "stress"} if nom == "PodOOMKilled" else {}})
    monkeypatch.setattr(llm, "demande_ollama", faux_ollama)
    b = banc.Banc(variantes=[banc.Variante(nom="7B", modele="qwen2.5:7b"), banc.Variante(nom="1.5B", modele="petit")],
                  repetitions=2)
    job = banc.lire(banc.lancer(b, en_arriere_plan=False))
    assert job["etat"] == "termine" and job["fait"] == job["total"] == 16   # 4 pannes × 2 variantes × 2 essais
    resume = {r["variante"]: r for r in job["resume"]}
    assert resume["7B"]["bonnes_actions"] == 100 and resume["7B"]["json_valides"] == 100 and resume["7B"]["stable"]
    assert resume["1.5B"]["bonnes_actions"] == 0 and resume["1.5B"]["json_valides"] == 0
    assert all("cle" not in v for v in job["variantes"])
    with pytest.raises(ValueError):
        banc.lancer(banc.Banc(variantes=[banc.Variante(nom="a", modele="m"), banc.Variante(nom="a", modele="n")]))


# ---------------------------------------------------------------- intégrations

def test_mcp_liste_et_appel(monkeypatch):
    vus = []

    def faux_post(url, json=None, headers=None, timeout=None):
        vus.append((json.get("method"), headers.get("Mcp-Session-Id")))
        if json["method"] == "initialize":
            return Reponse(corps={"jsonrpc": "2.0", "id": 1, "result": {}}, entetes={"content-type": "application/json",
                                                                                   "mcp-session-id": "S1"})
        if "id" not in json:
            return Reponse(202, texte="", entetes={})
        if json["method"] == "tools/list":
            data = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                {"name": "decrire_pod", "description": "Décrit un pod.\nDétails…", "annotations": {"readOnlyHint": True},
                 "inputSchema": {"properties": {"namespace": {}, "pod": {}}}},
                {"name": "redemarrer_deployment", "description": "Écriture", "annotations": {"readOnlyHint": False}}]}}
            return Reponse(texte=f"event: message\ndata: {json_dumps(data)}\n\n", entetes={"content-type": "text/event-stream"})
        data = {"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "pod OK"}], "isError": False}}
        return Reponse(texte=f"data: {json_dumps(data)}\n\n", entetes={"content-type": "text/event-stream"})
    json_dumps = json.dumps
    monkeypatch.setattr(httpx, "post", faux_post)
    conf = integrations.fusionner({})
    outils = integrations.mcp_outils(conf)
    assert outils[0] == {"nom": "decrire_pod", "description": "Décrit un pod.", "lecture_seule": True,
                         "parametres": ["namespace", "pod"]}
    assert ("tools/list", "S1") in vus and ("notifications/initialized", "S1") in vus
    assert integrations.mcp_appeler(conf, "decrire_pod", {"namespace": "demo", "pod": "p"})["texte"] == "pod OK"
    with pytest.raises(PermissionError):
        integrations.mcp_appeler(conf, "redemarrer_deployment", {})


def test_langfuse_et_etats(monkeypatch):
    envoyes = []
    monkeypatch.setattr(httpx, "post", lambda url, auth=None, timeout=None, json=None:
                        envoyes.append((url, auth, json)) or Reponse(corps={}))
    conf = integrations.fusionner({"langfuse": {"url": "http://outils:3000", "dataset": "incidents"}})
    secrets = {"langfuse": {"cle_publique": "pk", "cle_secrete": "sk"}}
    jeu = [{"empreinte": "e1", "alerte": "PodOOMKilled", "faits": {"pod": "p"}, "attendu": {"action": "augmenter_memoire"},
            "diagnostic": {"action": "augmenter_memoire"}, "note": 1}]
    r = integrations.langfuse_exporter(conf, secrets, jeu)
    assert r["elements"] == 1 and envoyes[0][0].endswith("/api/public/v2/datasets") and envoyes[0][1] == ("pk", "sk")
    item = envoyes[1][2]
    assert item["datasetName"] == "incidents" and item["id"] == "incidents-e1" and item["expectedOutput"]["action"]

    def faux_get(url, timeout=None, **kw):
        if "mlflow" in url:
            return Reponse(corps={"registered_models": [{"name": "anomalies-alice", "aliases": [{"alias": "champion", "version": "3"}],
                                                         "latest_versions": [{"version": "3"}]}]})
        if "argo" in url:
            return Reponse(corps={"items": [{"metadata": {"name": "anomalies-x"}, "status": {"phase": "Succeeded"}}]})
        raise httpx.ConnectError("injoignable")
    monkeypatch.setattr(httpx, "get", faux_get)
    monkeypatch.setattr(integrations, "mcp_outils", lambda c: [{"nom": "x"}])
    monkeypatch.setattr(integrations, "_rag_connexion", lambda c, s: (_ for _ in ()).throw(OSError("base absente")))
    conf = integrations.fusionner({"mlflow": {"url": "http://mlflow:5000"}})
    etats = {e["id"]: e for e in integrations.etats(conf, {})}
    assert etats["mlflow"]["modeles"] == [{"nom": "anomalies-alice", "champion": "3", "versions": ["3"]}]
    assert etats["argo"]["workflows"][0]["phase"] == "Succeeded" and etats["mcp"]["ok"]
    assert etats["rag"]["ok"] is False and etats["langfuse"]["ok"] is None and etats["anomalies"]["ok"] is False


def test_integrations_enregistrement(plus):
    client, _, core = plus
    r = client.put("/api/integrations", json={"config": {"langfuse": {"url": "http://outils:3000", "inconnu": "x"},
                                                         "pirate": {"url": "x"}},
                                              "secrets": {"langfuse": {"cle_secrete": "sk"}, "pirate": {"a": "b"}}})
    assert r.status_code == 200
    conf = json.loads(core.cms["agent-ia-integrations"]["integrations.json"])
    assert conf["langfuse"] == {"url": "http://outils:3000", "candidat": "", "incidents": "non", "dataset": "agent-ia-incidents"} and "pirate" not in conf
    assert core.secrets["agent-ia-integrations"] == {"langfuse.cle_secrete": "sk"}
    conf2, secrets = web._integrations()
    assert secrets == {"langfuse": {"cle_secrete": "sk"}} and conf2["mcp"]["url"].endswith("/mcp")


def test_rag(monkeypatch):
    class Cnx:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, p):
            if "tsv @@" in sql:
                return N(fetchall=lambda: [("oom.md", "OOM", "Diagnostic", "Augmenter la limite", 0.5),
                                           ("image.md", "Image", "Retour", "rollout undo", 0.2)])
            return N(fetchall=lambda: [("oom.md", "OOM", "Diagnostic", "Augmenter la limite", 0.9)])
    monkeypatch.setattr(integrations, "_rag_connexion", lambda c, s: Cnx())
    monkeypatch.setattr(httpx, "post", lambda url, timeout=None, json=None: Reponse(corps={"embeddings": [[0.1, 0.2]]}))
    r = integrations.rag_chercher(integrations.fusionner({}), {}, "conteneur OOMKilled", "hybride", 2, "http://ollama")
    assert [x["source"] for x in r] == ["oom.md", "image.md"]


def test_comparer_sans_et_avec_runbooks(plus, monkeypatch):
    """L'interrupteur arrive dans la ConfigurationAgent ; bac à sable et banc ajoutent les runbooks sur demande."""
    client, crd, core = plus
    monkeypatch.setattr(securite, "MOT_DE_PASSE", "")
    conf = {"modele": "m", "temperature": 0.1, "mcp": {"actif": True, "tours": 4}, "rag": {"actif": True, "nombre": 2}}
    assert client.put("/api/configuration", json=conf).status_code == 200
    assert crd.objets[("configurationagents", "agent")]["spec"]["rag"] == {"actif": True, "nombre": 2}
    assert crd.objets[("configurationagents", "agent")]["spec"]["mcp"] == {"actif": True, "tours": 4}
    assert operateur.reglages_depuis_spec(conf) == {"modele": "m", "temperature": 0.1, "mcp_actif": True, "mcp_tours": 4,
                                                        "rag_actif": True, "rag_nombre": 2}

    extrait = {"source": "rb-02-oomkilled.md", "titre": "OOM", "section": "Correction", "extrait": "double + 64Mi", "score": 1}
    monkeypatch.setattr(web.agent_runbooks, "chercher", lambda q, n, r, c, mdp: ([extrait], ""))

    def modele(messages, *_):
        avec = "RUNBOOKS" in messages[1]["content"]
        return json.dumps({"cause": "x", "action": "augmenter_memoire", "runbook": "rb-02-oomkilled.md" if avec else None,
                           "parametres": {"conteneur": "stress", "memoire": "128Mi" if avec else "64Mi"}})
    monkeypatch.setattr(llm, "_demande", modele)
    monkeypatch.setattr(llm, "demande_ollama", modele)
    essai = {"scenario": "oom", "modele": "m", "temperature": 0.1}
    sans = client.post("/api/bac-a-sable", json=essai).json()
    avec = client.post("/api/bac-a-sable", json={**essai, "rag": True}).json()
    assert sans["memoire"]["proposee"] == "64Mi" and sans["runbooks"] == []
    assert avec["memoire"]["proposee"] == "128Mi" and avec["diagnostic"]["runbook"] == "rb-02-oomkilled.md"

    b = banc.Banc(variantes=[banc.Variante(nom="sans", modele="m"), banc.Variante(nom="avec", modele="m", rag=True)], scenarios=["oom"])
    job = banc.lire(banc.lancer(b, en_arriere_plan=False, chercheur=web._runbooks_pour))
    assert {r["variante"]: r["memoires"]["oom"] for r in job["resume"]} == {"sans": ["64Mi"], "avec": ["128Mi"]}

    monkeypatch.setattr(web.agent_runbooks, "chercher", lambda *a: 1 / 0)
    r = client.post("/api/bac-a-sable", json={**essai, "rag": True}).json()
    assert r["ok"] is False and "base des runbooks" in r["erreur"]


def test_enquete_mcp(plus, monkeypatch):
    """La console relaie vers le service enquêteur du TP2 ; elle n'exécute rien elle-même."""
    client, _, _ = plus
    vus = []

    def service(methode, url, json=None, timeout=None):
        vus.append((methode, url, json))
        if url.endswith("/arreter"):
            return httpx.Response(404, json={"detail": "enquête inconnue"}, request=httpx.Request(methode, url))
        corps = {"modeles": ["qwen2.5-coder:7b"], "defaut": "qwen2.5:7b"} if url.endswith("/modeles") else {"id": "a1b2c3d4e5f6"} if methode == "POST" else []
        return httpx.Response(200, json=corps, request=httpx.Request(methode, url))
    monkeypatch.setattr(httpx, "request", service)
    assert client.get("/api/enquetes").json() == {"enquetes": [], "modeles": ["qwen2.5-coder:7b"], "defaut": "qwen2.5:7b"}
    assert client.post("/api/enquetes", json={"question": "Quels pods sont en panne ?", "mode": "comparer"}).json()["id"] == "a1b2c3d4e5f6"
    assert vus[-1] == ("POST", "http://enqueteur.agent-ia.svc:8080/api/enquetes",
                       {"question": "Quels pods sont en panne ?", "mode": "comparer", "modele": ""})
    assert client.post("/api/enquetes/a1b2c3d4e5f6/arreter").status_code == 404
    n = len(vus)
    assert client.get("/api/enquetes/..%2Fsante").status_code in (404, 422) and client.get("/api/enquetes/pasunid").status_code == 422
    assert client.post("/api/enquetes", json={"question": "Quels pods ?", "mode": "shell"}).status_code == 422 and len(vus) == n

    def panne(*a, **k):
        raise httpx.ConnectError("refusé")
    monkeypatch.setattr(httpx, "request", panne)
    r = client.get("/api/enquetes")
    assert r.status_code == 502 and "partie 8.5" in r.json()["detail"]


# ---------------------------------------------------------------- page MLOps (TP4)

RUN = "a" * 32


def run_mlflow(id_, variante, note, verdict="", exp="7", consignes="", workflow="evaluation-agent-1", modele="qwen2.5:7b", pannes=mlops.PANNES):
    kv = lambda d: [{"key": k, "value": v} for k, v in d.items()]  # noqa: E731
    return {"info": {"run_id": id_, "experiment_id": exp, "status": "FINISHED", "start_time": 1000},
            "data": {"metrics": kv({"note": note, "actions_refusees": 0, "duree_moyenne_s": 3, **{f"panne_{p}": 1 for p in pannes}}),
                     "params": kv({"modele": modele, "variante": variante, "temperature": "0.1", "avec_rag": "True", "avec_mcp": "True"}),
                     "tags": kv({"workflow": workflow, "verdict": verdict, "consignes": consignes, "type": "evaluation-agent"})}}


@pytest.fixture()
def mlflow_argo(plus, monkeypatch):
    client, crd, core = plus
    core.cms["agent-ia-integrations"] = {"integrations.json": json.dumps({"mlflow": {"url": "http://mlflow:5000", "experience": "tp4-alice"}})}
    core.cms["variantes-prompt"] = {"prudent.txt": "x", "base.txt": ""}
    crd.objets[("configurationagents", "agent")] = {"metadata": {"name": "agent"}, "spec": {
        "modele": "qwen2.5:7b", "temperature": 0.1, "consignes": "", "mcp": {"actif": True}}}
    runs = {RUN: run_mlflow(RUN, "prudent", 92, "possible", consignes="Sois prudent."), "b" * 32: run_mlflow("b" * 32, "en-service", 67, "déjà en service")}
    appels = []

    def requete(methode, url, timeout=None, params=None, json=None):
        appels.append((url.rsplit("mlflow/", 1)[-1], json))
        if url.endswith("get-by-name"):
            return Reponse(corps={"experiment": {"experiment_id": "7"}})
        if url.endswith("experiments/search"):
            return Reponse(corps={"experiments": [{"experiment_id": "7", "name": "tp4-alice"}, {"experiment_id": "9", "name": "tp4-anonyme"}]})
        if json and json.get("experiment_ids") == ["9"]:
            return Reponse(corps={"runs": [run_mlflow("c" * 32, "prudent", 92, exp="9")]})
        if url.endswith("runs/get"):
            return Reponse(corps={"run": runs[params["run_id"]]})
        return Reponse(corps={"runs": [] if "champion" in (json or {}).get("filter", "") else list(runs.values())})
    monkeypatch.setattr(httpx, "request", requete)
    monkeypatch.setattr(httpx, "get", lambda url, **k: Reponse(corps={"items": [
        {"metadata": {"name": "evaluation-agent-1"}, "status": {"phase": "Running", "progress": "2/6", "startedAt": "2026-12-23T03:00:00Z"}}]}))
    return client, crd, runs, appels


def test_mlops_rassemble_argo_et_mlflow(mlflow_argo):
    r = mlflow_argo[0].get("/api/mlops").json()
    assert r["consignes"] == {"base": "", "prudent": "x"} and not r["examens"][0]["partiel"]
    assert r["variantes"] == ["base", "prudent"] and r["workflows"][0]["progression"] == "2/6" and not r["erreurs"]
    assert [c["variante"] for c in r["examens"][0]["runs"]] == ["prudent", "en-service"] and r["examens"][0]["runs"][0]["pannes"]["image"] == 1


def test_mlops_dit_ou_sont_les_examens(mlflow_argo):
    client, _, runs, _ = mlflow_argo
    assert client.get("/api/mlops").json()["ailleurs"] == []
    runs.clear()
    r = client.get("/api/mlops").json()
    assert r["examens"] == [] and r["experience"] == "tp4-alice" and r["ailleurs"] == ["tp4-anonyme"]


def test_mlops_sans_rien_installe(plus, monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("x")))
    r = plus[0].get("/api/mlops").json()
    assert "page Intégrations" in r["erreurs"]["mlflow"] and "Argo" in r["erreurs"]["argo"] and r["variantes"] == []


def test_mlops_lancer_un_examen(mlflow_argo, monkeypatch):
    client, envoyes = mlflow_argo[0], []
    monkeypatch.setattr(httpx, "post", lambda url, timeout=None, json=None: envoyes.append((url, json)) or Reponse(corps={"metadata": {"name": "evaluation-agent-2"}}))
    assert client.post("/api/mlops/examens", json={"variantes": ["prudent"], "fois": 2, "pannes": ["image", "memoire"]}).json() == {"workflow": "evaluation-agent-2"}
    url, corps = envoyes[0]
    assert url.endswith("/api/v1/workflows/mlops/submit") and {'variantes=["prudent"]', "fois=2", "pannes=image,memoire", "promouvoir=non"} <= set(corps["submitOptions"]["parameters"])
    # ces valeurs finissent dans un script du pipeline : rien d'autre que des noms
    for corps in ({"variantes": ["x'); import os"]}, {"variantes": ["base"], "modeles": ["a'b"]}, {"variantes": []}, {"variantes": ["base"], "pannes": ["inconnue"]}):
        assert client.post("/api/mlops/examens", json=corps).status_code == 422
    assert len(envoyes) == 1


def test_mlops_mettre_en_service(mlflow_argo, monkeypatch):
    client, crd, runs, appels = mlflow_argo
    r = client.post("/api/mlops/mettre-en-service", json={"run_id": RUN})
    spec = crd.objets[("configurationagents", "agent")]["spec"]
    assert r.status_code == 200 and spec["consignes"] == "Sois prudent." and spec["rag"] == {"actif": True} and spec["mcp"] == {"actif": True}
    assert ("runs/set-tag", {"run_id": RUN, "key": "champion", "value": "oui"}) in appels
    # la configuration n'est plus celle qui a été comparée : le même bouton ne marche plus
    r = client.post("/api/mlops/mettre-en-service", json={"run_id": RUN})
    assert r.status_code == 409 and "a changé depuis" in r.json()["detail"]


def test_mlops_examen_partiel_pas_de_mise_en_service(mlflow_argo):
    client, crd, runs, _ = mlflow_argo
    runs[RUN] = run_mlflow(RUN, "prudent", 100, "possible", consignes="Sois prudent.", pannes=("image", "memoire"))
    r = client.post("/api/mlops/mettre-en-service", json={"run_id": RUN})
    assert r.status_code == 409 and "2 pannes sur 12" in r.json()["detail"]
    assert crd.objets[("configurationagents", "agent")]["spec"]["consignes"] == ""


def test_mlops_le_verdict_du_pipeline_prime(mlflow_argo, monkeypatch):
    client, crd, runs, _ = mlflow_argo
    runs[RUN] = run_mlflow(RUN, "prudent", 100, "1 action(s) bloquée(s) par les garde-fous")
    assert client.post("/api/mlops/mettre-en-service", json={"run_id": RUN}).status_code == 409
    runs[RUN] = run_mlflow(RUN, "prudent", 100, "possible", exp="8")          # le run d'un autre candidat
    assert client.post("/api/mlops/mettre-en-service", json={"run_id": RUN}).status_code == 409
    assert crd.objets[("configurationagents", "agent")]["spec"]["consignes"] == ""


# ---------------------------------------------------------------- agents des projets Jenkins et Argo CD

INCIDENT_AGENT = {
    "id": "abc1234567", "cle": "image-docker", "titre": "image-docker n°5 : FAILURE", "etat": "ouvert", "debut": 100.0, "fin": 0, "avis": 1, "alerte": {"job": "image-docker"},
    "chronologie": [{"t": 100, "etape": "detecte", "detail": "image-docker"}, {"t": 120, "etape": "diagnostic", "detail": "lancer_job (20 s)"},
                    {"t": 120, "etape": "refusee_par_le_code", "detail": "job interdit"}],
    "analyse": {"niveau": 3, "modele": "qwen2.5:7b", "refus": "job interdit", "faits": {"a": 1}, "message": "m", "systeme": "s", "duree_s": 20,
                "diagnostic": {"cause": "disque plein", "action": "lancer_job", "parametres": {}}, "runbooks": [{"source": "ci-01.md", "section": "Correction", "extrait": "x"}],
                "enquete": {"duree_s": 9, "erreur": "", "resume": "fini", "evenements": [
                    {"t": 101, "type": "outils", "noms": ["a", "b"]}, {"t": 102, "type": "appel", "id": "1", "outil": "decrire_build", "arguments": {}},
                    {"t": 102, "type": "appel", "id": "2", "outil": "lire_log", "arguments": {}}, {"t": 103, "type": "resultat", "id": "1", "outil": "decrire_build", "texte": "abcd"},
                    {"t": 103, "type": "resultat", "id": "2", "outil": "lire_log", "texte": "ef"}, {"t": 105, "type": "appel", "id": "3", "outil": "chercher_dans_log", "arguments": {}},
                    {"t": 106, "type": "resultat", "id": "3", "outil": "chercher_dans_log", "texte": "ok"}, {"t": 110, "type": "fin", "texte": "fini"}]}}}


@pytest.fixture()
def projets(plus, monkeypatch):
    """Un agent Jenkins qui répond, un agent Argo CD en panne."""
    client, _, core = plus
    core.cms["agent-ia-integrations"] = {"integrations.json": json.dumps({"jenkins": {"url": "http://jenkins-agent:8090/"}, "gitops": {"url": "http://absent"}})}
    core.secrets["agent-ia-integrations"] = {"jenkins.mot_de_passe": "secret-jenkins"}
    appels, etat = [], {"reglages": {"niveau": 2, "modele": "qwen2.5:7b"}, "niveaux": {"1": "a", "2": "b", "3": "c"}, "actions": {}, "liens": {}, "veille": {"ok": True, "detail": "ok"}}

    def requete(methode, url, json=None, timeout=0, auth=None):
        if url.startswith("http://absent"):
            raise httpx.ConnectError("refusé")
        appels.append((methode, url, json))
        if auth != ("equipe", "secret-jenkins"):
            return Reponse(401, {"detail": "non"})
        if url.endswith("/api/etat"):
            return Reponse(corps=etat)
        if url.endswith("/decision"):
            return Reponse(409, {"detail": "refusé par les garde-fous : job interdit"})
        if url.endswith("/api/reglages"):
            return Reponse(corps={"niveau": 1, **json})
        if url.endswith("/api/incidents"):
            return Reponse(corps=[{"id": "abc1234567", "etat": "ouvert"}])
        return Reponse(corps=INCIDENT_AGENT)
    monkeypatch.setattr(httpx, "request", requete)
    agents._resolus.clear()
    return client, core, appels


def test_agents_un_en_panne_n_empeche_pas_l_autre(projets):
    r = projets[0].get("/api/agents")
    j, g = r.json()["agents"]
    assert (j["en_cours"], j["erreur"]) == (1, "") and "injoignable" in g["erreur"]
    page = projets[0].get("/api/agents/jenkins")
    assert page.json()["niveau"] == 2 and page.json()["incidents"][0]["diagnostic"]["refus"] == "job interdit"
    assert "injoignable" in projets[0].get("/api/agents/gitops").json()["erreur"]
    assert "secret-jenkins" not in r.text + page.text


def test_agent_incident_au_format_de_la_console(projets):
    i = projets[0].get("/api/agents/jenkins/incidents/abc1234567").json()
    assert (i["alerte"], i["pod"], i["fin"], i["avis"]["note"]) == ("image-docker n°5", "FAILURE", None, 1)
    assert [c["etape"] for c in i["chronologie"]] == ["detecte", "faits_collectes", "enquete_tour", "enquete_tour", "enquete_terminee", "runbooks_cherches", "diagnostic", "garde_fous"]
    assert i["chronologie"][2]["detail"] == "tour 1 : decrire_build, lire_log" and "3 appel(s)" in i["chronologie"][4]["detail"]
    q = i["trace"]["enquete"]
    assert q["fin"] == 110 and q["resume"] == "fini" and "fin" not in [e["type"] for e in q["evenements"]]
    assert next(e for e in q["evenements"] if e["type"] == "resultat")["caracteres"] == 4


def test_agent_incident_refuse_puis_resolu():
    refus = {**INCIDENT_AGENT, "chronologie": [{"t": 1, "etape": "refusee", "detail": "par equipe : non"}]}
    assert agents.traduire(refus)["etat"] == "refuse" and agents.traduire(refus)["decision"]["raison"] == "par equipe : non"
    assert agents.traduire({**refus, "etat": "resolu", "fin": 9})["etat"] == "resolu"
    assert agents.traduire({**INCIDENT_AGENT, "analyse": {}, "etat": "en_analyse"})["trace"]["enquete"] is None


def test_agents_non_configures(plus):
    assert [a["configure"] for a in plus[0].get("/api/agents").json()["agents"]] == [False, False]


def test_agent_refus_relaye_et_niveau(projets):
    client, _, appels = projets
    r = client.post("/api/agents/jenkins/incidents/abc1234567/decision", json={"approuver": True})
    assert r.status_code == 409 and "job interdit" in r.json()["detail"]
    assert appels[-1] == ("POST", "http://jenkins-agent:8090/api/incidents/abc1234567/decision", {"approuver": True, "raison": ""})
    assert client.put("/api/agents/jenkins/reglages", json={"niveau": 3}).json() == {"niveau": 3}
    assert client.put("/api/agents/jenkins/reglages", json={"niveau": 4}).status_code == 422


def test_agent_reglages_sans_adresse_du_modele(projets):
    client, _, appels = projets
    client.put("/api/agents/jenkins/reglages", json={"modele": "autre", "llm_url": "http://pirate"})
    assert appels[-1][2] == {"modele": "autre"}


def test_agent_mauvais_mot_de_passe_et_chemins_invalides(projets):
    client, core, appels = projets
    core.secrets["agent-ia-integrations"] = {"jenkins.mot_de_passe": "faux"}
    r = client.get("/api/agents/jenkins/incidents/abc1234567")
    assert r.status_code == 502 and "mot de passe" in r.json()["detail"]
    n = len(appels)
    assert client.get("/api/agents/jenkins/incidents/..%2Freglages").status_code == 404
    assert client.get("/api/agents/autre/incidents/abc1234567").status_code == 404
    assert len(appels) == n


def test_agents_candidat_en_lecture_seule(projets, monkeypatch):
    client, _, appels = projets
    monkeypatch.setattr(securite, "MOT_DE_PASSE", "formateur-2026")
    assert client.get("/api/agents").status_code == 200
    n = len(appels)
    assert client.post("/api/agents/jenkins/incidents/abc1234567/decision", json={"approuver": True}).status_code == 403
    assert client.post("/api/agents/jenkins/incidents/abc1234567/comparer").status_code == 403
    assert client.post("/api/agents/jenkins/incidents/abc1234567/avis", json={"note": 1}).status_code == 403
    assert client.put("/api/agents/jenkins/reglages", json={"niveau": 1}).status_code == 403
    assert len(appels) == n
