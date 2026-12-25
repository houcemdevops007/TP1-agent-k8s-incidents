"""Pratiques 2 et 10 — « simple » ou « fort » ? Le code regarde les faits, sans appeler de modèle.

L'agent choisit un NOM (« agent-simple », « agent-fort »). Quel modèle se cache derrière, et qui prend le relais en cas de panne,
c'est l'affaire de la passerelle : on change de fournisseur sans toucher à l'agent."""
import os

from . import actif, contexte


def modele(par_defaut: str) -> str:
    if not actif("routage"):
        return par_defaut
    return os.environ.get("MODELE_FORT" if contexte()["niveau"] == "fort" else "MODELE_SIMPLE", "") or par_defaut


def niveau(objet: str, faits: dict) -> tuple[str, str]:
    """(niveau, raison). Simple = une seule cause possible, déjà écrite dans l'état du pod."""
    raisons = set()
    for c in faits.get("conteneurs") or []:
        raisons |= {(c.get("en_attente") or {}).get("raison"), (c.get("dernier_arret") or {}).get("raison")} - {None}
    if faits.get("erreur"):
        return "fort", "faits incomplets"
    if len(faits.get("conteneurs") or []) > 1:
        return "fort", "plusieurs conteneurs"
    if raisons & {"ImagePullBackOff", "ErrImagePull"} and len(faits.get("revisions") or []) > 1:
        return "simple", "image introuvable, version précédente connue"
    if "OOMKilled" in raisons:
        return "simple", "arrêt OOMKilled"
    return "fort", f"cause à chercher ({', '.join(sorted(raisons)) or objet})"


def a_escalader(d: dict, refus: str) -> str:
    """Le petit modèle a répondu : sa réponse suffit-elle ? Renvoie la raison de passer au modèle fort, ou une chaîne vide.
    On se fie au contrôle du code, pas à la « confiance » que le modèle s'attribue : un petit modèle est souvent sûr de lui à tort."""
    if refus:
        return f"action refusée par les garde-fous : {refus}"
    if d.get("action") == "aucune":
        return "aucune action trouvée pour une panne simple"
    return ""
