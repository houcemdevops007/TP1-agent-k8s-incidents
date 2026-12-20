"""Étape 4.3 — demander un diagnostic structuré au modèle (Ollama)."""
import json

import httpx

from . import config
from .k8s import ACTIONS

SYSTEME = f"""Tu es un ingénieur SRE Kubernetes d'astreinte.
On te donne une alerte et des FAITS collectés sur le cluster. Tu réponds UNIQUEMENT en JSON :
{{
  "cause": "la cause probable en une phrase",
  "explication": "3 phrases maximum, en citant les faits qui le prouvent",
  "action": "une valeur parmi {list(ACTIONS)}",
  "parametres": {{}},
  "commande_manuelle": "la commande kubectl qu'un humain lancerait",
  "confiance": 0.0
}}
Règles :
- Base-toi seulement sur les faits fournis. Si une information manque, dis-le.
- revenir_version_precedente : image introuvable ou nouvelle version qui plante.
- augmenter_memoire : seulement si un conteneur s'est arrêté avec la raison OOMKilled ;
  parametres = {{"conteneur": "...", "memoire": "256Mi"}} (au plus le double de la limite actuelle).
- ajuster_replicas : parametres = {{"replicas": 2}}.
- redemarrer : blocage temporaire sans changement de version.
- aucune : erreur de configuration ou de code qu'aucune de ces actions ne corrige ; explique quoi corriger.
"""


def prompt_systeme(consignes: str = "") -> str:
    """Le prompt de base, suivi des consignes de l'équipe saisies dans la console."""
    if not consignes.strip():
        return SYSTEME
    return SYSTEME + "\nConsignes de l'équipe (prioritaires sur les règles ci-dessus si elles sont plus strictes) :\n" + consignes.strip()


def _demande(messages: list[dict], modele: str, temperature: float) -> str:
    r = httpx.post(
        f"{config.OLLAMA_URL}/api/chat",
        json={"model": modele, "messages": messages, "stream": False,
              "format": "json", "options": {"temperature": temperature}},
        timeout=config.OLLAMA_TIMEOUT_S,
    )
    r.raise_for_status()
    return r.json()["message"]["content"]


def diagnostiquer(alerte: dict, faits: dict, reglages: dict | None = None) -> dict:
    """Retourne le diagnostic du modèle (dict). Une nouvelle tentative si la réponse n'est pas exploitable.

    reglages : modèle, température et consignes ; par défaut ceux en vigueur (config.reglages()).
    La console les passe explicitement pour tester un prompt avant de l'enregistrer.
    """
    r = reglages or config.reglages()
    messages = [
        {"role": "system", "content": prompt_systeme(r.get("consignes", ""))},
        {"role": "user", "content": "ALERTE:\n" + json.dumps(alerte, ensure_ascii=False)
            + "\n\nFAITS:\n" + json.dumps(faits, ensure_ascii=False, default=str)},
    ]
    derniere_erreur = ""
    for _ in range(2):
        texte = _demande(messages, r["modele"], float(r["temperature"]))
        try:
            d = json.loads(texte)
            if not isinstance(d, dict) or "cause" not in d or "action" not in d:
                raise ValueError("champs cause/action absents")
            d.setdefault("parametres", {})
            d.setdefault("explication", "")
            d.setdefault("commande_manuelle", "")
            return d
        except ValueError as e:
            derniere_erreur = str(e)
            messages += [{"role": "assistant", "content": texte},
                         {"role": "user", "content": f"Réponse invalide ({e}). Renvoie uniquement le JSON demandé."}]
    raise ValueError(f"le modèle n'a pas rendu de JSON exploitable : {derniere_erreur}")
