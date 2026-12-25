"""Agent IA d'incidents Kubernetes : webhook Alertmanager → diagnostic → email → validation → résolution."""
import hmac
import contextvars
import html
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from dataclasses import asdict

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import config, enquete, k8s, llm, mail, optim, runbooks, store, suivi
from .optim import base, cache, file, gardes, mesures, page, rag_plus, routage, souvenirs

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")
DEMARRAGE = time.time()


@asynccontextmanager
async def cycle_de_vie(_app):
    k8s.connecter()
    r = config.reglages()
    base.preparer()
    if n := store.migrer():
        log.info("%d incident(s) recopié(s) de SQLite vers PostgreSQL", n)
    if optim.actif("file"):
        file.demarrer(analyser)
    log.info("agent prêt — modèle %s sur %s (API %s) — optimisations : %s", r["modele"], r["llm_url"], r["llm_api"], ", ".join(sorted(optim.actives())) or "aucune")
    yield
    file.arreter()
    suivi.fermer()


app = FastAPI(title="Agent IA incidents Kubernetes", lifespan=cycle_de_vie)


@app.get("/sante")
def sante() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------- étape 4.1 : recevoir les alertes

# Alertes qui ne parlent pas d'un pod : leur règle porte le label « objet », et le nom est dans le label d'à côté.
# Sans ce label, on ne devine pas : kube-state-metrics ajoute partout ses propres labels service, node, job…
OBJETS = {"Service": "service", "Certificat": "service", "Node": "node", "PersistentVolumeClaim": "persistentvolumeclaim",
          "Deployment": "deployment", "Job": "job_name", "CronJob": "cronjob"}


def objet_en_cause(etiquettes: dict) -> tuple[str, str]:
    """(type, nom) de l'objet dont parle l'alerte."""
    objet = etiquettes.get("objet", "")
    return (objet, etiquettes.get(OBJETS[objet], "")) if objet in OBJETS else ("Pod", etiquettes.get("pod", ""))


@app.post("/alertmanager")
def recevoir(paquet: dict, taches: BackgroundTasks) -> dict:
    """Alertmanager envoie un paquet d'alertes (status firing ou resolved)."""
    for alerte in paquet.get("alerts", []):
        etiquettes = alerte.get("labels", {})
        empreinte = alerte.get("fingerprint") or str(hash(frozenset(etiquettes.items())))
        if alerte.get("status") == "resolved":
            taches.add_task(resoudre, empreinte)
            continue
        objet, nom = objet_en_cause(etiquettes)
        if not nom or not (etiquettes.get("namespace") or objet == "Node"):
            log.info("alerte %s ignorée : pas de pod, ni d'objet connu", etiquettes.get("alertname"))
            continue
        connu = store.lire(empreinte)
        # une analyse commencée avant le démarrage de ce pod, et sans file, est perdue : on la refait au lieu de l'ignorer pour toujours
        perdue = connu and connu.etat == "en_analyse" and connu.debut < DEMARRAGE and not optim.actif("file")
        if connu and connu.etat != "resolu" and not perdue:
            continue  # déjà en cours : Alertmanager renvoie les alertes actives régulièrement
        inc = store.Incident(empreinte=empreinte, alerte=etiquettes.get("alertname", "?"),
                             namespace="" if objet == "Node" else etiquettes["namespace"], pod=nom, objet=objet)
        inc.noter("alerte_recue", f"{inc.alerte} sur {inc.cible}")
        store.sauver(inc)
        log.info("nouvel incident %s %s", inc.alerte, inc.cible)
        if optim.actif("file"):
            file.ajouter(empreinte, alerte)
        else:
            taches.add_task(analyser, empreinte, alerte)
    return {"recu": len(paquet.get("alerts", []))}


# ---------------------------------------------------------------- étapes 4.2 à 4.4 : analyser et prévenir

LIBELLES_EMAILS = {"incident_ouvert": "[INCIDENT] diagnostic et lien d'approbation", "analyse_impossible": "[INCIDENT] analyse impossible",
                   "action_appliquee": "[ACTION] action appliquée", "incident_resolu": "[RÉSOLU] fin de l'incident"}


def _envoyer(inc: store.Incident, fonction, *args) -> None:
    """Envoie un email et note le résultat dans la chronologie (un SMTP mal réglé ne bloque pas l'agent)."""
    try:
        fonction(inc, *args)
        inc.noter("email_envoye", f"{LIBELLES_EMAILS.get(fonction.__name__, fonction.__name__)} → {config.reglages()['mail_destinataire']}")
    except Exception as e:
        log.error("email non envoyé : %s", e)
        inc.noter("email_echec", f"{fonction.__name__} : {e}")


def _chercher_runbooks(inc: store.Incident, faits: dict) -> list[dict]:
    """TP3 : les extraits de runbooks pour cet incident. Une base en panne ne doit jamais empêcher le diagnostic."""
    r = config.reglages()
    if not r["rag_actif"]:
        return []
    try:
        chercher = rag_plus.chercher if optim.actif("rag") else runbooks.chercher
        extraits, remarque = chercher(runbooks.requete({"nom": inc.alerte}, faits), int(r["rag_nombre"]), r)
    except Exception as e:
        log.warning("runbooks indisponibles : %s", e)
        inc.noter("runbooks_indisponibles", f"diagnostic sans runbook : {type(e).__name__} : {str(e)[:200]}")
        return []
    sources = ", ".join(dict.fromkeys(x["source"] for x in extraits)) or "aucun extrait"
    inc.noter("runbooks_cherches", sources + (f" — {remarque}" if remarque else ""))
    return extraits


def _enqueter(inc: store.Incident, alerte: dict, rappels: list | None = None) -> dict | None:
    """TP2 : le modèle cherche lui-même les faits avec les outils MCP. En cas d'échec, on garde ceux du code (TP1)."""
    r = config.reglages()
    if not r["mcp_actif"]:
        return None

    def suivre(evenements: list[dict]) -> None:
        """À chaque étape : la fiche de la console se met à jour pendant l'enquête."""
        inc.trace["enquete"] = {"evenements": evenements, "debut": evenements[0]["t"]}
        if evenements[-1]["type"] == "resultat":
            appels = [e["outil"] for e in evenements if e["type"] == "appel"]
            if len(appels) == sum(e["type"] == "resultat" for e in evenements):     # le tour est complet
                n = enquete.compter_tours(evenements)
                du_tour = appels[inc.trace.get("appels_vus", 0):]
                inc.trace["appels_vus"] = len(appels)
                inc.noter("enquete_tour", f"tour {n} : {', '.join(du_tour)}")
        _progresser(inc)
    try:
        cible = {"pod": inc.pod} if inc.objet == "Pod" else {"objet": inc.objet, "nom_objet": inc.pod}
        res = enquete.mener({"nom": inc.alerte, "namespace": inc.namespace, **cible, **alerte.get("annotations", {})}, r, suivre, rappels)
    except Exception as e:
        log.warning("enquête MCP impossible : %s", e)
        inc.noter("enquete_impossible", f"{str(e)[:200]} — diagnostic avec les faits collectés par le code")
        inc.trace.setdefault("enquete", {})["erreur"] = str(e)[:300]
        return None
    finally:
        inc.trace.pop("appels_vus", None)
    inc.trace["enquete"].update({k: v for k, v in res.items() if k != "observations"}, fin=time.time())
    inc.noter("enquete_terminee", f"{res['tours']} tour(s), {len(res['observations'])} appel(s) d'outils en {res['duree_s']} s"
              + (f" — {res['erreur']}" if res["erreur"] else ""))
    return res


def _progresser(inc: store.Incident) -> None:
    """Enregistre l'analyse en cours, sauf si l'alerte s'est résolue entre-temps (ne pas rouvrir l'incident)."""
    en_base = store.lire(inc.empreinte)
    if not en_base or en_base.etat != "resolu":
        store.sauver(inc)


def _resolu_entre_temps(inc: store.Incident) -> bool:
    """L'alerte s'est résolue pendant l'analyse : garder le diagnostic pour l'historique, sans proposer d'action."""
    en_base = store.lire(inc.empreinte)
    if not en_base or en_base.etat != "resolu":
        return False
    en_base.diagnostic, en_base.trace = inc.diagnostic, inc.trace
    connues = {(e["t"], e["etape"]) for e in inc.chronologie}
    en_base.chronologie = sorted(inc.chronologie + [e for e in en_base.chronologie if (e["t"], e["etape"]) not in connues],
                                 key=lambda e: e["t"])
    store.sauver(en_base)
    log.info("alerte résolue pendant l'analyse %s", inc.cible)
    return True


def analyser(empreinte: str, alerte: dict) -> None:
    optim.nouveau(empreinte)
    inc = store.lire(empreinte)
    with suivi.incident(inc, config.reglages()["modele"]) as s:      # module Langfuse (TP3) : sans effet s'il est éteint
        _analyser(inc, alerte, s)


def _analyser(inc: store.Incident, alerte: dict, s: suivi.Suivi) -> None:
    try:
        faits = (k8s.faits_du_pod(inc.namespace, inc.pod, int(config.reglages()["lignes_logs"])) if inc.objet == "Pod"
                 else k8s.faits_d_un_objet(inc.objet, inc.namespace, inc.pod))
        inc.noter("faits_collectes", f"{len(faits.get('conteneurs', []))} conteneur(s), "
                                     f"{len(faits.get('evenements', []))} événement(s), {len(faits.get('logs', ''))} caractères de logs")
    except Exception as e:  # pod déjà supprimé, droits manquants…
        log.warning("contexte illisible : %s", e)
        faits = {"namespace": inc.namespace, "pod": inc.pod, "erreur": str(e), "conteneurs": [], "limites": {}}
        inc.noter("faits_incomplets", str(e))
    if faits.get("deployment"):                               # les versions déjà déployées : un fait, pas une décision
        try:
            faits["revisions"] = k8s.revisions(inc.namespace, faits["deployment"])
        except Exception as e:
            log.warning("historique du Deployment illisible : %s", e)
    trace = inc.trace = {"faits": faits, **({"langfuse": s.lien} if s.lien else {})}
    connu = _deja_vu(inc, faits)                              # cache (TP7) : la même panne, déjà diagnostiquée
    try:
        d, vus = (dict(connu["diagnostic"]), connu["vus"]) if connu else _diagnostiquer(inc, alerte, faits, trace, s)
    except Exception as e:
        log.error("diagnostic impossible : %s", e)
        s.etape("diagnostic", "generation", model=trace.get("modele"), input=trace.get("message"), level="ERROR", status_message=str(e)[:300])
        inc.noter("diagnostic_impossible", str(e))
        if _resolu_entre_temps(inc):
            return
        inc.etat = "ouvert"
        _envoyer(inc, mail.analyse_impossible, str(e))
        store.sauver(inc)
        return
    s.etape("diagnostic", "generation", model=trace.get("modele"), output=trace.get("reponses"), metadata={"duree_s": trace.get("duree_s")},
            input=[{"role": "system", "content": trace.get("prompt_systeme")}, {"role": "user", "content": trace.get("message")}])
    calcul = str((d.get("parametres") or {}).get("calcul") or "")[:200]
    if optim.actif("gardes"):
        d = gardes.sortie(d)
        if trace.get("lignes_retirees"):
            inc.noter("injection", f"{trace['lignes_retirees']} ligne(s) retirée(s) des faits : elles donnaient un ordre à l'agent")
    try:  # garde-fous : le code vérifie ce que propose le modèle
        d["parametres"] = k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, faits)
        if d.get("action") == "revenir_version_precedente":
            k8s.verifier_lecture(d["parametres"]["images"], vus)
            inc.noter("garde_fous", f"version choisie par le modèle : {', '.join(d['parametres']['images'].values())} ; "
                                    "le code a vérifié qu'elle a déjà tourné dans ce Deployment")
        elif d.get("action") == "corriger_selecteur":
            k8s.verifier_lecture(d["parametres"]["selecteur"], vus, "valeur")
            inc.noter("garde_fous", f"sélecteur choisi par le modèle : {d['parametres']['selecteur']} ; le code a vérifié que des pods prêts portent ce label")
        else:
            inc.noter("garde_fous", "aucune action à vérifier" if d.get("action") in (None, "aucune")
                      else f"acceptée : {d.get('action')} {d['parametres']}" + (f" ; calcul du modèle : {calcul}" if calcul else ""))
    except (k8s.ActionRefusee, ValueError, TypeError) as e:
        d["refus"] = str(e)
        inc.noter("garde_fous", f"refusée : {e}")
    d["deployment"] = faits.get("nom") if d.get("action") == "corriger_selecteur" else faits.get("deployment")      # la cible de l'action
    inc.diagnostic = d
    s.etape("garde-fous", "guardrail", input={"action": d.get("action"), "parametres": d.get("parametres")}, output=d.get("refus") or "acceptée")
    s.conclure(d)
    trace["consommation"] = mesures.bilan()
    if optim.actif("cache") and not connu:
        _essayer(inc, cache.ranger, inc.alerte, faits, vus, d, config.reglages(), inc.empreinte)
    mesures.ANALYSE.observe(time.time() - inc.debut)
    if _resolu_entre_temps(inc):
        return
    inc.etat = "ouvert"
    _envoyer(inc, mail.incident_ouvert, faits)
    store.sauver(inc)
    log.info("diagnostic envoyé : %s → %s", d.get("cause"), d.get("action"))


def _essayer(inc: store.Incident, fonction, *args):
    """Une optimisation en panne ne doit jamais empêcher un diagnostic : on le note, et l'agent continue sans elle."""
    try:
        return fonction(*args)
    except Exception as e:
        log.warning("%s : %s", fonction.__module__, e)
        inc.noter("optimisation_en_panne", f"{fonction.__module__.split('.')[-1]} : {type(e).__name__} : {str(e)[:150]}")
        return None


def _deja_vu(inc: store.Incident, faits: dict) -> dict | None:
    if not optim.actif("cache"):
        return None
    trouve, remarque = _essayer(inc, cache.chercher, inc.alerte, faits, config.reglages()) or (None, "cache indisponible")
    if not trouve:
        inc.noter("cache", remarque)
        return None
    inc.trace["cache"] = {"origine": trouve["origine"], "score": trouve["score"]}
    inc.noter("cache", f"même panne que l'incident {trouve['origine'][:8]} (ressemblance {trouve['score']:.2f}) : diagnostic réutilisé, aucun appel au modèle")
    return trouve


def _diagnostiquer(inc: store.Incident, alerte: dict, faits: dict, trace: dict, s: suivi.Suivi) -> tuple[dict, dict]:
    """Enquête, runbooks, diagnostic. Retourne le diagnostic et les faits que le modèle a lus."""
    if optim.actif("routage"):
        niveau, raison = routage.niveau(inc.objet, faits)
        optim.situer(niveau=niveau)
        inc.noter("routage", f"modèle « {niveau} » : {raison}")
    rappels = [*s.rappels, mesures.rappel()] if config.reglages()["mcp_actif"] else s.rappels
    if optim.actif("parallele"):
        # les runbooks se cherchent avec les faits du code : inutile d'attendre la fin de l'enquête
        with ThreadPoolExecutor(1) as autre:
            attendus = autre.submit(contextvars.copy_context().run, _chercher_runbooks, inc, faits)
            res = _enqueter(inc, alerte, rappels)
            trace["runbooks"] = attendus.result()
    else:
        res = _enqueter(inc, alerte, rappels)                 # module MCP (TP2) : les faits que le modèle a cherchés
        trace["runbooks"] = _chercher_runbooks(inc, faits)    # module RAG (TP3) : les règles de l'équipe
    vus = enquete.faits_pour_diagnostic(res, faits) if res else faits
    if trace["runbooks"]:
        s.etape("runbooks", "retriever", output=trace["runbooks"])
    passes = (_essayer(inc, souvenirs.chercher, inc, faits.get("deployment")) or []) if optim.actif("memoire") else []
    if passes:
        trace["souvenirs"] = passes
        inc.noter("memoire", f"{len(passes)} incident(s) passé(s) sur la même cible : " + " ; ".join(f"{p['date']} {p['action']}" for p in passes))
    question = {"nom": inc.alerte, **alerte.get("annotations", {})}
    d = llm.diagnostiquer(question, vus, trace=trace, runbooks=trace["runbooks"], souvenirs=passes)
    inc.noter("diagnostic", f"{d.get('cause', '?')} → {d.get('action', '?')} "
                            f"({trace.get('duree_s', '?')} s, {len(trace.get('reponses', []))} appel(s) au modèle)")
    if optim.actif("routage") and niveau == "simple":
        raison = routage.a_escalader(d, _refus(d, faits, vus))
        if raison:                                            # cascade : le petit modèle n'a pas suffi, le modèle fort reprend
            mesures.compter("escalade")
            optim.situer(niveau="fort")
            d = llm.diagnostiquer(question, vus, trace=trace, runbooks=trace["runbooks"], souvenirs=passes, rappel=raison)
            inc.noter("escalade", f"{raison} → le modèle fort répond : {d.get('action', '?')}")
    return d, vus


def _refus(d: dict, faits: dict, vus: dict) -> str:
    """Le même contrôle que les garde-fous, à blanc : sert à décider d'une escalade."""
    try:
        p = k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, faits)
        if d.get("action") == "revenir_version_precedente":
            k8s.verifier_lecture(p["images"], vus)
    except (k8s.ActionRefusee, ValueError, TypeError) as e:
        return str(e)
    return ""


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
    resultat = _executer(inc, par="lien de l'email")
    return f"<h2>Action appliquée</h2><p>{html.escape(resultat)}</p><p>Un email suivra quand l'alerte sera résolue.</p>"


def _executer(inc: store.Incident, par: str) -> str:
    """Applique l'action proposée, après approbation humaine (email ou console)."""
    d = inc.diagnostic
    if d.get("refus") or d.get("action") in (None, "aucune"):
        raise HTTPException(400, "aucune action applicable")
    if optim.actif("gardes") and gardes.trop_d_actions(inc.namespace, d["deployment"], time.time()):
        raise HTTPException(429, f"déjà {gardes.ACTIONS_PAR_HEURE} actions en une heure sur {d['deployment']} : l'agent tourne en rond, un humain doit regarder")
    if optim.actif("revalider") and inc.objet == "Pod":
        change = k8s.change_depuis(inc.namespace, d["deployment"], inc.trace.get("faits", {}))
        if change:
            raise HTTPException(409, f"le Deployment a changé depuis le diagnostic ({change}) : l'action n'est plus sûre, attendez la prochaine analyse")
    inc.decision = {"decision": "approuvee", "par": par, "raison": "", "t": time.time()}
    inc.noter("approuvee", f"par {par}")
    suivi.noter(inc, "approuvee", 1)
    try:
        resultat = k8s.appliquer(d["action"], d["parametres"], inc.namespace, d["deployment"])
    except Exception as e:
        inc.noter("action_echec", str(e))
        store.sauver(inc)
        raise HTTPException(500, f"échec de l'action : {e}")
    inc.etat = "action_appliquee"
    inc.action_appliquee = resultat
    inc.noter("action_appliquee", resultat)
    if optim.actif("cache"):
        for origine in {inc.empreinte, (inc.trace.get("cache") or {}).get("origine", inc.empreinte)}:
            _essayer(inc, cache.appliquer, origine)
    _envoyer(inc, mail.action_appliquee, resultat)
    store.sauver(inc)
    log.info("action appliquée : %s", resultat)
    return resultat


# ---------------------------------------------------------------- partie 9 : décisions et avis depuis la console

def _verifier_jeton(jeton: str | None) -> None:
    """Les appels d'écriture de la console portent un jeton partagé (Secret agent-ia-console-jeton)."""
    if not config.JETON_CONSOLE:
        raise HTTPException(403, "décisions depuis la console désactivées : CONSOLE_JETON absent dans l'agent")
    if not jeton or not hmac.compare_digest(jeton, config.JETON_CONSOLE):
        raise HTTPException(403, "jeton de la console invalide")


def _incident_ou_404(empreinte: str) -> store.Incident:
    inc = store.lire(empreinte)
    if not inc:
        raise HTTPException(404, "incident inconnu")
    return inc


def _oublier(inc: store.Incident) -> None:
    """Un humain dit que c'est faux : ce diagnostic ne doit plus jamais sortir du cache."""
    if optim.actif("cache"):
        for origine in {inc.empreinte, (inc.trace.get("cache") or {}).get("origine", inc.empreinte)}:
            _essayer(inc, cache.oublier, origine)


class Decision(BaseModel):
    decision: str = Field(pattern="^(approuver|refuser)$")
    raison: str = Field(default="", max_length=1000)
    par: str = Field(default="console", max_length=80)


@app.post("/api/incidents/{empreinte}/decision")
def decider(empreinte: str, d: Decision, x_jeton_console: str | None = Header(default=None)) -> dict:
    _verifier_jeton(x_jeton_console)
    inc = _incident_ou_404(empreinte)
    if inc.etat != "ouvert":
        raise HTTPException(409, f"incident dans l'état « {inc.etat} » : plus de décision possible")
    if d.decision == "approuver":
        return {"etat": "action_appliquee", "resultat": _executer(inc, par=d.par)}
    if not d.raison.strip():
        raise HTTPException(422, "indiquez pourquoi vous refusez l'action")
    inc.etat = "refuse"
    inc.decision = {"decision": "refusee", "par": d.par, "raison": d.raison.strip(), "t": time.time()}
    inc.noter("refusee", f"par {d.par} : {d.raison.strip()}")
    suivi.noter(inc, "approuvee", 0, d.raison.strip())
    _oublier(inc)
    store.sauver(inc)
    return {"etat": "refuse"}


class Avis(BaseModel):
    note: int = Field(ge=-1, le=1)
    vraie_cause: str = Field(default="", max_length=1000)
    action_attendue: str = Field(default="", max_length=60)
    par: str = Field(default="console", max_length=80)


@app.post("/api/incidents/{empreinte}/avis")
def noter_diagnostic(empreinte: str, a: Avis, x_jeton_console: str | None = Header(default=None)) -> dict:
    _verifier_jeton(x_jeton_console)
    inc = _incident_ou_404(empreinte)
    inc.avis = {**a.model_dump(), "t": time.time()}
    suivi.noter(inc, "diagnostic_juste", (a.note + 1) / 2, a.vraie_cause)
    if a.note < 0:
        _oublier(inc)
    inc.noter("avis", ("👍" if a.note > 0 else "👎" if a.note < 0 else "neutre") + (f" — vraie cause : {a.vraie_cause}" if a.vraie_cause else ""))
    store.sauver(inc)
    return {"enregistre": True}


@app.get("/api/evaluation")
def evaluation() -> list[dict]:
    """Jeu d'évaluation : les incidents notés, avec les faits envoyés et la réponse attendue (TP3, Langfuse)."""
    sortie = []
    for i in store.tous():
        if not i.avis:
            continue
        d = i.diagnostic
        bon = i.avis["note"] > 0
        sortie.append({
            "empreinte": i.empreinte, "alerte": i.alerte, "faits": i.trace.get("faits", {}),
            "diagnostic": {k: d.get(k) for k in ("cause", "action", "parametres")},
            "attendu": {"cause": d.get("cause") if bon else i.avis.get("vraie_cause", ""),
                        "action": d.get("action") if bon else (i.avis.get("action_attendue") or None)},
            "note": i.avis["note"], "modele": i.trace.get("modele"), "temperature": i.trace.get("temperature"),
            "date": i.debut,
        })
    return sortie


@app.post("/api/email-test")
def email_test(x_jeton_console: str | None = Header(default=None)) -> dict:
    """Page Paramètres de la console : vérifier les réglages SMTP en vigueur."""
    _verifier_jeton(x_jeton_console)
    r = config.reglages()
    try:
        mail._envoyer("[TEST] Agent IA — réglages SMTP",
                      f"<p>Email de test envoyé par l'agent via {html.escape(r['smtp_hote'])}:{r['smtp_port']}.</p>")
    except Exception as e:
        raise HTTPException(502, f"échec de l'envoi : {e}")
    return {"envoye": True, "destinataire": r["mail_destinataire"]}


# ---------------------------------------------------------------- étape 4.6 : résolution

def resoudre(empreinte: str) -> None:
    inc = store.lire(empreinte)
    if not inc or inc.etat == "resolu":
        return
    inc.etat = "resolu"
    inc.fin = time.time()
    inc.noter("resolue", "alerte résolue dans Prometheus")
    _envoyer(inc, mail.incident_resolu)
    store.sauver(inc)
    log.info("incident résolu %s", inc.cible)


# ---------------------------------------------------------------- partie 9 : API lue par la console

@app.get("/api/incidents")
def api_incidents() -> list[dict]:
    """Tous les incidents, sans le jeton d'approbation (secret) ni la trace (volumineuse : voir la fiche)."""
    return [{k: v for k, v in asdict(i).items() if k not in ("jeton", "trace")} for i in store.tous()]


@app.get("/api/incidents/{empreinte}")
def api_incident(empreinte: str) -> dict:
    """Fiche complète : chronologie, faits, prompt, réponses brutes du modèle."""
    return {k: v for k, v in asdict(_incident_ou_404(empreinte)).items() if k != "jeton"}


@app.get("/api/etat")
def api_etat() -> dict:
    """Réglages en vigueur, tels que l'agent les lit en ce moment."""
    r = config.reglages()
    return {"reglages": r, "ollama": r["llm_url"], "fichier_reglages": config.FICHIER_REGLAGES,
            "secrets": {nom: bool(config.secret(nom)) for nom in config.SECRETS},   # présents ou non, jamais leur valeur
            "decisions_console": bool(config.JETON_CONSOLE)}


@app.get("/metrics")
def metriques() -> Response:
    """Pour Prometheus (TP7)."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/optimisations")
def api_optimisations() -> dict:
    return page.etat()


@app.get("/optimisations", response_class=HTMLResponse)
def optimisations() -> str:
    return page.html_page()


@app.get("/", response_class=HTMLResponse)
def tableau() -> str:
    lignes = "".join(
        f"<tr><td>{time.strftime('%d/%m %H:%M', time.localtime(i.debut))}</td><td>{html.escape(i.alerte)}</td>"
        f"<td>{html.escape(i.cible)}</td><td>{html.escape(i.etat)}</td>"
        f"<td>{html.escape(str(i.diagnostic.get('cause', '')))}</td><td>{html.escape(i.action_appliquee)}</td></tr>"
        for i in store.tous()
    )
    return ("<html><head><meta charset='utf-8'><title>Agent IA</title><style>body{font-family:Arial;margin:24px}"
            "td,th{border-bottom:1px solid #ddd;padding:6px;text-align:left}</style></head><body>"
            "<h1>Incidents vus par l'agent</h1><table><tr><th>Début</th><th>Alerte</th><th>Pod</th><th>État</th>"
            f"<th>Cause</th><th>Action</th></tr>{lignes}</table></body></html>")
