"""Pratique 11 — la réponse du diagnostic, décrite par un schéma. Le moteur ne peut plus écrire une action inventée ni oublier un champ.

Le schéma respecte le mode strict d'OpenAI : objets fermés, tous les champs obligatoires, null pour « sans objet ». Ollama accepte le même.
Il garantit la FORME. La valeur peut rester fausse : les garde-fous gardent leur travail.
"""
from ..k8s import ACTIONS

_T, _N = {"type": "string"}, {"type": ["string", "null"]}


def _ferme(**champs) -> dict:
    return {"type": "object", "properties": champs, "required": list(champs), "additionalProperties": False}


# « images » et « selecteur » sont des dictionnaires à clés libres, interdits en mode strict : on demande une liste de paires
SCHEMA = _ferme(cause=_T, explication=_T, action={"type": "string", "enum": list(ACTIONS)},
                parametres=_ferme(images={"type": ["array", "null"], "items": _ferme(conteneur=_T, image=_T)},
                                  selecteur={"type": ["array", "null"], "items": _ferme(cle=_T, valeur=_T)},
                                  conteneur=_N, memoire=_N, besoin=_N, calcul=_N, replicas={"type": ["integer", "null"]}),
                commande_manuelle=_T, runbook=_N)

CONSIGNE = """
Format de « parametres » : tous les champs, null pour ceux qui ne servent pas à l'action choisie.
images = [{"conteneur": "nom", "image": "image:version"}] ; selecteur = [{"cle": "app", "valeur": "nom"}]."""


def reconstruire(d: dict) -> dict:
    """Du schéma vers la forme que le reste de l'agent connaît depuis le TP1."""
    p = {k: v for k, v in (d.get("parametres") or {}).items() if v is not None}
    for champ, cle, valeur in (("images", "conteneur", "image"), ("selecteur", "cle", "valeur")):
        if isinstance(p.get(champ), list):
            p[champ] = {x[cle]: x[valeur] for x in p[champ] if isinstance(x, dict) and cle in x and valeur in x}
            if not p[champ]:
                p.pop(champ)
    return {**d, "parametres": p}
