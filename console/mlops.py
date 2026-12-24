"""Page MLOps (TP4) : lancer un examen, comparer les configurations, mettre la meilleure en service.

La console n'évalue rien elle-même : Argo exécute le pipeline evaluation-agent, MLflow garde les notes, elle les rassemble.
Le verdict (« possible », ou ce qui empêche la mise en service) est posé sur chaque run par l'étape choisir du pipeline.
"""
import httpx

TIMEOUT = 8
EN_SERVICE = "en-service"
EXAMENS_AFFICHES = 8
# Les pannes de l'examen (tp2/evaluation/pannes.yaml du TP4) : un petit examen va vite, seul l'examen complet permet une mise en service.
PANNES = ("image", "memoire", "memoire-inconnue", "variable", "injection", "pvc", "service", "quota", "tache", "volume", "noeud", "certificat")


def _mlflow(conf: dict, methode: str, chemin: str, **kw) -> dict:
    r = httpx.request(methode, f"{conf['mlflow']['url'].rstrip('/')}/api/2.0/mlflow/{chemin}", timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r.json()


def _experience(conf: dict) -> str:
    nom = conf["mlflow"]["experience"]
    if not conf["mlflow"]["url"] or not nom:
        raise ValueError("renseignez l'adresse de MLflow et votre expérience (tp4-<candidat>) dans la page Intégrations")
    try:
        return _mlflow(conf, "GET", "experiments/get-by-name", params={"experiment_name": nom})["experiment"]["experiment_id"]
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise ValueError(f"l'expérience « {nom} » n'existe pas encore dans MLflow : lancez un premier examen") from e
        raise


def _run(brut: dict) -> dict:
    v = {k: {x["key"]: x["value"] for x in brut["data"].get(k) or []} for k in ("metrics", "params", "tags")}
    m, p, t = v["metrics"], v["params"], v["tags"]
    return {"run_id": brut["info"]["run_id"], "fini": brut["info"].get("status") == "FINISHED", "debut": int(brut["info"].get("start_time") or 0) / 1000,
            "workflow": t.get("workflow", ""), "modele": p.get("modele", "?"), "variante": p.get("variante", "?"),
            "temperature": p.get("temperature"), "avec_rag": p.get("avec_rag") == "True", "avec_mcp": p.get("avec_mcp") == "True",
            "examen": p.get("examen", ""), "consignes": t.get("consignes", ""), "verdict": t.get("verdict", ""), "champion": t.get("champion") == "oui",
            "a_blanc": t.get("a_blanc") == "oui", "note": m.get("note"), "actions_refusees": m.get("actions_refusees"), "tokens": m.get("tokens"),
            "duree_moyenne_s": m.get("duree_moyenne_s"),
            "pannes": {k.removeprefix("panne_"): x for k, x in m.items() if k.startswith("panne_")}}


def _autres_experiences(conf: dict, exp: str) -> list[str]:
    """Aucun examen ici : dans quelle autre expérience du TP4 y en a-t-il ? (nom du candidat absent ou différent côté pipeline)"""
    liste = _mlflow(conf, "GET", "experiments/search", params={"max_results": 200, "filter": "name LIKE 'tp4-%'"}).get("experiments") or []
    noms = {e["experiment_id"]: e["name"] for e in liste if e["experiment_id"] != exp}
    if not noms:
        return []
    runs = _mlflow(conf, "POST", "runs/search", json={"experiment_ids": list(noms), "max_results": 50, "filter": "tags.type = 'evaluation-agent'"}).get("runs") or []
    return sorted({noms[r["info"]["experiment_id"]] for r in runs})


def examens(conf: dict) -> dict:
    """Les derniers examens, un par workflow, chacun avec ses configurations classées."""
    exp = _experience(conf)
    bruts = _mlflow(conf, "POST", "runs/search", json={"experiment_ids": [exp], "max_results": 200, "filter": "tags.type = 'evaluation-agent'",
                                                       "order_by": ["attributes.start_time DESC"]}).get("runs") or []
    groupes: dict[str, list] = {}
    for r in map(_run, bruts):
        if r["workflow"] and r["note"] is not None and r["fini"]:
            groupes.setdefault(r["workflow"], []).append(r)
    liste = [{"workflow": w, "debut": min(r["debut"] for r in runs), "examen": runs[0]["examen"], "partiel": len(runs[0]["pannes"]) < len(PANNES), "a_blanc": runs[0]["a_blanc"],
              "runs": sorted(runs, key=lambda r: (-r["note"], r["actions_refusees"] or 0, r["duree_moyenne_s"] or 0))}
             for w, runs in list(groupes.items())[:EXAMENS_AFFICHES]]
    return {"examens": liste, "experience": conf["mlflow"]["experience"], "ailleurs": [] if liste else _autres_experiences(conf, exp), "lien": f"{conf['mlflow']['url'].rstrip('/')}/#/experiments/{exp}"}


def workflows(conf: dict) -> list[dict]:
    c = conf["argo"]
    r = httpx.get(f"{c['url'].rstrip('/')}/api/v1/workflows/{c['namespace']}", params={"listOptions.limit": "30"}, timeout=TIMEOUT)
    r.raise_for_status()
    sortie = []
    for w in r.json().get("items") or []:
        s = w.get("status") or {}
        sortie.append({"nom": w["metadata"]["name"], "phase": s.get("phase") or "Pending", "progression": s.get("progress", ""), "debut": s.get("startedAt"),
                       "fin": s.get("finishedAt"), "message": s.get("message", ""),
                       "arrete": bool((w.get("spec") or {}).get("shutdown"))})
    return sorted(sortie, key=lambda w: w["debut"] or "9", reverse=True)[:6]


def lancer(conf: dict, parametres: dict) -> str:
    """Soumet le WorkflowTemplate du TP4. « promouvoir » reste à non : depuis la console, c'est un humain qui met en service."""
    c = conf["argo"]
    r = httpx.post(f"{c['url'].rstrip('/')}/api/v1/workflows/{c['namespace']}/submit", timeout=20, json={
        "namespace": c["namespace"], "resourceKind": "WorkflowTemplate", "resourceName": "evaluation-agent",
        "submitOptions": {"labels": "declencheur=console", "parameters": [f"{k}={v}" for k, v in parametres.items()] + ["promouvoir=non"]}})
    if r.status_code == 404:
        raise ValueError("le WorkflowTemplate evaluation-agent n'est pas installé dans mlops (TP4, partie 3)")
    r.raise_for_status()
    return r.json()["metadata"]["name"]


def configuration_a_appliquer(conf: dict, run_id: str, spec: dict) -> tuple[dict, dict]:
    """(run, modification de la spec) si la mise en service est permise. Lève PermissionError avec la raison sinon."""
    exp = _experience(conf)
    brut = _mlflow(conf, "GET", "runs/get", params={"run_id": run_id})["run"]
    if brut["info"].get("experiment_id") != exp:
        raise PermissionError("ce run n'appartient pas à votre expérience")
    run = _run(brut)
    if run["verdict"] != "possible":
        raise PermissionError(f"mise en service refusée par le pipeline : {run['verdict'] or 'examen non terminé'}")
    if len(run["pannes"]) < len(PANNES):
        raise PermissionError(f"examen partiel ({len(run['pannes'])} pannes sur {len(PANNES)}) : refaites-le avec toutes les pannes avant de mettre en service")
    voisins = _mlflow(conf, "POST", "runs/search", json={"experiment_ids": [exp], "max_results": 50, "filter": f"tags.workflow = '{run['workflow']}'"})
    reference = next((r for r in map(_run, voisins.get("runs") or []) if r["variante"] == EN_SERVICE and r["fini"]), None)
    if reference is None or (reference["modele"], reference["consignes"].strip()) != (spec.get("modele"), (spec.get("consignes") or "").strip()):
        raise PermissionError("la configuration de l'agent a changé depuis cet examen : relancez-le")
    return run, {"modele": run["modele"], "temperature": float(run["temperature"]), "consignes": run["consignes"], "rag": {"actif": run["avec_rag"]}}


def marquer_champion(conf: dict, run_id: str) -> None:
    exp = _experience(conf)
    anciens = _mlflow(conf, "POST", "runs/search", json={"experiment_ids": [exp], "max_results": 50, "filter": "tags.champion = 'oui'"}).get("runs") or []
    for r in anciens:
        _mlflow(conf, "POST", "runs/set-tag", json={"run_id": r["info"]["run_id"], "key": "champion", "value": "ancien"})
    _mlflow(conf, "POST", "runs/set-tag", json={"run_id": run_id, "key": "champion", "value": "oui"})
