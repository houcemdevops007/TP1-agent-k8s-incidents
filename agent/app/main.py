"""Agent IA d'incidents Kubernetes : webhook Alertmanager → diagnostic → email → validation → résolution."""
import html
import logging
import time
from contextlib import asynccontextmanager

from dataclasses import asdict

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from . import config, k8s, llm, mail, store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")


@asynccontextmanager
async def cycle_de_vie(_app):
    k8s.connecter()
    log.info("agent prêt — modèle %s sur %s", config.reglages()["modele"], config.OLLAMA_URL)
    yield


app = FastAPI(title="Agent IA incidents Kubernetes", lifespan=cycle_de_vie)


@app.get("/sante")
def sante() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------- étape 4.1 : recevoir les alertes

@app.post("/alertmanager")
def recevoir(paquet: dict, taches: BackgroundTasks) -> dict:
    """Alertmanager envoie un paquet d'alertes (status firing ou resolved)."""
    for alerte in paquet.get("alerts", []):
        etiquettes = alerte.get("labels", {})
        empreinte = alerte.get("fingerprint") or str(hash(frozenset(etiquettes.items())))
        if alerte.get("status") == "resolved":
            taches.add_task(resoudre, empreinte)
            continue
        if not etiquettes.get("pod") or not etiquettes.get("namespace"):
            log.info("alerte %s ignorée : pas de pod", etiquettes.get("alertname"))
            continue
        connu = store.lire(empreinte)
        if connu and connu.etat != "resolu":
            continue  # déjà en cours : Alertmanager renvoie les alertes actives régulièrement
        inc = store.Incident(empreinte=empreinte, alerte=etiquettes.get("alertname", "?"),
                             namespace=etiquettes["namespace"], pod=etiquettes["pod"])
        store.sauver(inc)
        log.info("nouvel incident %s %s/%s", inc.alerte, inc.namespace, inc.pod)
        taches.add_task(analyser, empreinte, alerte)
    return {"recu": len(paquet.get("alerts", []))}


# ---------------------------------------------------------------- étapes 4.2 à 4.4 : analyser et prévenir

def analyser(empreinte: str, alerte: dict) -> None:
    inc = store.lire(empreinte)
    try:
        faits = k8s.faits_du_pod(inc.namespace, inc.pod, int(config.reglages()["lignes_logs"]))
    except Exception as e:  # pod déjà supprimé, droits manquants…
        log.warning("contexte illisible : %s", e)
        faits = {"namespace": inc.namespace, "pod": inc.pod, "erreur": str(e), "conteneurs": [], "limites": {}}
    try:
        d = llm.diagnostiquer({"nom": inc.alerte, **alerte.get("annotations", {})}, faits)
    except Exception as e:
        log.error("diagnostic impossible : %s", e)
        inc.etat = "ouvert"
        store.sauver(inc)
        mail.analyse_impossible(inc, str(e))
        return
    try:  # garde-fous : le code vérifie ce que propose le modèle
        d["parametres"] = k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, faits)
    except (k8s.ActionRefusee, ValueError, TypeError) as e:
        d["refus"] = str(e)
    d["deployment"] = faits.get("deployment")
    inc.diagnostic = d
    inc.etat = "ouvert"
    store.sauver(inc)
    mail.incident_ouvert(inc, faits)
    log.info("diagnostic envoyé : %s → %s", d.get("cause"), d.get("action"))


# ---------------------------------------------------------------- étape 4.5 : validation humaine

@app.get("/approuver/{empreinte}", response_class=HTMLResponse)
def approuver(empreinte: str, jeton: str) -> str:
    inc = store.lire(empreinte)
    if not inc or jeton != inc.jeton:
        raise HTTPException(403, "lien invalide")
    if inc.etat != "ouvert":
        return f"<p>Rien à faire : incident dans l'état « {inc.etat} ».</p>"
    if time.time() - inc.debut > config.VALIDITE_APPROBATION_S:
        raise HTTPException(410, "lien expiré")
    d = inc.diagnostic
    if d.get("refus") or d.get("action") in (None, "aucune"):
        raise HTTPException(400, "aucune action applicable")
    try:
        resultat = k8s.appliquer(d["action"], d["parametres"], inc.namespace, d["deployment"])
    except Exception as e:
        raise HTTPException(500, f"échec de l'action : {e}")
    inc.etat = "action_appliquee"
    inc.action_appliquee = resultat
    store.sauver(inc)
    mail.action_appliquee(inc, resultat)
    log.info("action appliquée : %s", resultat)
    return f"<h2>Action appliquée</h2><p>{html.escape(resultat)}</p><p>Un email suivra quand l'alerte sera résolue.</p>"


# ---------------------------------------------------------------- étape 4.6 : résolution

def resoudre(empreinte: str) -> None:
    inc = store.lire(empreinte)
    if not inc or inc.etat == "resolu":
        return
    inc.etat = "resolu"
    inc.fin = time.time()
    store.sauver(inc)
    mail.incident_resolu(inc)
    log.info("incident résolu %s/%s", inc.namespace, inc.pod)


# ---------------------------------------------------------------- partie 9 : API lue par la console

@app.get("/api/incidents")
def api_incidents() -> list[dict]:
    """Tous les incidents, sans le jeton d'approbation (secret)."""
    return [{k: v for k, v in asdict(i).items() if k != "jeton"} for i in store.tous()]


@app.get("/api/etat")
def api_etat() -> dict:
    """Réglages en vigueur, tels que l'agent les lit en ce moment."""
    return {"reglages": config.reglages(), "ollama": config.OLLAMA_URL, "fichier_reglages": config.FICHIER_REGLAGES}


@app.get("/", response_class=HTMLResponse)
def tableau() -> str:
    lignes = "".join(
        f"<tr><td>{time.strftime('%d/%m %H:%M', time.localtime(i.debut))}</td><td>{html.escape(i.alerte)}</td>"
        f"<td>{html.escape(i.namespace)}/{html.escape(i.pod)}</td><td>{html.escape(i.etat)}</td>"
        f"<td>{html.escape(str(i.diagnostic.get('cause', '')))}</td><td>{html.escape(i.action_appliquee)}</td></tr>"
        for i in store.tous()
    )
    return ("<html><head><meta charset='utf-8'><title>Agent IA</title><style>body{font-family:Arial;margin:24px}"
            "td,th{border-bottom:1px solid #ddd;padding:6px;text-align:left}</style></head><body>"
            "<h1>Incidents vus par l'agent</h1><table><tr><th>Début</th><th>Alerte</th><th>Pod</th><th>État</th>"
            f"<th>Cause</th><th>Action</th></tr>{lignes}</table></body></html>")
