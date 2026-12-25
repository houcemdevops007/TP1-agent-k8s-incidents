"""Pratique 7 — le RAG du TP3, avec une meilleure question et un second tri.

Déjà en place depuis le TP3 : recherche hybride (sens + mots, fusion RRF), un morceau par section, titre et section dans le vecteur (contexte).
Ajouté ici : la question est nettoyée et traduite (sans appel au modèle), et un modèle ne reclasse les extraits que si les deux premiers se valent.
"""
import json
import re

from .. import config, llm, runbooks
from . import allegement, mesures, situer

# Les runbooks sont écrits en français, Kubernetes parle anglais
TRADUCTIONS = {"ImagePullBackOff|ErrImagePull|manifest unknown": "image introuvable registre version", "OOMKilled": "mémoire insuffisante limite dépassée",
               "CrashLoopBackOff": "conteneur redémarre en boucle", "FailedScheduling|Unschedulable": "pod non planifiable aucun nœud",
               "unbound.*PersistentVolumeClaim|storageclass": "volume PVC en attente StorageClass", "Readiness probe failed": "sonde readiness pod non prêt",
               "Liveness probe failed": "sonde liveness redémarrages", "no such host|could not resolve|Temporary failure in name": "résolution DNS échoue",
               "environment variable|variable d'environnement|not set": "variable de configuration manquante", "exceeded quota": "quota atteint"}
CANDIDATS = 8
ECART = 0.10


def questions(brute: str) -> list[str]:
    """La question sans identifiants (« web-6c8d9-q7xkz » n'est dans aucun runbook), puis sa version française."""
    propre = re.sub(r"<\w+>", " ", allegement.normaliser(brute))
    propre = re.sub(r"\s+", " ", propre).strip()
    francais = " ".join(t for motif, t in TRADUCTIONS.items() if re.search(motif, brute, re.I))
    return [propre, francais] if francais else [propre]


def chercher(brute: str, nombre: int, r: dict) -> tuple[list[dict], str]:
    conf = config.integration_rag()
    scores, extraits, remarque = {}, {}, ""
    with runbooks.connexion(conf, config.secret("rag_mot_de_passe")) as cnx:
        for q in questions(brute):
            try:
                liste = runbooks.rechercher(cnx, q, "hybride", CANDIDATS, runbooks.adresse_embeddings(conf, r), conf["modele_embedding"])
            except runbooks.httpx.HTTPError as e:
                liste = runbooks.rechercher(cnx, q, "mots", CANDIDATS, "", "")
                remarque = f"recherche par mots seulement, embeddings indisponibles ({type(e).__name__})"
            for x in liste:
                c = (x["source"], x["section"])
                scores[c], extraits[c] = scores.get(c, 0) + x["score"], x
        classement = [{**extraits[c], "score": round(s, 4)} for c, s in sorted(scores.items(), key=lambda y: -y[1])][:CANDIDATS]
        classement = reclasser(brute, classement, r)
        return runbooks.ajouter_correction(cnx, classement[:nombre]), remarque


def doute(liste: list[dict]) -> bool:
    """Les deux meilleurs extraits viennent de deux runbooks différents, avec presque le même score."""
    autre = next((x for x in liste[1:] if x["source"] != liste[0]["source"]), None) if liste else None
    return bool(autre) and autre["score"] >= liste[0]["score"] * (1 - ECART)


SCHEMA_ORDRE = {"type": "object", "properties": {"ordre": {"type": "array", "items": {"type": "integer"}}}, "required": ["ordre"], "additionalProperties": False}


def reclasser(question: str, liste: list[dict], r: dict) -> list[dict]:
    """Un appel court au modèle, seulement en cas de doute. S'il échoue, l'ordre d'origine reste bon."""
    if not doute(liste):
        return liste
    fiches = "\n".join(f"{i} [{x['source']}] {x['section']} : {x['extrait'][:220]}" for i, x in enumerate(liste))
    messages = [{"role": "system", "content": "Tu classes des extraits de runbooks. Réponds en JSON : {\"ordre\": [numéros des extraits qui parlent de CETTE panne, "
                 "du plus utile au moins utile]}. Liste vide si aucun n'en parle."},
                {"role": "user", "content": f"PANNE : {question[:600]}\n\nEXTRAITS :\n{fiches}"}]
    situer(etape="reclassement")
    try:
        ordre = json.loads(llm.demander(messages, r["modele"], 0.0, schema=SCHEMA_ORDRE))["ordre"]
        ordre = list(dict.fromkeys(i for i in ordre if isinstance(i, int) and 0 <= i < len(liste)))
    except Exception:       # modèle occupé, JSON illisible… : le classement RRF suffit
        return liste
    mesures.compter("rag_reclasse")
    return [liste[i] for i in ordre]
