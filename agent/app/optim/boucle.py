"""Pratiques 8 et 12 — les outils présentés au modèle, et les limites de la boucle d'enquête."""
import json
import os

from . import mesures


class BudgetAtteint(Exception):
    pass


# ---------------------------------------------------------------- 8. choisir les outils

POD = {"decrire_pod", "logs_pod", "historique_deployment", "evenements_namespace"}
FAMILLES = {"PodImageIntrouvable": {"decrire_pod", "historique_deployment", "evenements_namespace"},
            "PodOOMKilled": {"decrire_pod", "memoire_pod", "logs_pod", "historique_deployment"},
            "PodCrashLoop": POD | {"memoire_pod"},
            "PodNonPlanifiable": {"decrire_pod", "evenements_namespace", "decrire_objet", "lire_ressource"}}
OBJET = {"decrire_objet", "lire_ressource", "evenements_namespace", "decrire_pod", "logs_pod"}


def choisir_outils(alerte: dict, outils: list) -> list:
    """Choisis UNE fois, avant l'enquête : changer la liste en route effacerait le cache de préfixe, où les outils viennent en premier.
    Alerte inconnue, ou serveur MCP qui nomme ses outils autrement : tous les outils, comme avant."""
    voulus = FAMILLES.get(alerte.get("nom", "")) or (OBJET if alerte.get("objet") else None)
    choisis = [t for t in outils if voulus and t.name in voulus]
    return choisis if len(choisis) >= 2 else outils


# ---------------------------------------------------------------- 12. garder la boucle sous contrôle

class Garde:
    """Compte les tokens de l'enquête et repère un appel déjà fait. Les tours et la durée étaient déjà limités au TP2."""

    def __init__(self, budget: int | None = None):
        self.budget = budget or int(os.environ.get("ENQUETE_MAX_TOKENS", "40000"))
        self.tokens = 0

    def compter(self, reponse) -> None:
        self.tokens += (getattr(reponse, "usage_metadata", None) or {}).get("total_tokens", 0)

    def verifier(self) -> None:
        """Avant chaque nouvel appel : assez dépensé, le diagnostic se fera avec les faits déjà lus."""
        if self.tokens >= self.budget:
            mesures.compter("budget_enquete")
            raise BudgetAtteint(f"{self.tokens} tokens dépensés, limite {self.budget}")

    @staticmethod
    def deja_faits(reponse, messages: list) -> bool:
        """Vrai si TOUS les appels demandés ont déjà leur réponse plus haut dans la conversation."""
        empreinte = lambda a: (a["name"], json.dumps(a["args"], sort_keys=True))
        vus = {empreinte(a) for m in messages for a in getattr(m, "tool_calls", None) or []}
        return bool(reponse.tool_calls) and all(empreinte(a) in vus for a in reponse.tool_calls)
