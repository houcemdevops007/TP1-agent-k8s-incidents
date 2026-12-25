"""Pratiques 16 et 18 — ce que chaque incident consomme. Toujours actif : il faut des chiffres AVANT d'optimiser.

La passerelle compte les tokens et les dollars par modèle. L'agent ajoute ce qu'elle ne peut pas savoir : quelle étape, quel incident, combien de réponses
servies par le cache. Les deux publient au format Prometheus.
"""
import json
import logging
import time

from prometheus_client import Counter, Histogram

from . import contexte

log = logging.getLogger("agent.llm")
TOKENS = Counter("agent_ia_tokens", "Tokens consommés", ["etape", "modele", "sens"])
COUT = Counter("agent_ia_cout_dollars", "Coût annoncé par la passerelle", ["etape", "modele"])
APPELS = Counter("agent_ia_appels", "Appels au modèle", ["etape", "modele", "resultat"])
DUREE = Histogram("agent_ia_appel_secondes", "Durée d'un appel au modèle", ["etape", "modele"], buckets=(1, 2, 5, 10, 20, 40, 60, 120, 300))
ANALYSE = Histogram("agent_ia_analyse_secondes", "De l'alerte reçue au diagnostic envoyé", buckets=(5, 15, 30, 60, 120, 300, 600, 1200))
EVENEMENTS = Counter("agent_ia_evenements", "Cache, garde-fous, routage, file", ["nom"])


def compter(nom: str) -> None:
    EVENEMENTS.labels(nom).inc()


def appel(modele: str, entree: int = 0, cache: int = 0, sortie: int = 0, duree: float = 0.0, cout: float = 0.0, resultat: str = "ok", etape: str = "") -> None:
    c = contexte()
    etape = etape or c["etape"]
    TOKENS.labels(etape, modele, "entree").inc(entree or 0)
    TOKENS.labels(etape, modele, "cache").inc(cache or 0)
    TOKENS.labels(etape, modele, "sortie").inc(sortie or 0)
    COUT.labels(etape, modele).inc(cout or 0)
    APPELS.labels(etape, modele, resultat).inc()
    DUREE.labels(etape, modele).observe(duree)
    ligne = {"etape": etape, "modele": modele, "entree": entree or 0, "cache": cache or 0, "sortie": sortie or 0,
             "duree_s": round(duree, 1), "cout": round(cout or 0, 6), "resultat": resultat}
    if c["appels"] is not None:
        c["appels"].append(ligne)                  # le détail rejoint la fiche de l'incident
    log.info(json.dumps({"evt": "appel_llm", "incident": c["empreinte"], **ligne}, ensure_ascii=False))      # log structuré : une ligne, un objet JSON


def bilan() -> dict:
    """La consommation de l'incident en cours."""
    lignes = contexte()["appels"] or []
    return {"appels": len(lignes), **{k: round(sum(l[k] for l in lignes), 6) for k in ("entree", "cache", "sortie", "duree_s", "cout")}, "detail": lignes}


def rappel():
    """Pour la boucle LangGraph : le même compte, à chaque réponse du modèle."""
    from langchain_core.callbacks import BaseCallbackHandler

    class Compte(BaseCallbackHandler):
        def __init__(self):
            self.debuts = {}

        def on_chat_model_start(self, serialized, messages, *, run_id, **k):
            self.debuts[run_id] = time.time()

        def on_llm_end(self, reponse, *, run_id, **k):
            m = reponse.generations[0][0].message
            u, infos = getattr(m, "usage_metadata", None) or {}, getattr(m, "response_metadata", None) or {}
            appel((infos.get("headers") or {}).get("x-litellm-model-name") or infos.get("model_name") or infos.get("model") or "?", u.get("input_tokens"), (u.get("input_token_details") or {}).get("cache_read"),
                  u.get("output_tokens"), time.time() - self.debuts.pop(run_id, time.time()),
                  float((infos.get("headers") or {}).get("x-litellm-response-cost") or 0), etape="enquete")

        def on_llm_error(self, erreur, *, run_id, **k):
            appel("?", duree=time.time() - self.debuts.pop(run_id, time.time()), resultat=type(erreur).__name__, etape="enquete")
    return Compte()
