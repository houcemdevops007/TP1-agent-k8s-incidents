"""Traduction d'une RegleAlerte (notre CRD) en PrometheusRule, et vérification PromQL.

Partagé par l'opérateur (qui applique) et la console (qui teste avant de créer).
"""
import os
import re
import time

import httpx

PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://monitoring-kube-prometheus-prometheus.monitoring.svc:9090")
NAMESPACE_REGLES = os.environ.get("NAMESPACE_REGLES", "monitoring")
GROUPE = "agent-ia.efi-academy.com"


def nom_alerte(nom_cr: str) -> str:
    """deployment-indisponible → DeploymentIndisponible (convention des noms d'alertes)."""
    return "".join(m.capitalize() for m in re.split(r"[-.]", nom_cr) if m)


def nom_prometheusrule(namespace: str, nom_cr: str) -> str:
    return f"agent-ia-{namespace}-{nom_cr}"[:253]


def prometheusrule(namespace: str, nom_cr: str, spec: dict) -> dict:
    """Le manifeste PrometheusRule correspondant à une RegleAlerte."""
    return {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {
            "name": nom_prometheusrule(namespace, nom_cr),
            "namespace": NAMESPACE_REGLES,
            "labels": {"app.kubernetes.io/managed-by": "agent-ia-operateur",
                       f"{GROUPE}/regle": nom_cr},
        },
        "spec": {"groups": [{
            "name": f"agent-ia.{nom_cr}",
            "rules": [{
                "alert": nom_alerte(nom_cr),
                "expr": spec["expression"],
                "for": spec.get("duree", "1m"),
                "labels": {"severity": spec.get("severite", "warning"), "source": "tp-agent", "geree_par": "console"},
                "annotations": {"summary": spec.get("resume") or nom_alerte(nom_cr),
                                "description": spec.get("description", "")},
            }],
        }]},
    }


def tester_promql(expression: str, timeout: float = 10) -> dict:
    """Exécute la requête dans Prometheus. Retourne {ok, series, exemples} ou {ok: False, erreur}."""
    try:
        r = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": expression}, timeout=timeout)
    except httpx.HTTPError as e:
        return {"ok": False, "erreur": f"Prometheus injoignable : {e}"}
    corps = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or corps.get("status") != "success":
        return {"ok": False, "erreur": corps.get("error") or f"HTTP {r.status_code}"}
    resultat = corps["data"]["result"]
    if corps["data"]["resultType"] not in ("vector",):
        return {"ok": False, "erreur": f"une règle d'alerte doit renvoyer un vecteur, pas « {corps['data']['resultType']} »"}
    return {"ok": True, "series": len(resultat), "exemples": [s["metric"] for s in resultat[:5]]}


def _secondes(duree: str) -> int:
    m = re.fullmatch(r"(\d+)([smh])", duree.strip())
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)] if m else 60


def apercu_promql(expression: str, duree: str = "1m", minutes: int = 60, pas: int = 30, timeout: float = 15) -> dict:
    """Rejoue la requête sur la dernière heure : nombre de séries à chaque instant, et quand l'alerte
    se serait déclenchée (série présente sans interruption pendant au moins « duree »)."""
    fin = time.time()
    try:
        r = httpx.get(f"{PROMETHEUS_URL}/api/v1/query_range", timeout=timeout,
                      params={"query": expression, "start": fin - minutes * 60, "end": fin, "step": pas})
    except httpx.HTTPError as e:
        return {"ok": False, "erreur": f"Prometheus injoignable : {e}"}
    corps = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or corps.get("status") != "success":
        return {"ok": False, "erreur": corps.get("error") or f"HTTP {r.status_code}"}
    attente = _secondes(duree)
    instants = [fin - minutes * 60 + k * pas for k in range(minutes * 60 // pas + 1)]
    compte = {round(t): 0 for t in instants}
    declenchements = []
    for serie in corps["data"]["result"]:
        temps = [float(t) for t, _ in serie["values"]]
        for t in temps:
            cle = min(compte, key=lambda c: abs(c - t))
            compte[cle] += 1
        # découpe en périodes continues (écart d'un pas au plus), puis applique « for »
        debut = precedent = None
        for t in temps + [None]:
            if t is not None and precedent is not None and t - precedent <= pas * 1.5:
                precedent = t
                continue
            if debut is not None and precedent - debut >= attente:
                etiquettes = serie["metric"]
                declenchements.append({"serie": {k: etiquettes[k] for k in ("namespace", "pod", "deployment", "container")
                                                  if k in etiquettes} or etiquettes,
                                       "declenche_a": debut + attente, "jusqu_a": precedent})
            debut = precedent = t
    return {"ok": True, "points": [[t, n] for t, n in sorted(compte.items())], "series": len(corps["data"]["result"]),
            "declenchements": declenchements, "attente_s": attente, "pas_s": pas}
