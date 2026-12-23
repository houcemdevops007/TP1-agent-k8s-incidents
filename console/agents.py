"""Pages « Jenkins » et « Argo CD » : les agents des deux projets de synthèse, vus depuis cette console.

Les deux agents ont la même API (/api/etat, /api/incidents…) : un seul relais suffit. La console ne décide rien à leur place :
l'accord est transmis, et chaque agent revérifie ses propres garde-fous avant d'agir.
"""
import re
from concurrent.futures import ThreadPoolExecutor

import httpx

AGENTS = {"jenkins": "Jenkins", "gitops": "Argo CD"}
IDENTIFIANT = re.compile(r"^[0-9a-f]{6,32}$")


class Refus(Exception):
    """L'agent a répondu non : on relaie son code et sa raison."""
    def __init__(self, code: int, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


def appeler(conf: dict, secrets: dict, nom: str, methode: str, chemin: str, corps: dict | None = None):
    if nom not in AGENTS:
        raise Refus(404, f"agent inconnu : {nom}")
    if not conf[nom]["url"]:
        raise Refus(409, f"agent {AGENTS[nom]} non configuré : page Intégrations")
    try:
        r = httpx.request(methode, conf[nom]["url"].rstrip("/") + chemin, json=corps, timeout=20,
                          auth=("equipe", secrets.get(nom, {}).get("mot_de_passe", "")))
        d = r.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise Refus(502, f"agent {AGENTS[nom]} injoignable : {type(e).__name__}") from e
    if r.status_code == 401:            # jamais 401 vers le navigateur : c'est la console qui est mal configurée, pas l'utilisateur
        raise Refus(502, f"l'agent {AGENTS[nom]} refuse le mot de passe enregistré dans la page Intégrations")
    if r.status_code >= 400:
        raise Refus(r.status_code, d.get("detail") if isinstance(d.get("detail"), str) else f"erreur {r.status_code}")
    return d


def incident(id_: str) -> str:
    if not IDENTIFIANT.match(id_):
        raise Refus(404, "incident inconnu")
    return f"/api/incidents/{id_}"


# ---------------------------------------------------------------- traduire un incident au format de la console

ETAPES = {"refusee_par_le_code": "garde_fous", "email": "email_envoye", "echec_action": "action_echec", "resolu": "resolue"}
_resolus: dict[tuple, dict] = {}         # un incident résolu ne change plus : inutile de le relire toutes les cinq secondes


def _enquete(q: dict) -> dict | None:
    """Les étapes de l'enquête, telles que la page « Enquête MCP » sait les dessiner (boucle LangGraph et tours)."""
    if not q.get("evenements"):
        return None
    ev = []
    for e in q["evenements"]:
        if e["type"] == "fin":
            continue
        e = {**e, "agent": "react"}
        if e["type"] == "resultat":
            e["caracteres"] = len(e.get("texte", ""))
        if e["type"] == "limite":
            e["etapes"] = e.get("texte", "")
        ev.append(e)
    return {"evenements": ev, "erreur": q.get("erreur", ""), "resume": q.get("resume", ""), "fin": q["evenements"][-1]["t"] if "duree_s" in q else None}


def _chronologie(i: dict, a: dict, d: dict) -> list[dict]:
    """Les étapes notées par l'agent, complétées par les tours d'enquête. « t » vide : l'agent n'a pas noté l'heure de cette étape."""
    sortie, q = [], a.get("enquete") or {}
    enquete, tour, appels = [], 0, 0
    for e in q.get("evenements") or []:
        if e["type"] == "appel":
            appels += 1
            if enquete and enquete[-1]["_ouvert"]:
                enquete[-1]["detail"] += f", {e['outil']}"
            else:
                tour += 1
                enquete.append({"t": e["t"], "etape": "enquete_tour", "detail": f"tour {tour} : {e['outil']}", "_ouvert": True})
        elif enquete:
            enquete[-1]["_ouvert"] = False
    if "duree_s" in q:
        enquete.append({"t": q["evenements"][-1]["t"], "etape": "enquete_terminee", "detail": f"{tour} tour(s), {appels} appel(s) d'outils en {q['duree_s']} s"})
    milieu = [{k: v for k, v in e.items() if k != "_ouvert"} for e in enquete]
    if a.get("faits"):
        milieu.insert(0, {"t": None, "etape": "faits_collectes", "detail": "lus par le code" + ("" if a.get("niveau") == 1 else ", pour les garde-fous")})
    if a.get("runbooks"):
        milieu.append({"t": None, "etape": "runbooks_cherches", "detail": ", ".join(dict.fromkeys(x["source"] for x in a["runbooks"]))})
    for c in i.get("chronologie") or []:
        c = {**c, "etape": ETAPES.get(c["etape"], c["etape"])}
        if c["etape"] == "email_envoye" and str(c.get("detail", "")).startswith("échec"):
            c["etape"] = "email_echec"
        if c["etape"] == "diagnostic" and d.get("cause"):
            c["detail"] = f"{d['cause']} → {c['detail']}"
        sortie.append(c)
        if c["etape"] == "detecte":
            sortie += milieu
    return sortie


def traduire(i: dict) -> dict:
    a = i.get("analyse") or {}
    d, chrono = dict(a.get("diagnostic") or {}), i.get("chronologie") or []
    if a.get("refus"):
        d["refus"] = a["refus"]
    dernier = lambda etape: next((c for c in reversed(chrono) if c["etape"] == etape), None)
    action, refus = dernier("action_appliquee"), dernier("refusee")
    nom, _, detail = i["titre"].partition(" : ")
    return {
        "empreinte": i["id"], "alerte": nom, "namespace": "", "pod": detail, "debut": i["debut"], "fin": i.get("fin") or None,
        "etat": "refuse" if refus and not action and i["etat"] == "ouvert" else i["etat"], "niveau": a.get("niveau"),
        "diagnostic": d, "action_appliquee": action["detail"] if action else "", "avis": {"note": i.get("avis") or 0},
        "decision": {"decision": "approuvee", "detail": action["detail"]} if action else {"decision": "refusee", "raison": refus["detail"]} if refus else {},
        "chronologie": _chronologie(i, a, d), "remarques": a.get("remarques") or [], "erreur": a.get("erreur", ""),
        "comparaison": i.get("comparaison") or {},
        "trace": {"enquete": _enquete(a.get("enquete") or {}), "runbooks": a.get("runbooks") or [], "question": a.get("question", ""), "faits": a.get("faits"),
                  "message": a.get("message", ""), "prompt_systeme": a.get("systeme", ""), "modele": a.get("modele", ""), "duree_s": a.get("duree_s"), "alerte": i.get("alerte")},
    }


LISTE = ("empreinte", "alerte", "namespace", "pod", "debut", "fin", "etat", "niveau", "diagnostic", "action_appliquee", "avis", "decision")


def lire(conf: dict, secrets: dict, nom: str, id_: str) -> dict:
    return traduire(appeler(conf, secrets, nom, "GET", incident(id_)))


def oublier(nom: str, id_: str) -> None:
    """Après une décision ou un avis : relire l'incident la prochaine fois."""
    for cle in [c for c in _resolus if c[0] == nom and c[2] == id_]:
        _resolus.pop(cle, None)


def detail(conf: dict, secrets: dict, nom: str) -> dict:
    """La page d'un agent : son état, ses réglages, et la liste de ses incidents."""
    base = {"id": nom, "titre": AGENTS.get(nom, nom), "configure": nom in AGENTS and bool(conf[nom]["url"]), "erreur": "", "incidents": []}
    if nom not in AGENTS:
        raise Refus(404, f"agent inconnu : {nom}")
    if not base["configure"]:
        return base
    try:
        etat = appeler(conf, secrets, nom, "GET", "/api/etat")
        r = etat["reglages"]
        base |= {"niveau": r["niveau"], "niveaux": etat["niveaux"], "actions": etat["actions"], "liens": etat["liens"], "veille": etat["veille"],
                 "reglages": {k: r.get(k) for k in ("modele", "temperature", "consignes", "tours", "extraits")}}
        resumes = appeler(conf, secrets, nom, "GET", "/api/incidents")
    except Refus as e:
        return {**base, "erreur": e.detail}
    except (KeyError, TypeError):
        return {**base, "erreur": "cette adresse ne répond pas comme un agent du projet"}

    def un(x: dict) -> dict:
        cle = (nom, conf[nom]["url"], x["id"])
        if cle not in _resolus:
            try:
                complet = lire(conf, secrets, nom, x["id"])
            except Refus:                                        # le résumé suffit pour garder la ligne dans le tableau
                complet = traduire({**x, "analyse": {"niveau": x.get("niveau"), "diagnostic": {"cause": x.get("cause"), "action": x.get("action")}}})
                return {k: complet[k] for k in LISTE}
            leger = {k: complet[k] for k in LISTE}
            if complet["etat"] != "resolu":
                return leger
            _resolus[cle] = leger
        return _resolus[cle]
    with ThreadPoolExecutor(max_workers=8) as ex:
        return {**base, "incidents": list(ex.map(un, resumes))}


def resume(conf: dict, secrets: dict) -> list[dict]:
    """Les deux agents d'un coup, pour les compteurs du menu ; un agent en panne n'empêche pas de voir l'autre."""
    def un(nom: str) -> dict:
        base = {"id": nom, "titre": AGENTS[nom], "configure": bool(conf[nom]["url"]), "erreur": "", "en_cours": 0}
        if not base["configure"]:
            return base
        try:
            return {**base, "en_cours": sum(i["etat"] != "resolu" for i in appeler(conf, secrets, nom, "GET", "/api/incidents"))}
        except Refus as e:
            return {**base, "erreur": e.detail}
        except (KeyError, TypeError):
            return {**base, "erreur": "cette adresse ne répond pas comme un agent du projet"}
    with ThreadPoolExecutor(max_workers=len(AGENTS)) as ex:
        return list(ex.map(un, AGENTS))
