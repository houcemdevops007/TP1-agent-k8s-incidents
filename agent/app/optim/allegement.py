"""Pratiques 3 et 5 — la même information en moins de tokens. Jamais de résumé par un modèle : un chiffre faux coûterait plus cher."""
import json
import os
import re

LIGNES_MAX = 25
ERREUR = re.compile(r"error|erreur|fatal|exception|panic|denied|refus|fail|échec|killed|oom|timeout|not found|absent|introuvable|manquant", re.I)
# Ce qui change à chaque ligne sans rien apprendre : date, heure, identifiants. Sert à COMPARER, la ligne gardée reste entière.
BRUIT = [(re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[.,\d]*(?:Z|[+-]\d\d:?\d\d)?"), "<date>"), (re.compile(r"\b\d\d:\d\d:\d\d[.,\d]*\b"), "<heure>"),
         (re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I), "<uuid>"), (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{12,}\b", re.I), "<id>"),
         (re.compile(r"(?<=-)[a-z0-9]{8,10}-[a-z0-9]{5}\b"), "<pod>")]


def normaliser(texte: str) -> str:
    for motif, neuf in BRUIT:
        texte = motif.sub(neuf, texte)
    return texte


def logs(texte: str, lignes_max: int = LIGNES_MAX) -> str:
    """Lignes répétées regroupées (× N), puis : toutes les erreurs et la fin. L'ordre est gardé."""
    vues: dict[str, list] = {}
    for l in texte.splitlines():
        if l.strip():
            vues.setdefault(normaliser(l.strip()), [l.rstrip(), 0])[1] += 1
    lignes = [f"{l} (× {n})" if n > 1 else l for l, n in vues.values()]
    if len(lignes) <= lignes_max:
        return "\n".join(lignes)
    fin = set(range(len(lignes) - lignes_max // 2, len(lignes)))
    erreurs = [i for i, l in enumerate(lignes) if ERREUR.search(l) and i not in fin]
    gardees = sorted(fin | set(erreurs[:lignes_max - len(fin)]))
    return f"[{len(lignes) - len(gardees)} lignes sans erreur retirées]\n" + "\n".join(lignes[i] for i in gardees)


def alleger(v):
    """Retire les champs vides et regroupe les logs, à tous les niveaux. 0 et false sont des faits : ils restent."""
    if isinstance(v, dict):
        propre = {k: alleger(x) for k, x in v.items()}
        return {k: x for k, x in propre.items() if x is not None and x != "" and x != [] and x != {}}
    if isinstance(v, list):
        return [alleger(x) for x in v]
    if isinstance(v, str) and v.count("\n") > 3:
        return logs(v)
    return v


def resultat_outil(texte: str) -> str:
    """Le résultat d'un outil MCP : du JSON aéré ou des logs. Même entrée, même sortie : le cache de préfixe reste valable."""
    try:
        return json.dumps(alleger(json.loads(texte)), ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        return logs(texte)


def tokens(texte: str) -> int:
    """Estimation : 3,5 caractères par token en français. Suffisant pour un plafond."""
    return int(len(texte) / 3.5)


def plafonner(faits: dict, budget: int | None = None) -> dict:
    """Fenêtre de contexte : au-delà du budget, on coupe d'abord les longs textes de l'enquête, jamais l'état du pod ni les versions."""
    budget = budget or int(os.environ.get("CONTEXTE_MAX_TOKENS", "3500"))
    taille = lambda f: tokens(json.dumps(f, ensure_ascii=False, default=str))
    f = json.loads(json.dumps(faits, ensure_ascii=False, default=str))
    for limite in (1500, 800, 400):
        if taille(f) <= budget:
            return f
        for o in f.get("enquete") or []:
            if isinstance(o.get("resultat"), str) and len(o["resultat"]) > limite:
                o["resultat"] = "[…] " + o["resultat"][-limite:]
        if isinstance(f.get("logs"), str) and len(f["logs"]) > limite:
            f["logs"] = "[…] " + f["logs"][-limite:]
    return f
