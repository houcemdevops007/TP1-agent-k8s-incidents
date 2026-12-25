"""Console de l'agent IA : API JSON + page web. Lit l'agent, Prometheus, Alertmanager et nos ressources personnalisées."""
import asyncio
import base64
import difflib
import json
import os
import re
import socket
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
import kubernetes
from fastapi import Depends, FastAPI, HTTPException, Request, Path
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app import config as agent_config, k8s as agent_k8s, llm as agent_llm, runbooks as agent_runbooks
from console import agents, banc, integrations, mlops, pannes, regles, securite
from console.scenarios import SCENARIOS
from console.securite import exiger_formateur

AGENT_URL = os.environ.get("AGENT_URL", "http://agent-ia.agent-ia.svc:8080")
ALERTMANAGER_URL = os.environ.get("ALERTMANAGER_URL", "http://monitoring-kube-prometheus-alertmanager.monitoring.svc:9093")
MAILPIT_URL = os.environ.get("MAILPIT_URL", "http://mailpit.mailpit.svc:8025")
NAMESPACE = os.environ.get("NAMESPACE", "agent-ia")
JETON_CONSOLE = os.environ.get("CONSOLE_JETON", "")          # partagé avec l'agent (Secret agent-ia-console)
SECRET_AGENT = "agent-ia-secrets"                             # clé d'API du LLM, mot de passe SMTP (lus par l'agent)
INTEGRATIONS = "agent-ia-integrations"                        # ConfigMap (adresses) + Secret (clés) des outils des TP 2 à 5
GROUPE, VERSION = regles.GROUPE, "v1"
STATIQUE = os.path.join(os.path.dirname(__file__), "static")
NOM_VALIDE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,40}[a-z0-9])?$")

app = FastAPI(title="Console de l'agent IA")
_connecte = False


def _charger_k8s() -> None:
    global _connecte
    if not _connecte:
        try:
            kubernetes.config.load_incluster_config()
        except kubernetes.config.ConfigException:
            kubernetes.config.load_kube_config()
        _connecte = True


def _crd() -> kubernetes.client.CustomObjectsApi:
    _charger_k8s()
    return kubernetes.client.CustomObjectsApi()


def _core() -> kubernetes.client.CoreV1Api:
    _charger_k8s()
    return kubernetes.client.CoreV1Api()


def _get(url: str, timeout: float = 5) -> tuple[bool, object]:
    try:
        r = httpx.get(url, timeout=timeout)
        r.raise_for_status()
        return True, r.json()
    except (httpx.HTTPError, ValueError) as e:
        return False, str(e)


def _agent_ecrire(chemin: str, corps: dict | None = None) -> dict:
    """Appel d'écriture vers l'agent, avec le jeton partagé. Relaye l'erreur de l'agent telle quelle."""
    if not JETON_CONSOLE:
        raise HTTPException(503, "CONSOLE_JETON absent : créez le Secret agent-ia-console (partie 9 du TP)")
    try:
        r = httpx.post(f"{AGENT_URL}{chemin}", json=corps or {}, timeout=60,
                       headers={"X-Jeton-Console": JETON_CONSOLE})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"agent injoignable : {e}")
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise HTTPException(r.status_code, detail)
    return r.json()


def _ping(url: str, timeout: float = 3, **kw) -> tuple[bool, str]:
    try:
        r = httpx.get(url, timeout=timeout, **kw)
        return r.status_code < 400, f"HTTP {r.status_code}"
    except httpx.HTTPError as e:
        return False, type(e).__name__


# ---------------------------------------------------------------- Secrets et ConfigMaps gérés par la console

def _lire_secret(nom: str) -> dict:
    try:
        s = _core().read_namespaced_secret(nom, NAMESPACE)
    except kubernetes.client.ApiException as e:
        if e.status in (403, 404):
            return {}
        raise
    return {k: base64.b64decode(v).decode() for k, v in (s.data or {}).items()}


def _ecrire_secret(nom: str, maj: dict, effacer: list | None = None) -> None:
    """Fusionne avec le Secret existant : une valeur vide ne remplace rien ; « effacer » retire une clé."""
    existant = _lire_secret(nom)
    donnees = {**existant, **{k: v for k, v in maj.items() if v}}
    for k in effacer or []:
        donnees.pop(k, None)
    corps = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
             "metadata": {"name": nom, "namespace": NAMESPACE,
                          "labels": {"app.kubernetes.io/managed-by": "console-agent-ia"}},
             "stringData": donnees}
    try:
        _core().replace_namespaced_secret(nom, NAMESPACE, corps)
    except kubernetes.client.ApiException as e:
        if e.status != 404:
            raise
        _core().create_namespaced_secret(NAMESPACE, corps)


def _lire_configmap(nom: str, cle: str) -> dict:
    try:
        cm = _core().read_namespaced_config_map(nom, NAMESPACE)
        return json.loads((cm.data or {}).get(cle, "{}"))
    except (kubernetes.client.ApiException, ValueError):
        return {}


def _ecrire_configmap(nom: str, cle: str, valeur: dict) -> None:
    corps = {"apiVersion": "v1", "kind": "ConfigMap",
             "metadata": {"name": nom, "namespace": NAMESPACE,
                          "labels": {"app.kubernetes.io/managed-by": "console-agent-ia"}},
             "data": {cle: json.dumps(valeur, ensure_ascii=False, indent=2)}}
    try:
        _core().replace_namespaced_config_map(nom, NAMESPACE, corps)
    except kubernetes.client.ApiException as e:
        if e.status != 404:
            raise
        _core().create_namespaced_config_map(NAMESPACE, corps)


# ---------------------------------------------------------------- page, rôles

@app.get("/")
def page() -> FileResponse:
    return FileResponse(os.path.join(STATIQUE, "index.html"))


@app.get("/sante")
def sante() -> dict:
    return {"ok": True}


class Connexion(BaseModel):
    mot_de_passe: str


@app.get("/api/moi")
def moi(request: Request) -> dict:
    return {"role": securite.role(request), "protege": securite.protege()}


@app.post("/api/connexion")
def connexion(c: Connexion) -> JSONResponse:
    if not securite.verifier_mot_de_passe(c.mot_de_passe):
        time.sleep(1)  # ralentit les essais au hasard
        raise HTTPException(401, "mot de passe incorrect")
    r = JSONResponse({"role": "formateur"})
    r.set_cookie(securite.COOKIE, securite.valeur_cookie(), max_age=securite.DUREE_S, httponly=True, samesite="strict")
    return r


@app.post("/api/deconnexion")
def deconnexion() -> JSONResponse:
    r = JSONResponse({"role": "candidat"})
    r.delete_cookie(securite.COOKIE)
    return r


# ---------------------------------------------------------------- barre d'état : santé de chaque composant

def _llm_modeles(api: str, url: str, cle: str = "") -> tuple[bool, list | str]:
    try:
        if api == "openai":
            r = httpx.get(f"{url.rstrip('/')}/v1/models", timeout=8,
                          headers={"Authorization": f"Bearer {cle}"} if cle else {})
            if r.status_code in (404, 405):  # serveur joignable sans liste de modèles (ex. Amazon Bedrock)
                return True, []
            r.raise_for_status()
            return True, sorted(m["id"] for m in r.json().get("data", []))
        r = httpx.get(f"{url.rstrip('/')}/api/tags", timeout=8)
        r.raise_for_status()
        return True, [m["name"] for m in r.json().get("models", [])]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return False, f"{type(e).__name__} : {str(e)[:150]}"


# modèles publiés par les moteurs mais incapables de mener un diagnostic (vecteurs, image, son…)
PAS_DE_DIALOGUE = re.compile(r"embed|whisper|tts|dall-e|image|audio|realtime|transcri|moderation|sora|rerank|bge-|babbage|davinci", re.I)


def _reglages_en_vigueur() -> dict:
    ok, etat = _get(f"{AGENT_URL}/api/etat")
    return etat.get("reglages", {}) if ok else agent_config.reglages()


def _verif_composant(cle: str) -> dict:
    noms = {"agent": "Agent", "llm": "Modèle", "prometheus": "Prometheus", "alertmanager": "Alertmanager",
            "messagerie": "Messagerie", "operateur": "Opérateur", "synchro": "Synchro"}
    base = {"id": cle, "nom": noms[cle]}
    if cle == "agent":
        ok, etat = _get(f"{AGENT_URL}/api/etat")
        return {**base, "ok": ok, "detail": AGENT_URL if ok else f"injoignable ({etat})"}
    if cle == "llm":
        r = _reglages_en_vigueur()
        ok, modeles = _llm_modeles(r.get("llm_api", "ollama"), r.get("llm_url", agent_config.OLLAMA_URL),
                                   agent_config.secret("llm_cle"))
        if not ok:
            return {**base, "ok": False, "detail": f"{r.get('llm_url')} : {modeles}"}
        if not modeles and r.get("llm_api") == "openai":     # Amazon Bedrock : le moteur ne publie pas sa liste
            return {**base, "ok": True, "detail": f"{r.get('modele')} sur {r.get('llm_url')} (liste non publiée)"}
        present = r.get("modele") in modeles
        return {**base, "ok": present, "detail": f"{r.get('modele')} sur {r.get('llm_url')}"
                + ("" if present else " — modèle absent de la liste du moteur")}
    if cle == "prometheus":
        ok, d = _ping(f"{regles.PROMETHEUS_URL}/-/ready")
        return {**base, "ok": ok, "detail": f"{regles.PROMETHEUS_URL} ({d})"}
    if cle == "alertmanager":
        ok, d = _ping(f"{ALERTMANAGER_URL}/-/ready")
        return {**base, "ok": ok, "detail": f"{ALERTMANAGER_URL} ({d})"}
    if cle == "messagerie":
        r = _reglages_en_vigueur()
        hote, port = r.get("smtp_hote", "?"), int(r.get("smtp_port", 25))
        if "mailpit" in hote:
            ok, d = _ping(f"{MAILPIT_URL}/api/v1/info")
            return {**base, "ok": ok, "detail": f"Mailpit {MAILPIT_URL} ({d})"}
        try:
            socket.create_connection((hote, port), timeout=3).close()
            return {**base, "ok": True, "detail": f"SMTP {hote}:{port} joignable"}
        except OSError as e:
            return {**base, "ok": False, "detail": f"SMTP {hote}:{port} : {e}"}
    if cle == "operateur":
        try:
            pods = _core().list_namespaced_pod(NAMESPACE, label_selector="app=agent-ia-console").items
            st = [c for p in pods for c in (p.status.container_statuses or []) if c.name == "operateur"]
            if not st:
                return {**base, "ok": False, "detail": "conteneur operateur introuvable"}
            return {**base, "ok": bool(st[0].ready), "detail": f"prêt, {st[0].restart_count} redémarrage(s)"
                    if st[0].ready else "pas prêt"}
        except Exception as e:
            return {**base, "ok": None, "detail": f"état illisible ({type(e).__name__})"}
    if cle == "synchro":
        cr = _lire_configuration()
        if cr is None:
            return {**base, "ok": None, "detail": "pas de ConfigurationAgent : valeurs par défaut de l'agent"}
        ok, etat = _get(f"{AGENT_URL}/api/etat")
        if not ok:
            return {**base, "ok": False, "detail": "agent injoignable"}
        vigueur, spec = etat["reglages"], cr["spec"]
        ecarts = [k for k, v in (("modele", spec.get("modele")), ("temperature", spec.get("temperature")),
                                 ("consignes", spec.get("consignes", "")),
                                 ("llm_url", (spec.get("llm") or {}).get("url")))
                  if v is not None and str(vigueur.get(k)) != str(v)]
        return {**base, "ok": not ecarts, "detail": "agent à jour" if not ecarts
                else f"en attente (jusqu'à 2 min) : {', '.join(ecarts)}"}
    return {**base, "ok": None, "detail": "?"}


@app.get("/api/sante")
def sante_composants() -> dict:
    cles = ["agent", "llm", "prometheus", "alertmanager", "messagerie", "operateur", "synchro"]
    with ThreadPoolExecutor(max_workers=len(cles)) as ex:
        return {"composants": list(ex.map(_verif_composant, cles)), "t": time.time()}


# ---------------------------------------------------------------- vue d'ensemble, incidents, indicateurs

def _incidents() -> list[dict]:
    ok, donnees = _get(f"{AGENT_URL}/api/incidents")
    return donnees if ok else []


def _t_etape(i: dict, *etapes: str) -> float | None:
    return next((e["t"] for e in i.get("chronologie", []) if e["etape"] in etapes), None)


def indicateurs(incidents: list[dict]) -> dict:
    """Ce que vaut l'agent : rapidité d'analyse, part des propositions approuvées, avis des humains."""
    analyses = [t - i["debut"] for i in incidents
                if (t := _t_etape(i, "diagnostic", "diagnostic_impossible")) is not None]
    proposees = [i for i in incidents if (i.get("diagnostic") or {}).get("action") not in (None, "aucune")
                 and not (i.get("diagnostic") or {}).get("refus")]
    approuvees = [i for i in incidents if (i.get("decision") or {}).get("decision") == "approuvee" or i.get("action_appliquee")]
    refusees = [i for i in incidents if (i.get("decision") or {}).get("decision") == "refusee"]
    notes = [i["avis"]["note"] for i in incidents if i.get("avis")]
    resolus = [i["fin"] - i["debut"] for i in incidents if i["etat"] == "resolu" and i.get("fin")]
    par_alerte = {}
    for i in incidents:
        par_alerte[i["alerte"]] = par_alerte.get(i["alerte"], 0) + 1
    return {
        "analyse_moyenne_s": round(statistics.mean(analyses), 1) if analyses else None,
        "resolution_mediane_s": statistics.median(resolus) if resolus else None,
        "actions_proposees": len(proposees),
        "actions_approuvees": len(approuvees),
        "actions_refusees_humain": len(refusees),
        "part_approuvee": round(100 * len(approuvees) / len(proposees)) if proposees else None,
        "avis_positifs": sum(1 for n in notes if n > 0),
        "avis_negatifs": sum(1 for n in notes if n < 0),
        "part_avis_positifs": round(100 * sum(1 for n in notes if n > 0) / len(notes)) if notes else None,
        "par_alerte": dict(sorted(par_alerte.items(), key=lambda x: -x[1])),
    }


@app.get("/api/resume")
def resume() -> dict:
    agent_ok, etat = _get(f"{AGENT_URL}/api/etat")
    reglages = etat.get("reglages") if agent_ok else agent_config.reglages()
    llm_ok, modeles = _llm_modeles(reglages.get("llm_api", "ollama"), reglages.get("llm_url", agent_config.OLLAMA_URL),
                                   agent_config.secret("llm_cle"))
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
        "agent": {"ok": agent_ok, "reglages": reglages if agent_ok else None,
                  "decisions_console": bool(etat.get("decisions_console")) if agent_ok else False},
        "ollama": {"ok": llm_ok, "url": reglages.get("llm_url"), "api": reglages.get("llm_api"),
                   "modeles": modeles if llm_ok else []},
        "prometheus": {"ok": prom_ok, "url": regles.PROMETHEUS_URL},
        "chiffres": {
            "ouverts": sum(1 for i in incidents if i["etat"] in ("en_analyse", "ouvert", "action_appliquee")),
            "resolus_24h": sum(1 for i in resolus if maintenant - i["fin"] < 86400),
            "mttr_median_s": statistics.median(durees) if durees else None,
            "actions": sum(1 for i in incidents if i.get("action_appliquee")),
            "refus": sum(1 for i in incidents if i.get("diagnostic", {}).get("refus")),
            "total": len(incidents),
        },
        "indicateurs": indicateurs(incidents),
        "activite_24h": par_heure,
        "frise": [{k: i.get(k) for k in ("empreinte", "alerte", "namespace", "pod", "debut", "fin", "etat")}
                  for i in jour],
        "derniers": incidents[:8],
    }


@app.get("/api/incidents")
def incidents() -> list[dict]:
    return _incidents()


@app.get("/api/incidents/{empreinte}")
def incident(empreinte: str) -> dict:
    ok, fiche = _get(f"{AGENT_URL}/api/incidents/{empreinte}")
    if not ok:
        raise HTTPException(404, f"incident introuvable ({fiche})")
    return fiche


class Decision(BaseModel):
    decision: str = Field(pattern="^(approuver|refuser)$")
    raison: str = Field(default="", max_length=1000)


@app.post("/api/incidents/{empreinte}/decision")
def decider(empreinte: str, d: Decision, role: str = Depends(exiger_formateur)) -> dict:
    return _agent_ecrire(f"/api/incidents/{empreinte}/decision", {**d.model_dump(), "par": f"console ({role})"})


class Avis(BaseModel):
    note: int = Field(ge=-1, le=1)
    vraie_cause: str = Field(default="", max_length=1000)
    action_attendue: str = Field(default="", max_length=60)


@app.post("/api/incidents/{empreinte}/avis")
def noter(empreinte: str, a: Avis, role: str = Depends(exiger_formateur)) -> dict:
    return _agent_ecrire(f"/api/incidents/{empreinte}/avis", {**a.model_dump(), "par": f"console ({role})"})


@app.get("/api/evaluation.jsonl")
def jeu_evaluation() -> Response:
    """Diagnostics notés, une ligne JSON par incident : réutilisable tel quel au TP3 (évaluation Langfuse)."""
    ok, jeu = _get(f"{AGENT_URL}/api/evaluation")
    if not ok:
        raise HTTPException(502, f"agent injoignable : {jeu}")
    corps = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in jeu)
    return Response(corps, media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="evaluation-agent-ia.jsonl"'})


# ---------------------------------------------------------------- mise à jour en direct (Server-Sent Events)

async def evenements(intervalle: float = 3, tours: int | None = None, deconnecte=None):
    """Envoie « incidents » à chaque changement (nouvel incident, changement d'état), sinon un ping."""
    precedent, n = None, 0
    while tours is None or n < tours:
        n += 1
        if deconnecte and await deconnecte():
            return
        liste = await asyncio.to_thread(_incidents)
        signature = {i["empreinte"]: i["etat"] for i in liste}
        if signature != precedent:
            nouveaux = [] if precedent is None else [
                {"empreinte": i["empreinte"], "alerte": i["alerte"], "namespace": i["namespace"], "pod": i["pod"]}
                for i in liste if i["empreinte"] not in precedent]
            changes = [] if precedent is None else [e for e, s in signature.items() if e in precedent and precedent[e] != s]
            donnees = {"ouverts": sum(1 for i in liste if i["etat"] in ("en_analyse", "ouvert", "action_appliquee")),
                       "nouveaux": nouveaux, "changes": changes, "initial": precedent is None}
            yield f"event: incidents\ndata: {json.dumps(donnees, ensure_ascii=False)}\n\n"
            precedent = signature
        else:
            yield ": ping\n\n"
        await asyncio.sleep(intervalle)


@app.get("/api/flux")
async def flux(request: Request) -> StreamingResponse:
    return StreamingResponse(evenements(deconnecte=request.is_disconnected), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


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
    duree: str = Field(default="1m", pattern=r"^[0-9]+[smh]$")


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


@app.post("/api/promql/apercu")
def apercu(req: RequetePromQL) -> dict:
    return regles.apercu_promql(req.expression, req.duree)


@app.post("/api/regles", status_code=201)
def creer_regle(r: NouvelleRegle, _role: str = Depends(exiger_formateur)) -> dict:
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
def supprimer_regle(nom: str, _role: str = Depends(exiger_formateur)) -> dict:
    try:
        _crd().delete_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "reglealertes", nom)
    except kubernetes.client.ApiException as e:
        raise HTTPException(e.status, e.reason)
    return {"supprime": nom}


# ---------------------------------------------------------------- silences Alertmanager (maintenance)

class Silence(BaseModel):
    alerte: str = Field(default="", max_length=100)
    namespace: str = Field(default="", max_length=63)
    pod: str = Field(default="", max_length=253)
    duree_min: int = Field(default=60, ge=5, le=7 * 24 * 60)
    commentaire: str = Field(min_length=3, max_length=500)


@app.get("/api/silences")
def silences() -> dict:
    ok, donnees = _get(f"{ALERTMANAGER_URL}/api/v2/silences")
    if not ok:
        return {"ok": False, "erreur": donnees, "silences": []}
    liste = [{"id": s["id"], "etat": s["status"]["state"], "debut": s["startsAt"], "fin": s["endsAt"],
              "par": s.get("createdBy", ""), "commentaire": s.get("comment", ""),
              "conditions": {m["name"]: m["value"] for m in s.get("matchers", [])}}
             for s in donnees if s["status"]["state"] != "expired"]
    return {"ok": True, "silences": sorted(liste, key=lambda s: s["fin"])}


@app.post("/api/silences", status_code=201)
def creer_silence(s: Silence, role: str = Depends(exiger_formateur)) -> dict:
    conditions = {"alertname": s.alerte, "namespace": s.namespace, "pod": s.pod}
    matchers = [{"name": k, "value": v, "isRegex": False, "isEqual": True} for k, v in conditions.items() if v]
    if not matchers:
        raise HTTPException(422, "précisez au moins une alerte, un namespace ou un pod")
    maintenant = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    try:
        r = httpx.post(f"{ALERTMANAGER_URL}/api/v2/silences", timeout=8, json={
            "matchers": matchers, "startsAt": iso(maintenant), "endsAt": iso(maintenant + s.duree_min * 60),
            "createdBy": f"console agent IA ({role})", "comment": s.commentaire})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Alertmanager : {e}")
    return {"id": r.json().get("silenceID")}


@app.delete("/api/silences/{id_}")
def supprimer_silence(id_: str, _role: str = Depends(exiger_formateur)) -> dict:
    try:
        httpx.delete(f"{ALERTMANAGER_URL}/api/v2/silence/{id_}", timeout=8).raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Alertmanager : {e}")
    return {"supprime": id_}


# ---------------------------------------------------------------- configuration de l'agent, prompt, historique

class ParamMCP(BaseModel):
    actif: bool = False
    tours: int = Field(default=5, ge=1, le=10)


class ParamRAG(BaseModel):
    actif: bool = False
    nombre: int = Field(default=3, ge=1, le=6)


class Configuration(BaseModel):
    modele: str
    temperature: float = Field(ge=0, le=1)
    consignes: str = Field(default="", max_length=4000)
    lignesLogs: int = Field(default=40, ge=10, le=200)
    memoireMaxMi: int = Field(default=1024, ge=64, le=4096)
    replicasMax: int = Field(default=5, ge=1, le=20)
    namespacesAutorises: list[str] = []
    mcp: ParamMCP | None = None      # TP2 ; absent = inchangé
    rag: ParamRAG | None = None      # TP3 ; absent = inchangé


def _lire_configuration() -> dict | None:
    try:
        return _crd().get_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", "agent")
    except kubernetes.client.ApiException as e:
        if e.status == 404:
            return None
        raise


def _enregistrer_spec(spec: dict, par: str, remplacer: bool = False) -> None:
    """Crée la ConfigurationAgent, ou modifie sa spec (fusion, ou remplacement complet pour un retour arrière)."""
    api = _crd()
    annotations = {f"{GROUPE}/modifie-par": par}
    existant = _lire_configuration()
    if existant is None:
        corps = {"apiVersion": f"{GROUPE}/{VERSION}", "kind": "ConfigurationAgent",
                 "metadata": {"name": "agent", "namespace": NAMESPACE, "annotations": annotations}, "spec": spec}
        api.create_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", corps)
    elif remplacer:
        existant["spec"] = spec
        existant["metadata"].setdefault("annotations", {}).update(annotations)
        api.replace_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", "agent", existant)
    else:
        api.patch_namespaced_custom_object(GROUPE, VERSION, NAMESPACE, "configurationagents", "agent",
                                           {"metadata": {"annotations": annotations}, "spec": spec})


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
def enregistrer_configuration(c: Configuration, role: str = Depends(exiger_formateur)) -> dict:
    _enregistrer_spec(c.model_dump(exclude_none=True), par=f"console ({role})")
    return {"enregistre": True}


def _texte_version(spec: dict) -> list[str]:
    """Une version, mise en lignes lisibles pour le calcul de l'écart (les consignes sur plusieurs lignes)."""
    lignes = []
    for cle in sorted(spec):
        if cle == "consignes":
            lignes += ["consignes :"] + ["  " + l for l in (spec[cle] or "").splitlines()]
        else:
            lignes.append(f"{cle} : {json.dumps(spec[cle], ensure_ascii=False, sort_keys=True)}")
    return lignes


@app.get("/api/configuration/historique")
def historique() -> dict:
    versions = _lire_configmap("agent-ia-historique", "versions.json") or []
    if isinstance(versions, dict):
        versions = []
    sortie, precedent = [], []
    for v in versions:
        lignes = _texte_version(v["spec"])
        ecart = list(difflib.unified_diff(precedent, lignes, lineterm="", n=1))[2:]
        sortie.append({**v, "ecart": ecart})
        precedent = lignes
    return {"versions": list(reversed(sortie))}


@app.post("/api/configuration/restaurer/{version}")
def restaurer(version: int, role: str = Depends(exiger_formateur)) -> dict:
    versions = _lire_configmap("agent-ia-historique", "versions.json") or []
    v = next((x for x in versions if x["version"] == version), None)
    if v is None:
        raise HTTPException(404, "version inconnue")
    _enregistrer_spec(v["spec"], par=f"console ({role}) : retour à la version {version}", remplacer=True)
    return {"restauree": version}


# ---------------------------------------------------------------- paramètres : moteur LLM et messagerie

class ParamLLM(BaseModel):
    api: str = Field(pattern="^(ollama|openai)$")
    url: str = Field(pattern=r"^https?://", max_length=300)


class ParamSMTP(BaseModel):
    hote: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    tls: bool = False
    utilisateur: str = Field(default="", max_length=200)
    expediteur: str = Field(min_length=3, max_length=200)
    destinataire: str = Field(min_length=3, max_length=500)


class Parametres(BaseModel):
    llm: ParamLLM
    smtp: ParamSMTP
    llm_cle: str = Field(default="", max_length=500)             # vide = inchangée
    smtp_mot_de_passe: str = Field(default="", max_length=500)   # vide = inchangé
    modele: str = Field(default="", max_length=200)              # vide = inchangé
    effacer: list[str] = []                                      # « llm_cle », « smtp_mot_de_passe »


@app.get("/api/parametres")
def lire_parametres() -> dict:
    cr = _lire_configuration()
    spec = (cr or {}).get("spec", {})
    agent_ok, etat = _get(f"{AGENT_URL}/api/etat")
    r = etat.get("reglages", {}) if agent_ok else agent_config.reglages()
    llm = {"api": r.get("llm_api", "ollama"), "url": r.get("llm_url", "")} | (spec.get("llm") or {})
    smtp = {"hote": r.get("smtp_hote"), "port": r.get("smtp_port"), "tls": r.get("smtp_tls", False),
            "utilisateur": r.get("smtp_utilisateur", ""), "expediteur": r.get("mail_expediteur"),
            "destinataire": r.get("mail_destinataire")} | (spec.get("smtp") or {})
    secrets = _lire_secret(SECRET_AGENT)
    return {"llm": llm, "modele": spec.get("modele") or r.get("modele", ""), "smtp": smtp, "agent_ok": agent_ok,
            "secrets": {k: bool(secrets.get(k)) for k in ("llm_cle", "smtp_mot_de_passe")},
            "secrets_vus_par_agent": etat.get("secrets", {}) if agent_ok else {},
            "decisions_console": bool(etat.get("decisions_console")) if agent_ok else False,
            "jeton_console": bool(JETON_CONSOLE)}


@app.put("/api/parametres")
def enregistrer_parametres(p: Parametres, role: str = Depends(exiger_formateur)) -> dict:
    spec = {"llm": p.llm.model_dump(), "smtp": p.smtp.model_dump()}
    if _lire_configuration() is None:   # première fois : partir des réglages en vigueur dans l'agent
        r = _reglages_en_vigueur()
        spec = {"modele": r.get("modele", agent_config.OLLAMA_MODELE), "temperature": r.get("temperature", 0.1), **spec}
    if p.modele.strip():                # le moteur et son modèle partent ensemble : jamais l'un sans l'autre
        spec["modele"] = p.modele.strip()
    _enregistrer_spec(spec, par=f"console ({role}) : paramètres")
    effacer = [k for k in p.effacer if k in ("llm_cle", "smtp_mot_de_passe")]
    if p.llm_cle or p.smtp_mot_de_passe or effacer:
        _ecrire_secret(SECRET_AGENT, {"llm_cle": p.llm_cle, "smtp_mot_de_passe": p.smtp_mot_de_passe}, effacer)
    return {"enregistre": True, "delai": "l'agent relit ses réglages et ses secrets en moins de 2 minutes"}


class TestLLM(BaseModel):
    api: str = Field(pattern="^(ollama|openai)$")
    url: str = Field(pattern=r"^https?://", max_length=300)
    cle: str = Field(default="", max_length=500)


@app.post("/api/parametres/tester-llm")
def tester_llm(t: TestLLM) -> dict:
    cle = t.cle
    if not cle:
        # la clé enregistrée ne part que vers le moteur pour lequel elle a été saisie, jamais vers une autre adresse
        actuel = ((_lire_configuration() or {}).get("spec", {}).get("llm") or {}).get("url") or _reglages_en_vigueur().get("llm_url", "")
        if urlsplit(t.url).netloc == urlsplit(actuel).netloc:
            cle = _lire_secret(SECRET_AGENT).get("llm_cle", "") or agent_config.secret("llm_cle")
    ok, res = _llm_modeles(t.api, t.url, cle)
    if not ok:
        refus = any(c in res for c in ("401", "403"))
        return {"ok": False, "erreur": ("clé d'API absente ou refusée par ce moteur : collez sa clé dans « Clé d'API »" if refus else res),
                "cle_refusee": refus}
    utiles = [m for m in res if not PAS_DE_DIALOGUE.search(m)]
    return {"ok": True, "modeles": utiles[:1000], "total": len(utiles)}


@app.post("/api/parametres/email-test")
def email_test(_role: str = Depends(exiger_formateur)) -> dict:
    return _agent_ecrire("/api/email-test")


@app.get("/api/modeles")
def modeles() -> dict:
    r = _reglages_en_vigueur()
    ok, res = _llm_modeles(r.get("llm_api", "ollama"), r.get("llm_url", ""), agent_config.secret("llm_cle"))
    return {"ok": ok, "modeles": res if ok else [], "erreur": None if ok else res, "api": r.get("llm_api")}


# ---------------------------------------------------------------- bac à sable et banc de test

def _runbooks_pour(alerte: dict, faits: dict, nombre: int | None = None) -> list[dict]:
    """La recherche que ferait l'agent pour ces faits, avec la connexion de la carte RAG."""
    conf, secrets = _integrations()
    r = {**agent_config.reglages(), **_reglages_en_vigueur()}
    extraits, _ = agent_runbooks.chercher(agent_runbooks.requete(alerte, faits), nombre or int(r["rag_nombre"]), r,
                                          conf["rag"], secrets.get("rag", {}).get("mot_de_passe", ""))
    return extraits


class Essai(BaseModel):
    scenario: str = "oom"
    alerte: dict | None = None      # avec faits : rejouer un incident réel au lieu d'un scénario
    faits: dict | None = None
    rag: bool = False
    rag_nombre: int | None = Field(default=None, ge=1, le=6)
    modele: str
    temperature: float = Field(ge=0, le=1)
    consignes: str = ""


@app.get("/api/scenarios")
def scenarios() -> dict:
    return {k: {"titre": v["titre"], "alerte": v["alerte"], "faits": v["faits"], "attendu": v["attendu"]}
            for k, v in SCENARIOS.items()}


@app.post("/api/bac-a-sable")
def bac_a_sable(e: Essai) -> dict:
    """Lance un diagnostic avec un prompt NON enregistré, sur des faits figés. Ne touche pas au cluster."""
    sc = SCENARIOS.get(e.scenario)
    if not sc and not e.faits:
        raise HTTPException(422, "scénario inconnu")
    faits = e.faits or sc["faits"]
    alerte = e.alerte or (sc["alerte"] if sc else {"nom": "EssaiLibre"})
    debut = time.time()
    extraits = []
    if e.rag:
        try:
            extraits = _runbooks_pour(alerte, faits, e.rag_nombre)
        except Exception as err:   # ici on compare : mieux vaut un échec visible qu'un diagnostic « avec runbooks » sans runbook
            return {"ok": False, "erreur": f"base des runbooks : {type(err).__name__} : {str(err)[:300]} (page Intégrations, carte RAG)",
                    "duree_s": round(time.time() - debut, 1)}
    try:
        d = agent_llm.diagnostiquer(alerte, faits, {"modele": e.modele, "temperature": e.temperature,
                                                    "consignes": e.consignes}, runbooks=extraits)
    except Exception as err:
        return {"ok": False, "erreur": str(err), "duree_s": round(time.time() - debut, 1)}
    try:
        params = agent_k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, faits)
        verdict = {"accepte": True, "parametres": params}
    except agent_k8s.ActionRefusee as err:
        verdict = {"accepte": False, "raison": str(err)}
    except Exception as err:  # p. ex. retour arrière : demande l'historique réel du Deployment
        verdict = {"accepte": None, "raison": f"non vérifiable hors incident réel ({type(err).__name__})"}
    return {"ok": True, "diagnostic": d, "garde_fous": verdict, "memoire": banc.controle_memoire(d, faits),
            "runbooks": extraits, "duree_s": round(time.time() - debut, 1),
            "prompt": agent_llm.prompt_systeme(e.consignes)}


@app.post("/api/banc", status_code=202)
def lancer_banc(b: banc.Banc, _role: str = Depends(exiger_formateur)) -> dict:
    try:
        return {"id": banc.lancer(b, chercheur=_runbooks_pour)}
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/banc/{id_}")
def lire_banc(id_: str) -> dict:
    job = banc.lire(id_)
    if job is None:
        raise HTTPException(404, "banc inconnu (la console a peut-être redémarré)")
    return job


# ---------------------------------------------------------------- pannes de démonstration (namespace demo)

def _regles_connues() -> set[str] | None:
    """Les alertes que Prometheus connaît ; None s'il ne répond pas (on n'affirme alors rien)."""
    ok, r = _get(f"{regles.PROMETHEUS_URL}/api/v1/rules?type=alert")
    if not ok or not isinstance(r, dict):
        return None
    return {x.get("name") for g in (r.get("data") or {}).get("groups", []) for x in g.get("rules", [])}


@app.get("/api/pannes")
def lister_pannes() -> dict:
    _charger_k8s()
    sortie, connues = [], _regles_connues()
    for cle, p in pannes.TOUTES.items():
        commun = {"cle": cle, "titre": p["titre"], "alerte": p["alerte"], "explication": p["explication"], "deployment": p["deployment"],
                  "tp": p.get("tp", "TP1"), "manuel": p.get("manuel", ""), "avant": p.get("avant", ""),
                  "regle": None if connues is None else p["alerte"] in connues}
        try:
            sortie.append({**commun, **pannes.etat(cle)})
        except kubernetes.client.ApiException as e:
            droits = "manifests/08-console-pannes.yaml appliqué ?" if commun["tp"] == "TP2" else f"droits sur le namespace {pannes.NAMESPACE} ?"
            sortie.append({**commun, "etat": "inconnu", "detail": f"lecture refusée ({e.status}) : {droits}"})
    return {"namespace": pannes.NAMESPACE, "pannes": sortie}


@app.post("/api/pannes/{cle}/{action}")
def agir_panne(cle: str, action: str, _role: str = Depends(exiger_formateur)) -> dict:
    if cle not in pannes.TOUTES or action not in ("casser", "reparer"):
        raise HTTPException(404, "panne ou action inconnue")
    if pannes.TOUTES[cle].get("manuel"):
        raise HTTPException(409, "cette panne se provoque à la main : la console n'a pas ces droits")
    _charger_k8s()
    try:
        message = (pannes.casser if action == "casser" else pannes.reparer)(cle)
    except kubernetes.client.ApiException as e:
        aide = ("manifests/08-console-pannes.yaml et les objets du TP2 sont-ils appliqués ?" if pannes.TOUTES[cle].get("tp") == "TP2"
                else f"namespace {pannes.NAMESPACE} créé ? droits de la console ?")
        raise HTTPException(e.status if e.status in (403, 404, 409) else 500, f"Kubernetes : {e.reason} ({aide})")
    return {"message": message}


# ---------------------------------------------------------------- intégrations : outils des TP 2 à 5

def _integrations() -> tuple[dict, dict]:
    conf = integrations.fusionner(_lire_configmap(INTEGRATIONS, "integrations.json"))
    brut = _lire_secret(INTEGRATIONS)
    secrets = {}
    for cle, valeur in brut.items():            # « langfuse.cle_secrete » → {"langfuse": {"cle_secrete": …}}
        outil, _, nom = cle.partition(".")
        secrets.setdefault(outil, {})[nom] = valeur
    return conf, secrets


class ConfIntegrations(BaseModel):
    config: dict
    secrets: dict = {}          # {"langfuse": {"cle_secrete": "…"}} ; vide = inchangé
    effacer: list[str] = []     # « langfuse.cle_secrete »


@app.get("/api/integrations")
def lire_integrations() -> dict:
    conf, secrets = _integrations()
    return {"integrations": integrations.etats(conf, secrets)}


@app.put("/api/integrations")
def enregistrer_integrations(c: ConfIntegrations, _role: str = Depends(exiger_formateur)) -> dict:
    conf = integrations.fusionner(c.config)
    _ecrire_configmap(INTEGRATIONS, "integrations.json", conf)
    maj = {f"{outil}.{nom}": str(v) for outil, valeurs in c.secrets.items() if outil in integrations.SECRETS
           for nom, v in (valeurs or {}).items() if nom in integrations.SECRETS[outil] and v}
    effacer = [e for e in c.effacer if e.partition(".")[0] in integrations.SECRETS]
    if maj or effacer:
        _ecrire_secret(INTEGRATIONS, maj, effacer)
    return {"enregistre": True}


class AppelMCP(BaseModel):
    outil: str
    arguments: dict = {}


@app.post("/api/integrations/mcp/appeler")
def appeler_mcp(a: AppelMCP) -> dict:
    conf, _ = _integrations()
    try:
        return integrations.mcp_appeler(conf, a.outil, a.arguments)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except Exception as e:
        raise HTTPException(502, f"serveur MCP : {e}")


# ---------------------------------------------------------------- page Enquête MCP (service enquêteur du TP2, partie 8.5)

class Enquete(BaseModel):
    question: str = Field(min_length=5, max_length=1000)
    mode: str = Field(default="code", pattern="^(react|code|comparer)$")
    modele: str = Field(default="", pattern=r"^[\w./:-]{0,100}$")


def _enqueteur(methode: str, chemin: str, corps: dict | None = None):
    conf, _ = _integrations()
    try:
        return integrations.enqueteur(conf, methode, chemin, corps)
    except ValueError as e:
        if len(e.args) == 2:
            raise HTTPException(e.args[0], e.args[1])
        raise HTTPException(502, "agent enquêteur : réponse illisible")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"agent enquêteur injoignable ({type(e).__name__}) : déployez-le (TP2, partie 8.5) "
                                 "ou corrigez son adresse dans la page Intégrations")


@app.get("/api/enquetes")
def lister_enquetes() -> dict:
    return {"enquetes": _enqueteur("GET", "/api/enquetes"), **_enqueteur("GET", "/api/modeles")}


@app.post("/api/enquetes")
def lancer_enquete(e: Enquete) -> dict:
    return _enqueteur("POST", "/api/enquetes", e.model_dump())


@app.get("/api/enquetes/{id_}")
def lire_enquete(id_: str = Path(pattern="^[0-9a-f]{12}$")) -> dict:
    return _enqueteur("GET", f"/api/enquetes/{id_}")


@app.post("/api/enquetes/{id_}/arreter")
def arreter_enquete(id_: str = Path(pattern="^[0-9a-f]{12}$")) -> dict:
    return _enqueteur("POST", f"/api/enquetes/{id_}/arreter")


# ---------------------------------------------------------------- page MLOps (pipelines du TP4)

def _variantes() -> dict[str, str]:
    """Les consignes à essayer du TP4 : nom → texte (ConfigMap variantes-prompt du namespace mlops). Vide si le TP4 n'est pas installé."""
    try:
        cm = _core().read_namespaced_config_map("variantes-prompt", _integrations()[0]["argo"]["namespace"])
        return {n.removesuffix(".txt"): (t or "").strip() for n, t in sorted((cm.data or {}).items()) if n.endswith(".txt")}
    except kubernetes.client.ApiException:
        return {}


@app.get("/api/mlops")
def lire_mlops() -> dict:
    conf, _ = _integrations()
    textes = _variantes()
    r = {"variantes": list(textes), "consignes": textes, "langfuse": conf["langfuse"]["url"], "erreurs": {}, "examens": [], "workflows": [], "lien": "",
         "en_service": {k: v for k, v in ((_lire_configuration() or {}).get("spec") or {}).items() if k in ("modele", "temperature", "consignes")}}
    try:
        r["workflows"] = mlops.workflows(conf)
    except (httpx.HTTPError, ValueError) as e:
        r["erreurs"]["argo"] = f"Argo Workflows injoignable ({type(e).__name__})"
    try:
        r.update(mlops.examens(conf))
    except ValueError as e:
        r["erreurs"]["mlflow"] = str(e)
    except httpx.HTTPError as e:
        r["erreurs"]["mlflow"] = f"MLflow injoignable ({type(e).__name__})"
    return r


NomModele = Annotated[str, Field(pattern=r"^[\w./:-]{1,100}$")]
NomVariante = Annotated[str, Field(pattern=r"^[a-z0-9-]{1,40}$")]


class Examen(BaseModel):
    modeles: list[NomModele] = Field(default=["agent"], min_length=1, max_length=4)
    variantes: list[NomVariante] = Field(min_length=1, max_length=6)
    pannes: list[Literal[mlops.PANNES]] = Field(default=[], max_length=len(mlops.PANNES))      # vide = les 12
    avec_rag: str = Field(default="agent", pattern="^(agent|oui|non)$")
    fois: int = Field(default=1, ge=1, le=5)
    seuil: int = Field(default=80, ge=0, le=100)
    a_blanc: bool = False


@app.post("/api/mlops/examens")
def lancer_examen(x: Examen, _role: str = Depends(exiger_formateur)) -> dict:
    conf, _ = _integrations()
    try:
        return {"workflow": mlops.lancer(conf, {
            "modeles": json.dumps(x.modeles), "variantes": json.dumps(x.variantes), "avec-rag": x.avec_rag, "fois": x.fois, "seuil": x.seuil,
            "pannes": ",".join(dict.fromkeys(x.pannes)), "a-blanc": "oui" if x.a_blanc else "non"})}
    except ValueError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Argo Workflows : {type(e).__name__}")


class MiseEnService(BaseModel):
    run_id: str = Field(pattern="^[0-9a-f]{32}$")


@app.post("/api/mlops/mettre-en-service")
def mettre_en_service(m: MiseEnService, role: str = Depends(exiger_formateur)) -> dict:
    """L'accord humain du TP4 : la configuration qui a réussi l'examen devient celle de l'agent, par le même chemin que la page Agent."""
    conf, _ = _integrations()
    try:
        run, spec = mlops.configuration_a_appliquer(conf, m.run_id, (_lire_configuration() or {}).get("spec") or {})
        _enregistrer_spec(spec, par=f"console ({role}), examen {run['workflow']}")
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"MLflow : {type(e).__name__}")
    suite = ""
    try:
        mlops.marquer_champion(conf, m.run_id)
    except (httpx.HTTPError, ValueError):                 # l'agent est déjà modifié : le dire, ne pas annoncer un échec
        suite = " (étiquette champion non posée : MLflow injoignable)"
    return {"message": f"{run['modele']} + {run['variante']} : en service au prochain incident{suite}"}


# ---------------------------------------------------------------- projets de synthèse : agents Jenkins et Argo CD

def _agent(f, *args):
    """Appelle agents.py avec les adresses et mots de passe enregistrés ; un refus de l'agent garde son code et sa raison."""
    try:
        return f(*_integrations(), *args)
    except agents.Refus as e:
        raise HTTPException(e.code, e.detail) from e


def _agir(nom: str, id_: str, action: str, corps: dict | None = None) -> dict:
    agents.oublier(nom, id_)
    return _agent(lambda c, s: agents.appeler(c, s, nom, "POST", f"{agents.incident(id_)}/{action}", corps))


@app.get("/api/agents")
def lire_agents() -> dict:
    return {"agents": _agent(agents.resume)}


@app.get("/api/agents/{nom}")
def lire_agent(nom: str) -> dict:
    return _agent(agents.detail, nom)


@app.get("/api/agents/{nom}/incidents/{id_}")
def incident_agent(nom: str, id_: str) -> dict:
    return _agent(agents.lire, nom, id_)


class DecisionAgent(BaseModel):
    approuver: bool
    raison: str = Field(default="", max_length=300)


@app.post("/api/agents/{nom}/incidents/{id_}/decision")
def decision_agent(nom: str, id_: str, d: DecisionAgent, _role: str = Depends(exiger_formateur)) -> dict:
    return _agir(nom, id_, "decision", d.model_dump())


@app.post("/api/agents/{nom}/incidents/{id_}/comparer")
def comparer_agent(nom: str, id_: str, _role: str = Depends(exiger_formateur)) -> dict:
    return _agir(nom, id_, "comparer")


class AvisAgent(BaseModel):
    note: int = Field(ge=-1, le=1)


@app.post("/api/agents/{nom}/incidents/{id_}/avis")
def avis_agent(nom: str, id_: str, a: AvisAgent, _role: str = Depends(exiger_formateur)) -> dict:
    return _agir(nom, id_, "avis", a.model_dump())


class ReglagesAgent(BaseModel):
    """Pas l'adresse du modèle ni sa clé : elles se règlent là où l'agent est déployé."""
    niveau: int | None = Field(default=None, ge=1, le=3)
    modele: str | None = Field(default=None, min_length=1, max_length=120)
    temperature: float | None = Field(default=None, ge=0, le=1)
    consignes: str | None = Field(default=None, max_length=4000)
    tours: int | None = Field(default=None, ge=2, le=15)
    extraits: int | None = Field(default=None, ge=1, le=6)


@app.put("/api/agents/{nom}/reglages")
def regler_agent(nom: str, r: ReglagesAgent, _role: str = Depends(exiger_formateur)) -> dict:
    n = _agent(agents.appeler, nom, "PUT", "/api/reglages", r.model_dump(exclude_none=True))
    return {"niveau": n["niveau"]}


class Recherche(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    mode: str = Field(default="hybride", pattern="^(hybride|mots|vecteur)$")
    nombre: int = Field(default=3, ge=1, le=10)


@app.post("/api/integrations/rag/chercher")
def chercher_rag(q: Recherche) -> dict:
    conf, secrets = _integrations()
    r = _reglages_en_vigueur()
    ollama = r.get("llm_url", "") if r.get("llm_api", "ollama") == "ollama" else agent_config.OLLAMA_URL
    try:
        return {"resultats": integrations.rag_chercher(conf, secrets, q.question, q.mode, q.nombre, ollama)}
    except Exception as e:
        raise HTTPException(502, f"RAG : {type(e).__name__} : {str(e)[:300]}")


@app.post("/api/integrations/langfuse/exporter")
def exporter_langfuse(_role: str = Depends(exiger_formateur)) -> dict:
    conf, secrets = _integrations()
    if not conf["langfuse"]["url"]:
        raise HTTPException(422, "adresse de Langfuse non renseignée")
    ok, jeu = _get(f"{AGENT_URL}/api/evaluation")
    if not ok:
        raise HTTPException(502, f"agent injoignable : {jeu}")
    if not jeu:
        raise HTTPException(422, "aucun diagnostic noté : notez-en dans les fiches d'incident (pouce haut ou bas)")
    try:
        return integrations.langfuse_exporter(conf, secrets, jeu)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Langfuse : {e}")


@app.get("/api/integrations/anomalies")
def score_anomalies(namespace: str) -> dict:
    conf, _ = _integrations()
    try:
        return integrations.anomalies_score(conf, namespace)
    except Exception as e:
        raise HTTPException(502, f"service d'anomalies : {type(e).__name__} : {str(e)[:200]}")


@app.post("/api/integrations/n8n/tester")
def tester_n8n(_role: str = Depends(exiger_formateur)) -> dict:
    conf, _ = _integrations()
    dernier = (_incidents() or [{"alerte": "TestConsole", "namespace": "demo", "pod": "exemple", "etat": "ouvert"}])[0]
    try:
        return integrations.n8n_tester(conf, dernier)
    except (ValueError, httpx.HTTPError) as e:
        raise HTTPException(502, f"n8n : {e}")
