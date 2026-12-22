"""Banc de test : plusieurs variantes (moteur, modèle, température, consignes) sur toutes les pannes types.

Score de chaque variante : bonne action, JSON valide du premier coup, temps de réponse, stabilité d'un essai à l'autre.
Les essais tournent dans un fil d'exécution ; la page interroge /api/banc/{id} pour suivre l'avancement.
"""
import threading
import time
import uuid

from pydantic import BaseModel, Field

from app import config as agent_config, k8s as agent_k8s, llm as agent_llm
from console.scenarios import SCENARIOS


class Variante(BaseModel):
    nom: str = Field(min_length=1, max_length=40)
    api: str = Field(default="", pattern="^(|ollama|openai)$")   # vide = moteur en vigueur
    url: str = Field(default="", max_length=300)                  # vide = adresse en vigueur
    cle: str = Field(default="", max_length=300)                  # jamais conservée après le banc
    modele: str = Field(min_length=1, max_length=200)
    temperature: float = Field(default=0.1, ge=0, le=1)
    consignes: str = Field(default="", max_length=4000)
    rag: bool = False                                             # ajouter les runbooks trouvés (TP3)


class Banc(BaseModel):
    variantes: list[Variante] = Field(min_length=1, max_length=3)
    scenarios: list[str] = []
    repetitions: int = Field(default=1, ge=1, le=3)


_JOBS: dict[str, dict] = {}
_VERROU = threading.Lock()


def controle_memoire(diag: dict, faits: dict) -> dict | None:
    """Pour augmenter_memoire : la valeur proposée, la limite actuelle et le facteur (64Mi pour 32Mi → ×2)."""
    if diag.get("action") != "augmenter_memoire":
        return None
    p = diag.get("parametres") or {}
    limite = ((faits.get("limites") or {}).get(p.get("conteneur")) or {}).get("memory")
    try:
        proposee = agent_k8s._memoire_mi(p.get("memoire", ""))
    except Exception:
        return {"proposee": str(p.get("memoire", "?")), "limite": limite, "facteur": None}
    try:
        facteur = round(proposee / agent_k8s._memoire_mi(limite), 2) if limite else None
    except Exception:
        facteur = None
    return {"proposee": f"{proposee}Mi", "limite": limite, "facteur": facteur}


def _fonction_demande(v: Variante):
    r = agent_config.reglages()
    api, url = v.api or r["llm_api"], v.url or r["llm_url"]
    cle = v.cle or (agent_config.secret("llm_cle") if url == r["llm_url"] else "")
    if api == "openai":
        return lambda m, modele, t: agent_llm.demande_openai(m, modele, t, url, cle), f"{api} · {url}"
    return lambda m, modele, t: agent_llm.demande_ollama(m, modele, t, url), f"{api} · {url}"


def _essai(v: Variante, cle_scenario: str, chercheur=None) -> dict:
    sc = SCENARIOS[cle_scenario]
    demande, moteur = _fonction_demande(v)
    trace = {}
    debut = time.time()
    res = {"variante": v.nom, "scenario": cle_scenario, "attendu": sc["attendu"], "moteur": moteur}
    try:
        extraits = chercheur(sc["alerte"], sc["faits"]) if v.rag else []
        d = agent_llm.diagnostiquer(sc["alerte"], sc["faits"], {"modele": v.modele, "temperature": v.temperature,
                                                                 "consignes": v.consignes}, trace=trace, demande=demande,
                                    runbooks=extraits)
    except Exception as e:
        return {**res, "ok": False, "erreur": str(e)[:300], "json_valide": False, "bonne_action": False,
                "duree_s": round(time.time() - debut, 1)}
    try:
        agent_k8s.valider(d.get("action", "aucune"), d.get("parametres") or {}, sc["faits"])
        garde_fous = True
    except agent_k8s.ActionRefusee:
        garde_fous = False
    except Exception:
        garde_fous = None   # retour arrière : demande l'historique réel du Deployment
    return {**res, "ok": True, "action": d.get("action"), "cause": d.get("cause", ""), "runbook": d.get("runbook"),
            "memoire": controle_memoire(d, sc["faits"]),
            "json_valide": len(trace.get("reponses", [])) == 1, "bonne_action": d.get("action") == sc["attendu"],
            "garde_fous": garde_fous, "duree_s": round(time.time() - debut, 1)}


def resumer(resultats: list[dict], variantes: list[str]) -> list[dict]:
    sortie = []
    for nom in variantes:
        r = [x for x in resultats if x["variante"] == nom]
        if not r:
            continue
        actions = {}
        for x in r:
            actions.setdefault(x["scenario"], set()).add(x.get("action"))
        sortie.append({
            "variante": nom, "essais": len(r),
            "bonnes_actions": round(100 * sum(x["bonne_action"] for x in r) / len(r)),
            "json_valides": round(100 * sum(x["json_valide"] for x in r) / len(r)),
            "echecs": sum(not x["ok"] for x in r),
            "duree_moyenne_s": round(sum(x["duree_s"] for x in r) / len(r), 1),
            "stable": all(len(a) == 1 for a in actions.values()),
            # valeurs de mémoire proposées, par panne : on voit si une consigne ou un modèle change la valeur
            "memoires": {sc: sorted({x["memoire"]["proposee"] for x in r if x["scenario"] == sc and x.get("memoire")})
                         for sc in sorted({x["scenario"] for x in r if x.get("memoire")})},
        })
    return sortie


def _executer(id_: str, banc: Banc, scenarios: list[str], chercheur=None) -> None:
    job = _JOBS[id_]
    for _ in range(banc.repetitions):
        for cle in scenarios:
            for v in banc.variantes:
                res = _essai(v, cle, chercheur)
                with _VERROU:
                    job["resultats"].append(res)
                    job["fait"] += 1
    job["etat"] = "termine"
    job["fin"] = time.time()


def lancer(banc: Banc, en_arriere_plan: bool = True, chercheur=None) -> str:
    """chercheur(alerte, faits) → extraits de runbooks, pour les variantes « avec runbooks »."""
    scenarios = [s for s in (banc.scenarios or list(SCENARIOS)) if s in SCENARIOS]
    if not scenarios:
        raise ValueError("aucun scénario connu")
    noms = [v.nom for v in banc.variantes]
    if len(set(noms)) != len(noms):
        raise ValueError("deux variantes portent le même nom")
    id_ = uuid.uuid4().hex[:10]
    with _VERROU:
        for ancien in sorted(_JOBS, key=lambda k: _JOBS[k]["debut"])[:-4]:   # garder les 5 derniers bancs
            _JOBS.pop(ancien)
        _JOBS[id_] = {"id": id_, "etat": "en_cours", "debut": time.time(), "fin": None, "fait": 0,
                      "total": len(scenarios) * len(banc.variantes) * banc.repetitions, "resultats": [],
                      "variantes": [v.model_dump(exclude={"cle"}) for v in banc.variantes], "scenarios": scenarios}
    if en_arriere_plan:
        threading.Thread(target=_executer, args=(id_, banc, scenarios, chercheur), daemon=True).start()
    else:
        _executer(id_, banc, scenarios, chercheur)
    return id_


def lire(id_: str) -> dict | None:
    with _VERROU:
        job = _JOBS.get(id_)
        if job is None:
            return None
        copie = {**job, "resultats": list(job["resultats"])}
    copie["resume"] = resumer(copie["resultats"], [v["nom"] for v in copie["variantes"]])
    return copie
