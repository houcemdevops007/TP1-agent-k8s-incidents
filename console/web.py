"""Console de l'agent IA : API JSON + page web. Lit l'agent, Prometheus, Ollama et nos ressources personnalisées."""
import os
import re
import statistics
import time

import httpx
import kubernetes
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import config as agent_config, k8s as agent_k8s, llm as agent_llm
from console import regles
from console.scenarios import SCENARIOS

AGENT_URL = os.environ.get("AGENT_URL", "http://agent-ia.agent-ia.svc:8080")
NAMESPACE = os.environ.get("NAMESPACE", "agent-ia")
GROUPE, VERSION = regles.GROUPE, "v1"
STATIQUE = os.path.join(os.path.dirname(__file__), "static")
NOM_VALIDE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,40}[a-z0-9])?$")

app = FastAPI(title="Console de l'agent IA")
_connecte = False


def _crd() -> kubernetes.client.CustomObjectsApi:
    global _connecte
    if not _connecte:
        try:
            kubernetes.config.load_incluster_config()
        except kubernetes.config.ConfigException:
            kubernetes.config.load_kube_config()
        _connecte = True
    return kubernetes.client.CustomObjectsApi()


def _get(url: str, timeout: float = 5) -> tuple[bool, object]:
    try:
        r = httpx.get(url, timeout=timeout)
        r.raise_for_status()
        return True, r.json()
    except (httpx.HTTPError, ValueError) as e:
        return False, str(e)


# ---------------------------------------------------------------- page

@app.get("/")
def page() -> FileResponse:
    return FileResponse(os.path.join(STATIQUE, "index.html"))


@app.get("/sante")
def sante() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------- vue d'ensemble et incidents

def _incidents() -> list[dict]:
    ok, donnees = _get(f"{AGENT_URL}/api/incidents")
    return donnees if ok else []


@app.get("/api/resume")
def resume() -> dict:
    agent_ok, etat = _get(f"{AGENT_URL}/api/etat")
    ollama_ok, tags = _get(f"{agent_config.OLLAMA_URL}/api/tags")
    prom_ok, _ = _get(f"{regles.PROMETHEUS_URL}/api/v1/status/buildinfo")
    incidents = _incidents()
    maintenant = time.time()
    resolus = [i for i in incidents if i["etat"] == "resolu" and i.get("fin")]
    durees = [i["fin"] - i["debut"] for i in resolus]
    jour = [i for i in incidents if maintenant - i["debut"] < 86400]
    # activité : nombre d'incidents par heure sur 24 h (index 0 = il y a 23 h, 23 = l'heure en cours)
    par_heure = [0] * 24
    for i in jour:
        par_heure[23 - int((maintenant - i["debut"]) // 3600)] += 1
    return {
        "agent": {"ok": agent_ok, "reglages": etat.get("reglages") if agent_ok else None},
        "ollama": {"ok": ollama_ok, "url": agent_config.OLLAMA_URL,
                   "modeles": [m["name"] for m in tags.get("models", [])] if ollama_ok else []},
        "prometheus": {"ok": prom_ok, "url": regles.PROMETHEUS_URL},
        "chiffres": {
            "ouverts": sum(1 for i in incidents if i["etat"] in ("en_analyse", "ouvert", "action_appliquee")),
            "resolus_24h": sum(1 for i in resolus if maintenant - i["fin"] < 86400),
            "mttr_median_s": statistics.median(durees) if durees else None,
            "actions": sum(1 for i in incidents if i.get("action_appliquee")),
            "refus": sum(1 for i in incidents if i.get("diagnostic", {}).get("refus")),
            "total": len(incidents),
        },
        "activite_24h": par_heure,
        "derniers": incidents[:8],
    }


@app.get("/api/incidents")
def incidents() -> list[dict]:
    return _incidents()


# ---------------------------------------------------------------- règles d'alerte

class NouvelleRegle(BaseModel):
    nom: str
    expression: str = Field(min_length=3)
    duree: str = Field(default="1m", pattern=r"^[0-9]+[smh]$")
    severite: str = Field(default="warning", pattern=r"^(info|warning|critical)$")
    resume: str = ""
    description: str = ""


class RequetePromQL(BaseModel):
    expression: str


@app.get("/api/regles")
def lister_regles() -> dict:
    crs = _crd().list_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "reglealertes")["items"]
    ok, donnees = _get(f"{regles.PROMETHEUS_URL}/api/v1/rules?type=alert")
    etats = {}  # nom d'alerte → (état, nb d'alertes actives)
    base = []
    if ok:
        for g in donnees["data"]["groups"]:
            for r in g["rules"]:
                if r.get("labels", {}).get("source") != "tp-agent":
                    continue
                etats[r["name"]] = {"etat": r["state"], "actives": len(r.get("alerts", []))}
                if r.get("labels", {}).get("geree_par") != "console":
                    base.append({"alerte": r["name"], "expression": r["query"], "duree": f"{int(r.get('duration', 0))}s",
                                 "severite": r.get("labels", {}).get("severity", ""), "origine": "manifeste",
                                 "prometheus": etats[r["name"]]})
    console = []
    for cr in crs:
        alerte = regles.nom_alerte(cr["metadata"]["name"])
        console.append({
            "nom": cr["metadata"]["name"], "alerte": alerte, "origine": "console",
            **{k: cr["spec"].get(k, "") for k in ("expression", "duree", "severite", "resume", "description")},
            "operateur": cr.get("status", {}),
            "prometheus": etats.get(alerte, {"etat": "absente", "actives": 0}),
        })
    return {"prometheus_ok": ok, "console": console, "base": base}


@app.post("/api/promql/tester")
def tester(req: RequetePromQL) -> dict:
    return regles.tester_promql(req.expression)


@app.post("/api/regles", status_code=201)
def creer_regle(r: NouvelleRegle) -> dict:
    if not NOM_VALIDE.match(r.nom):
        raise HTTPException(422, "nom invalide : minuscules, chiffres et tirets, 42 caractères au plus")
    test = regles.tester_promql(r.expression)
    if not test["ok"] and "injoignable" not in test["erreur"]:
        raise HTTPException(422, f"requête refusée par Prometheus : {test['erreur']}")
    corps = {"apiVersion": f"{GROUPE}/{VERSION}", "kind": "RegleAlerte",
             "metadata": {"name": r.nom, "namespace": NAMESPACE},
             "spec": {"expression": r.expression, "duree": r.duree, "severite": r.severite,
                      "resume": r.resume, "description": r.description, "actif": True}}
    try:
        _crd().create_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "reglealertes", corps)
    except kubernetes.client.ApiException as e:
        raise HTTPException(409 if e.status == 409 else 500, "une règle porte déjà ce nom" if e.status == 409 else e.reason)
    return {"cree": r.nom, "alerte": regles.nom_alerte(r.nom)}


@app.delete("/api/regles/{nom}")
def supprimer_regle(nom: str) -> dict:
    try:
        _crd().delete_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "reglealertes", nom)
    except kubernetes.client.ApiException as e:
        raise HTTPException(e.status, e.reason)
    return {"supprime": nom}


# ---------------------------------------------------------------- configuration de l'agent et prompt

class Configuration(BaseModel):
    modele: str
    temperature: float = Field(ge=0, le=1)
    consignes: str = Field(default="", max_length=4000)
    lignesLogs: int = Field(default=40, ge=10, le=200)
    memoireMaxMi: int = Field(default=1024, ge=64, le=4096)
    replicasMax: int = Field(default=5, ge=1, le=20)
    namespacesAutorises: list[str] = []


def _lire_configuration() -> dict | None:
    try:
        return _crd().get_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", "agent")
    except kubernetes.client.ApiException as e:
        if e.status == 404:
            return None
        raise


@app.get("/api/configuration")
def lire_configuration() -> dict:
    cr = _lire_configuration()
    spec = cr["spec"] if cr else {}
    statut = (cr or {}).get("status", {})
    agent_ok, etat = _get(f"{AGENT_URL}/api/etat")
    return {
        "spec": spec,
        "operateur": statut,
        "en_vigueur": etat.get("reglages") if agent_ok else None,
        "prompt_base": agent_llm.SYSTEME,
    }


@app.put("/api/configuration")
def enregistrer_configuration(c: Configuration) -> dict:
    corps = {"apiVersion": f"{GROUPE}/{VERSION}", "kind": "ConfigurationAgent",
             "metadata": {"name": "agent", "namespace": NAMESPACE}, "spec": c.model_dump()}
    api = _crd()
    if _lire_configuration() is None:
        api.create_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", corps)
    else:
        api.patch_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", "agent",
                                           {"spec": c.model_dump()})
    return {"enregistre": True}


class Essai(BaseModel):
    scenario: str = "oom"
    faits: dict | None = None
    modele: str
    temperature: float = Field(ge=0, le=1)
    consignes: str = ""


@app.get("/api/scenarios")
def scenarios() -> dict:
    return {k: {"titre": v["titre"], "alerte": v["alerte"], "faits": v["faits"]} for k, v in SCENARIOS.items()}


@app.post("/api/bac-a-sable")
def bac_a_sable(e: Essai) -> dict:
    """Lance un diagnostic avec un prompt NON enregistré, sur des faits figés. Ne touche pas au cluster."""
    sc = SCENARIOS.get(e.scenario)
    if not sc and not e.faits:
        raise HTTPException(422, "scénario inconnu")
    faits = e.faits or sc["faits"]
    alerte = sc["alerte"] if sc else {"nom": "EssaiLibre"}
    debut = time.time()
    try:
        d = agent_llm.diagnostiquer(alerte, faits, {"modele": e.modele, "temperature": e.temperature,
                                                    "consignes": e.consignes})
    except Exception as err:
        return {"ok": False, "erreur": str(err), "duree_s": round(time.time() - debut, 1)}
    try:
        params = agent_k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, faits)
        verdict = {"accepte": True, "parametres": params}
    except agent_k8s.ActionRefusee as err:
        verdict = {"accepte": False, "raison": str(err)}
    except Exception as err:  # p. ex. retour arrière : demande l'historique réel du Deployment
        verdict = {"accepte": None, "raison": f"non vérifiable hors incident réel ({type(err).__name__})"}
    return {"ok": True, "diagnostic": d, "garde_fous": verdict, "duree_s": round(time.time() - debut, 1),
            "prompt": agent_llm.prompt_systeme(e.consignes)}
