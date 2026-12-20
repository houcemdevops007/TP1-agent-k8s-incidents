"""Traduction d'une RegleAlerte (notre CRD) en PrometheusRule, et vérification PromQL.

Partagé par l'opérateur (qui applique) et la console (qui teste avant de créer).
"""
import os
import re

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
