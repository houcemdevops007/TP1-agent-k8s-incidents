"""Page « Jenkins et Argo CD » : les agents des deux projets de synthèse, vus depuis cette console.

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


def resume(conf: dict, secrets: dict) -> list[dict]:
    """Les deux agents d'un coup ; un agent en panne n'empêche pas de voir l'autre."""
    def un(nom: str) -> dict:
        base = {"id": nom, "titre": AGENTS[nom], "configure": bool(conf[nom]["url"]), "erreur": "", "incidents": []}
        if not base["configure"]:
            return base
        try:
            etat = appeler(conf, secrets, nom, "GET", "/api/etat")
            return {**base, "niveau": etat["reglages"]["niveau"], "niveaux": etat["niveaux"], "modele": etat["reglages"]["modele"],
                    "actions": etat["actions"], "liens": etat["liens"], "veille": etat["veille"],
                    "incidents": appeler(conf, secrets, nom, "GET", "/api/incidents")}
        except Refus as e:
            return {**base, "erreur": e.detail}
        except (KeyError, TypeError):
            return {**base, "erreur": "cette adresse ne répond pas comme un agent du projet"}
    with ThreadPoolExecutor(max_workers=len(AGENTS)) as ex:
        return list(ex.map(un, AGENTS))
