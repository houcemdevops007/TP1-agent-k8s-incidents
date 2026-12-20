"""Connexion de la console aux outils des TP suivants.

TP2  serveur MCP k8s-incidents  : liste des outils, appel d'un outil en lecture
TP3  RAG (pgvector)             : recherche dans les runbooks
TP3  Langfuse                   : export des diagnostics notés comme jeu d'évaluation (dataset)
TP4  MLflow                     : modèles enregistrés et version « champion »
TP4  service d'anomalies        : score des pods d'un namespace
TP4  Argo Workflows             : derniers workflows
TP5  n8n                        : état, et envoi d'un incident de test au webhook

Les adresses sont dans la ConfigMap agent-ia-integrations, les mots de passe et clés dans le Secret du même nom.
Chaque outil est facultatif : non configuré, il est simplement affiché comme tel.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

DEFAUTS = {
    "mcp": {"url": "http://mcp-k8s.agent-ia.svc:8080/mcp"},
    "rag": {"hote": "pgvector.agent-ia.svc", "port": "5432", "base": "rag", "utilisateur": "rag",
            "modele_embedding": "nomic-embed-text", "ollama_url": ""},
    "langfuse": {"url": "", "dataset": "agent-ia-incidents"},
    "mlflow": {"url": "", "modele": ""},
    "anomalies": {"url": "http://anomalies.agent-ia.svc:8080"},
    "argo": {"url": "http://argo-workflows-server.argo.svc:2746", "namespace": "mlops"},
    "n8n": {"url": "", "webhook": ""},
}
SECRETS = {"rag": ["mot_de_passe"], "langfuse": ["cle_publique", "cle_secrete"]}
TITRES = {"mcp": "Serveur MCP (TP2)", "rag": "RAG des runbooks (TP3)", "langfuse": "Langfuse (TP3)",
          "mlflow": "MLflow (TP4)", "anomalies": "Service d'anomalies (TP4)", "argo": "Argo Workflows (TP4)",
          "n8n": "n8n (TP5)"}
TIMEOUT = 6


def fusionner(conf: dict | None) -> dict:
    conf = conf or {}
    return {k: {**v, **{c: x for c, x in (conf.get(k) or {}).items() if c in v}} for k, v in DEFAUTS.items()}


# ---------------------------------------------------------------- MCP (JSON-RPC sur Streamable HTTP)

def _mcp_post(url: str, corps: dict, session: str | None) -> tuple[dict | None, str | None]:
    entetes = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "MCP-Protocol-Version": "2025-06-18"}
    if session:
        entetes["Mcp-Session-Id"] = session
    r = httpx.post(url, json=corps, headers=entetes, timeout=TIMEOUT)
    r.raise_for_status()
    session = r.headers.get("mcp-session-id", session)
    if "id" not in corps:                       # notification : pas de réponse
        return None, session
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        for ligne in r.text.splitlines():       # la réponse est dans une ligne « data: … »
            if ligne.startswith("data:"):
                message = json.loads(ligne[5:].strip())
                if message.get("id") == corps["id"]:
                    return message, session
        raise ValueError("réponse MCP vide")
    return r.json(), session


def _mcp_session(url: str) -> str | None:
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "console-agent-ia", "version": "1.0"}}}
    _, session = _mcp_post(url, init, None)
    _mcp_post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    return session


def mcp_outils(conf: dict) -> list[dict]:
    url = conf["mcp"]["url"]
    session = _mcp_session(url)
    rep, _ = _mcp_post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    if "error" in rep:
        raise ValueError(rep["error"].get("message"))
    return [{"nom": t["name"], "description": (t.get("description") or "").strip().split("\n")[0],
             "lecture_seule": bool((t.get("annotations") or {}).get("readOnlyHint")),
             "parametres": list(((t.get("inputSchema") or {}).get("properties") or {}).keys())}
            for t in rep["result"]["tools"]]


def mcp_appeler(conf: dict, outil: str, arguments: dict) -> dict:
    """Appelle un outil MCP, uniquement s'il est annoncé en lecture seule (readOnlyHint)."""
    outils = {o["nom"]: o for o in mcp_outils(conf)}
    if outil not in outils:
        raise ValueError(f"outil inconnu : {outil}")
    if not outils[outil]["lecture_seule"]:
        raise PermissionError("la console n'appelle que les outils en lecture seule")
    url = conf["mcp"]["url"]
    session = _mcp_session(url)
    rep, _ = _mcp_post(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": outil, "arguments": arguments}}, session)
    if "error" in rep:
        raise ValueError(rep["error"].get("message"))
    res = rep["result"]
    texte = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
    return {"erreur": bool(res.get("isError")), "texte": texte}


# ---------------------------------------------------------------- RAG (pgvector, TP3)

SQL_MOTS = """
WITH q AS (SELECT replace(plainto_tsquery('french', %(q)s)::text, '&', '|')::tsquery AS requete)
SELECT source, titre, section, contenu, ts_rank_cd(tsv, q.requete) AS score
FROM morceaux, q WHERE q.requete::text <> '' AND tsv @@ q.requete ORDER BY score DESC LIMIT %(n)s"""
SQL_VECTEUR = """
SELECT source, titre, section, contenu, 1 - (embedding <=> %(v)s::vector) AS score
FROM morceaux ORDER BY embedding <=> %(v)s::vector LIMIT %(n)s"""


def _rag_connexion(conf: dict, secrets: dict):
    import psycopg  # importé ici : la console démarre même sans la bibliothèque
    r = conf["rag"]
    return psycopg.connect(host=r["hote"], port=int(r["port"]), dbname=r["base"], user=r["utilisateur"],
                           password=secrets.get("rag", {}).get("mot_de_passe", ""), connect_timeout=TIMEOUT)


def rag_chercher(conf: dict, secrets: dict, question: str, mode: str = "hybride", nombre: int = 3,
                 ollama_url: str = "") -> list[dict]:
    resultats = {}
    with _rag_connexion(conf, secrets) as cnx:
        if mode in ("mots", "hybride"):
            resultats["mots"] = cnx.execute(SQL_MOTS, {"q": question, "n": 20}).fetchall()
        if mode in ("vecteur", "hybride"):
            url = conf["rag"]["ollama_url"] or ollama_url
            r = httpx.post(f"{url.rstrip('/')}/api/embed", timeout=60,
                           json={"model": conf["rag"]["modele_embedding"], "input": ["search_query: " + question]})
            r.raise_for_status()
            vecteur = "[" + ",".join(str(x) for x in r.json()["embeddings"][0]) + "]"
            resultats["vecteur"] = cnx.execute(SQL_VECTEUR, {"v": vecteur, "n": 20}).fetchall()
    if mode != "hybride":
        classement = [(l, float(l[4])) for l in resultats[mode]]
    else:  # fusion RRF, comme dans rag/recherche.py du TP3
        scores, lignes = {}, {}
        for liste in resultats.values():
            for rang, l in enumerate(liste, start=1):
                cle = (l[0], l[2], l[3][:60])
                scores[cle] = scores.get(cle, 0) + 1 / (60 + rang)
                lignes[cle] = l
        classement = [(lignes[c], s) for c, s in sorted(scores.items(), key=lambda x: -x[1])]
    return [{"source": l[0], "titre": l[1], "section": l[2], "extrait": l[3][:700], "score": round(s, 4)}
            for l, s in classement[:nombre]]


# ---------------------------------------------------------------- Langfuse

def _auth_langfuse(secrets: dict):
    s = secrets.get("langfuse", {})
    return (s.get("cle_publique", ""), s.get("cle_secrete", ""))


def langfuse_exporter(conf: dict, secrets: dict, jeu: list[dict]) -> dict:
    """Chaque diagnostic noté devient un élément du dataset : entrée = alerte + faits, attendu = cause + action.
    L'identifiant est l'empreinte de l'incident : réexporter met à jour au lieu de dupliquer."""
    url, nom = conf["langfuse"]["url"].rstrip("/"), conf["langfuse"]["dataset"]
    auth = _auth_langfuse(secrets)
    r = httpx.post(f"{url}/api/public/v2/datasets", auth=auth, timeout=TIMEOUT,
                   json={"name": nom, "description": "Diagnostics de l'agent IA notés depuis la console (TP1)"})
    if r.status_code >= 500 or r.status_code in (401, 403):
        r.raise_for_status()
    envoyes = 0
    for e in jeu:
        r = httpx.post(f"{url}/api/public/dataset-items", auth=auth, timeout=TIMEOUT, json={
            "datasetName": nom, "id": f"{nom}-{e['empreinte']}",
            "input": {"alerte": e["alerte"], "faits": e["faits"]},
            "expectedOutput": e["attendu"],
            "metadata": {"diagnostic_agent": e["diagnostic"], "note": e["note"], "modele": e.get("modele"),
                         "temperature": e.get("temperature")}})
        r.raise_for_status()
        envoyes += 1
    return {"dataset": nom, "elements": envoyes, "lien": f"{url}/"}


# ---------------------------------------------------------------- états

def _get_json(url: str, **kw):
    r = httpx.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text


def _etat_un(nom: str, conf: dict, secrets: dict) -> dict:
    c = conf[nom]
    base = {"id": nom, "titre": TITRES[nom], "config": c,
            "secrets": {s: bool(secrets.get(nom, {}).get(s)) for s in SECRETS.get(nom, [])}}
    if nom in ("langfuse", "mlflow", "n8n") and not c["url"]:
        return {**base, "ok": None, "detail": "non configuré"}
    try:
        if nom == "mcp":
            outils = mcp_outils(conf)
            return {**base, "ok": True, "detail": f"{len(outils)} outil(s)", "outils": outils}
        if nom == "rag":
            with _rag_connexion(conf, secrets) as cnx:
                n, sources = cnx.execute("SELECT count(*), count(DISTINCT source) FROM morceaux").fetchone()
            return {**base, "ok": True, "detail": f"{n} morceau(x) indexé(s), {sources} runbook(s)"}
        if nom == "langfuse":
            _get_json(f"{c['url'].rstrip('/')}/api/public/health")
            cles = all(base["secrets"].values())
            return {**base, "ok": True, "lien": c["url"],
                    "detail": "en ligne" + ("" if cles else " — clés API manquantes pour l'export")}
        if nom == "mlflow":
            d = _get_json(f"{c['url'].rstrip('/')}/api/2.0/mlflow/registered-models/search",
                          params={"max_results": 20})
            modeles = []
            for m in d.get("registered_models", []):
                if c["modele"] and m["name"] != c["modele"]:
                    continue
                alias = {a["alias"]: a["version"] for a in m.get("aliases", [])}
                modeles.append({"nom": m["name"], "champion": alias.get("champion"),
                                "versions": [v.get("version") for v in m.get("latest_versions", [])]})
            return {**base, "ok": True, "lien": c["url"], "modeles": modeles,
                    "detail": f"{len(modeles)} modèle(s) enregistré(s)"}
        if nom == "anomalies":
            _get_json(f"{c['url'].rstrip('/')}/sante")
            return {**base, "ok": True, "detail": "en ligne"}
        if nom == "argo":
            d = _get_json(f"{c['url'].rstrip('/')}/api/v1/workflows/{c['namespace']}",
                          params={"listOptions.limit": "5"})
            wf = [{"nom": w["metadata"]["name"], "phase": (w.get("status") or {}).get("phase", "?"),
                   "debut": (w.get("status") or {}).get("startedAt")} for w in (d.get("items") or [])]
            return {**base, "ok": True, "workflows": wf, "detail": f"{len(wf)} workflow(s) récent(s)"}
        if nom == "n8n":
            _get_json(f"{c['url'].rstrip('/')}/healthz")
            return {**base, "ok": True, "lien": c["url"],
                    "detail": "en ligne" + ("" if c["webhook"] else " — webhook de test non renseigné")}
    except Exception as e:  # injoignable, refusé, base absente…
        return {**base, "ok": False, "detail": f"{type(e).__name__} : {str(e)[:200]}"}
    return {**base, "ok": None, "detail": "inconnu"}


def etats(conf: dict, secrets: dict) -> list[dict]:
    with ThreadPoolExecutor(max_workers=len(DEFAUTS)) as ex:
        return list(ex.map(lambda n: _etat_un(n, conf, secrets), DEFAUTS))


def anomalies_score(conf: dict, namespace: str) -> dict:
    return _get_json(f"{conf['anomalies']['url'].rstrip('/')}/score", params={"namespace": namespace})


def n8n_tester(conf: dict, incident: dict) -> dict:
    if not conf["n8n"]["webhook"]:
        raise ValueError("adresse du webhook n8n non renseignée")
    r = httpx.post(conf["n8n"]["webhook"], timeout=TIMEOUT, json={
        "source": "console-agent-ia", "test": True, "envoye_le": time.time(), "incident": incident})
    r.raise_for_status()
    return {"statut": r.status_code, "reponse": r.text[:500]}
