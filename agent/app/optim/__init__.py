"""TP7 dans l'agent — les optimisations. Toutes éteintes par défaut : sans OPTIMISATIONS, l'agent travaille comme aux TP1 à 6.

    OPTIMISATIONS=cache,routage,compression      seulement celles-là
    OPTIMISATIONS=toutes                         toutes

Une option = une pratique, dans un fichier : on peut mesurer ce que chacune apporte, et la retirer si elle n'apporte rien.
"""
import contextvars
import os

OPTIONS = {
    "cache": "réutiliser un diagnostic déjà fait pour la même panne (PostgreSQL)",
    "routage": "petit modèle pour les pannes évidentes, modèle fort pour les autres ou si le petit échoue",
    "compression": "logs regroupés, champs vides retirés, contexte plafonné",
    "memoire": "rappeler les incidents déjà résolus sur la même cible",
    "rag": "requête nettoyée et traduite, reclassement en cas de doute",
    "outils": "ne présenter au modèle que les outils MCP utiles à cette alerte",
    "parallele": "chercher les runbooks pendant l'enquête",
    "sortie": "réponse imposée par un schéma JSON",
    "boucle": "budget de tokens et appels répétés refusés pendant l'enquête",
    "file": "file d'attente : priorité, une analyse à la fois, reprise après un redémarrage (PostgreSQL)",
    "gardes": "secrets masqués, ordres cachés dans les logs retirés, actions limitées par heure",
    "revalider": "revérifier le Deployment entre le diagnostic et le clic",
}
# Nouvel essai, disjoncteur, modèle de secours et budget ne sont pas ici : la passerelle LiteLLM s'en charge, pour l'agent ET pour n8n.
BESOIN_POSTGRES = {"cache", "file"}


def actives() -> set[str]:
    voulues = {x.strip().lower() for x in os.environ.get("OPTIMISATIONS", "").split(",") if x.strip()}
    voulues = set(OPTIONS) if "toutes" in voulues else voulues & set(OPTIONS)
    return voulues if os.environ.get("BASE_URL") else voulues - BESOIN_POSTGRES


def actif(nom: str) -> bool:
    return nom in actives()


# L'incident en cours : on s'en sert pour compter les tokens par incident et choisir le modèle.
_VIDE = {"empreinte": "", "etape": "autre", "niveau": "", "appels": None}
_contexte: contextvars.ContextVar[dict] = contextvars.ContextVar("incident", default=_VIDE)


def contexte() -> dict:
    return _contexte.get()


def situer(**valeurs) -> None:
    """situer(empreinte=…, etape=…, niveau=…) : complète le contexte de l'analyse en cours."""
    _contexte.set({**_contexte.get(), **valeurs})


def nouveau(empreinte: str) -> None:
    _contexte.set({**_VIDE, "empreinte": empreinte, "appels": []})
