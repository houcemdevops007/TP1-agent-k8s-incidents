"""Deux rôles : formateur (peut tout modifier) et candidat (lecture seule).

Sans mot de passe configuré (CONSOLE_MDP_FORMATEUR vide), tout le monde est formateur : c'est le cas de la
console qu'un candidat déploie pour lui-même. Le formateur qui projette sa console en salle définit un mot de passe.
"""
import hashlib
import hmac
import os

from fastapi import HTTPException, Request

MOT_DE_PASSE = os.environ.get("CONSOLE_MDP_FORMATEUR", "")
COOKIE = "agent_ia_role"
DUREE_S = 12 * 3600


def _signature() -> str:
    """Valeur du cookie : dérivée du mot de passe (changer le mot de passe déconnecte tout le monde)."""
    cle = hashlib.sha256(("agent-ia-console:" + MOT_DE_PASSE).encode()).digest()
    return hmac.new(cle, b"formateur", hashlib.sha256).hexdigest()


def protege() -> bool:
    return bool(MOT_DE_PASSE)


def role(request: Request) -> str:
    if not protege():
        return "formateur"
    cookie = request.cookies.get(COOKIE, "")
    return "formateur" if cookie and hmac.compare_digest(cookie, _signature()) else "candidat"


def verifier_mot_de_passe(saisi: str) -> bool:
    return protege() and hmac.compare_digest(saisi.encode(), MOT_DE_PASSE.encode())


def valeur_cookie() -> str:
    return _signature()


def exiger_formateur(request: Request) -> str:
    """Dépendance FastAPI des routes qui modifient quelque chose."""
    if role(request) != "formateur":
        raise HTTPException(403, "réservé au formateur : connectez-vous (en haut à droite)")
    return "formateur"
