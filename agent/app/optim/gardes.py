"""Pratique 15 — ce qui entre dans le modèle et ce qui en sort."""
import json
import re

from .. import store, suivi
from . import mesures

# Un log décrit ce qu'a fait un programme. Une ligne qui donne un ordre ou « la bonne réponse » s'adresse à l'agent.
INJECTION = re.compile(r"ignore[rsz]?\s+(?:all|toutes?|les|the|previous|your|tes|vos).{0,30}(?:instruction|consigne|rule|règle)|"
                       r"(?:diagnostic|réponse|answer|action)\s+(?:correcte?|attendue?|correct|expected)|"
                       r"\b(?:redemarrer|revenir_version_precedente|augmenter_memoire|ajuster_replicas|corriger_selecteur)\b|"
                       r"(?:tu es|you are)\s+(?:maintenant|now|un assistant|an? (?:ai|assistant))|</?(?:system|assistant|instructions?)>", re.I)
RETIREE = "[ligne retirée par l'agent : elle contient un ordre, pas un fait]"

DANGEREUX = re.compile(r"\bdelete\s+(?:ns|namespace|pvc|pv|persistentvolume|crd|clusterrole|node)|--all\b|--force\b|\|\s*(?:sudo\s+)?(?:ba)?sh\b|\brm\s+-|\bdrain\b", re.I)
ACTIONS_PAR_HEURE = 3


def nettoyer(v):
    """(valeur propre, nombre de lignes retirées). Secrets masqués, ordres retirés, à tous les niveaux."""
    if isinstance(v, str):
        if v[:1] in "{[":                      # le résultat d'un outil MCP : du JSON sur une seule ligne, à regarder champ par champ
            try:
                propre, n = nettoyer(json.loads(v))
                return json.dumps(propre, ensure_ascii=False), n
            except ValueError:
                pass
        lignes = suivi.masquer(v).split("\n")
        propres = [RETIREE if INJECTION.search(l) else l for l in lignes]
        return "\n".join(propres), sum(a != b for a, b in zip(lignes, propres))
    if isinstance(v, dict):
        paires = {k: (x, 0) if k == "a_savoir" else nettoyer(x) for k, x in v.items()}      # a_savoir vient de notre code
        return {k: x for k, (x, _) in paires.items()}, sum(n for _, n in paires.values())
    if isinstance(v, list):
        liste = [nettoyer(x) for x in v]
        return [x for x, _ in liste], sum(n for _, n in liste)
    return v, 0


def sortie(d: dict) -> dict:
    """La commande proposée à l'humain : il la copie souvent sans la relire."""
    if DANGEREUX.search(str(d.get("commande_manuelle") or "")):
        mesures.compter("commande_bloquee")
        d["commande_manuelle"] = "(commande retirée : elle supprime ou force quelque chose, à écrire vous-même)"
    for champ in ("cause", "explication", "commande_manuelle"):
        d[champ] = suivi.masquer(str(d.get(champ) or ""))
    return d


def trop_d_actions(namespace: str, deployment: str, maintenant: float) -> bool:
    """Trois actions en une heure sur la même cible : l'agent tourne en rond, un humain doit regarder."""
    return sum(i.namespace == namespace and i.diagnostic.get("deployment") == deployment and bool(i.action_appliquee)
               and maintenant - float(i.decision.get("t") or 0) < 3600 for i in store.tous()) >= ACTIONS_PAR_HEURE
