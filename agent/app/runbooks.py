"""TP3 dans l'agent — chercher les runbooks de l'équipe (RAG) avant de diagnostiquer. Désactivé par défaut."""
import httpx

from . import config

DELAI_S = 6

SQL_MOTS = """
WITH q AS (SELECT replace(plainto_tsquery('french', %(q)s)::text, '&', '|')::tsquery AS requete)
SELECT source, titre, section, contenu, ts_rank_cd(tsv, q.requete) AS score
FROM morceaux, q WHERE q.requete::text <> '' AND tsv @@ q.requete ORDER BY score DESC LIMIT %(n)s"""

SQL_VECTEUR = """
SELECT source, titre, section, contenu, 1 - (embedding <=> %(v)s::vector) AS score
FROM morceaux ORDER BY embedding <=> %(v)s::vector LIMIT %(n)s"""

SQL_CORRECTION = """
SELECT source, titre, section, contenu, 0 AS score
FROM morceaux WHERE source = %(s)s AND section ILIKE 'correction%%' ORDER BY id LIMIT 1"""


def connexion(conf: dict, mot_de_passe: str):
    import psycopg  # importé ici : l'agent démarre et travaille sans la base, comme aux TP1 et TP2
    return psycopg.connect(host=conf["hote"], port=int(conf["port"]), dbname=conf["base"], user=conf["utilisateur"],
                           password=mot_de_passe, connect_timeout=DELAI_S)


def adresse_embeddings(conf: dict, reglages: dict) -> str:
    """L'Ollama qui vectorise : celui de la carte RAG, sinon celui du diagnostic, sinon celui de la ConfigMap."""
    if conf["ollama_url"]:
        return conf["ollama_url"]
    return reglages["llm_url"] if reglages.get("llm_api", "ollama") == "ollama" and reglages.get("llm_url") else config.OLLAMA_URL


def rechercher(cnx, question: str, mode: str, nombre: int, ollama_url: str, modele: str) -> list[dict]:
    """La recherche du TP3 : « mots », « vecteur » ou « hybride » (les deux classements fusionnés par RRF)."""
    listes = []
    if mode in ("mots", "hybride"):
        listes.append(cnx.execute(SQL_MOTS, {"q": question, "n": 20}).fetchall())
    if mode in ("vecteur", "hybride"):
        r = httpx.post(f"{ollama_url.rstrip('/')}/api/embed", timeout=60,
                       json={"model": modele, "input": ["search_query: " + question]})
        r.raise_for_status()
        vecteur = "[" + ",".join(str(x) for x in r.json()["embeddings"][0]) + "]"
        listes.append(cnx.execute(SQL_VECTEUR, {"v": vecteur, "n": 20}).fetchall())
    if mode == "hybride":
        scores, lignes = {}, {}
        for liste in listes:
            for rang, l in enumerate(liste, start=1):
                cle = (l[0], l[2], l[3])
                scores[cle] = scores.get(cle, 0) + 1 / (60 + rang)
                lignes[cle] = l
        classement = [(lignes[c], s) for c, s in sorted(scores.items(), key=lambda x: -x[1])]
    else:
        classement = [(l, float(l[4])) for l in listes[0]]
    return [_extrait(l, s) for l, s in classement[:nombre]]


def _extrait(ligne, score: float) -> dict:
    return {"source": ligne[0], "titre": ligne[1], "section": ligne[2], "extrait": ligne[3], "score": round(score, 4)}


def requete(alerte: dict, faits: dict) -> str:
    """Le symptôme en quelques mots : nom d'alerte, raisons, codes de sortie, événements, dernière ligne de log."""
    mots = [alerte.get("nom", "")]
    for c in faits.get("conteneurs") or []:
        arret = c.get("dernier_arret") or {}
        mots += [(c.get("en_attente") or {}).get("raison", ""), arret.get("raison", "")]
        if arret.get("code_sortie"):
            mots.append(f"code {arret['code_sortie']}")
    mots += [e.split(":", 1)[-1][:120] for e in faits.get("evenements") or []]
    lignes = [l for l in (faits.get("logs") or "").splitlines() if l.strip()]
    if lignes:
        mots.append(lignes[-1][:120])
    return " ".join(m for m in mots if m)


def chercher(question: str, nombre: int, reglages: dict, conf: dict | None = None,
             mot_de_passe: str | None = None) -> tuple[list[dict], str]:
    """(extraits, remarque) pour le diagnostic. Par défaut, la connexion saisie dans la carte RAG de la console."""
    conf = conf or config.integration_rag()
    mdp = config.secret("rag_mot_de_passe") if mot_de_passe is None else mot_de_passe
    remarque = ""
    with connexion(conf, mdp) as cnx:
        try:
            extraits = rechercher(cnx, question, "hybride", nombre, adresse_embeddings(conf, reglages), conf["modele_embedding"])
        except httpx.HTTPError as e:  # Ollama injoignable ou modèle d'embedding absent : les mots exacts suffisent souvent
            extraits = rechercher(cnx, question, "mots", nombre, "", "")
            remarque = f"recherche par mots seulement, embeddings indisponibles ({type(e).__name__})"
        return ajouter_correction(cnx, extraits), remarque


def ajouter_correction(cnx, extraits: list[dict]) -> list[dict]:
    """Les symptômes font trouver le bon document, mais la règle à appliquer est dans sa section « Correction »."""
    if not extraits or any(x["source"] == extraits[0]["source"] and x["section"].lower().startswith("correction")
                           for x in extraits):
        return extraits
    ligne = cnx.execute(SQL_CORRECTION, {"s": extraits[0]["source"]}).fetchone()
    return extraits + [_extrait(ligne, 0)] if ligne else extraits


def pour_le_prompt(extraits: list[dict]) -> str:
    blocs = "\n\n".join(f"[{x['source']}] {x['section']}\n{x['extrait']}" for x in extraits)
    return ("RUNBOOKS DE L'ÉQUIPE (trouvés par recherche ; certains peuvent être hors sujet) :\n" + blocs
            + "\n\nSi un runbook correspond aux FAITS, applique sa règle : elle prime sur les valeurs par défaut. Ajoute au JSON "
              "le champ \"runbook\" : le nom du fichier suivi, tel qu'écrit entre crochets, ou null si aucun ne correspond.")


def citation(valeur, extraits: list[dict]) -> str | None:
    """Le runbook cité, seulement s'il fait partie de ceux fournis : un modèle peut inventer une source."""
    texte = str(valeur or "")
    return next((x["source"] for x in extraits if x["source"] in texte), None)
