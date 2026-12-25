"""Garde-fou de la passerelle : aucun secret ne sort vers un fournisseur, quel que soit le client (agent, n8n, script).

LiteLLM appelle async_pre_call_hook avant chaque envoi. Ici, une seule règle, au seul endroit où tout passe.
"""
import logging
import re

from litellm.integrations.custom_logger import CustomLogger
from prometheus_client import Counter

log = logging.getLogger("masquage")
MASQUES = Counter("passerelle_secrets_masques", "Secrets masqués avant l'envoi au modèle", ["modele"])

SECRETS = [
    # motdepasse=…, "token": "…", api_key: …
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|mot[_ ]de[_ ]passe)[\w-]*\\*[\"']?\s*[=:]\s*\\*[\"']?)(?!\*\*\*)[^\s\\\"',;&}<]{4,}"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[\w.~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(://[^\s:/@]+:)[^\s@*]+(@)"), r"\1***\2"),
    (re.compile(r"\b(?:sk-[\w-]{16,}|AKIA[0-9A-Z]{16}|gh[pousr]_\w{20,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)"), "***"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "***"),
]


def masquer(v):
    """(valeur masquée, nombre de secrets), à tous les niveaux : messages, blocs de contenu, résultats d'outils."""
    if isinstance(v, str):
        total = 0
        for motif, neuf in SECRETS:
            v, n = motif.subn(neuf, v)
            total += n
        return v, total
    if isinstance(v, dict):
        paires = {k: masquer(x) for k, x in v.items()}
        return {k: x for k, (x, _) in paires.items()}, sum(n for _, n in paires.values())
    if isinstance(v, list):
        liste = [masquer(x) for x in v]
        return [x for x, _ in liste], sum(n for _, n in liste)
    return v, 0


class Masquage(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        for champ in ("messages", "input", "instructions"):      # /v1/chat/completions, puis /v1/responses
            if champ in data:
                data[champ], n = masquer(data[champ])
                if n:
                    MASQUES.labels(str(data.get("model"))).inc(n)
                    log.warning("%d secret(s) masqué(s) avant l'envoi à %s", n, data.get("model"))
        return data


instance = Masquage()
