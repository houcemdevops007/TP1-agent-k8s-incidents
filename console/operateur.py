"""Opérateur de l'agent IA (kopf) : deux ressources personnalisées.

RegleAlerte         → une PrometheusRule dans le namespace monitoring (vérifiée avant application)
ConfigurationAgent  → la ConfigMap agent-ia-reglages, lue à chaud par l'agent
"""
import datetime as dt
import json

import kopf
import kubernetes
from kubernetes.dynamic import DynamicClient

from console import regles

GROUPE, VERSION = regles.GROUPE, "v1"
GESTIONNAIRE = "agent-ia-operateur"


def _dyn() -> DynamicClient:
    return DynamicClient(kubernetes.client.ApiClient())


def _maintenant() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@kopf.on.startup()
def demarrage(settings: kopf.OperatorSettings, **_):
    try:
        kubernetes.config.load_incluster_config()
    except kubernetes.config.ConfigException:
        kubernetes.config.load_kube_config()
    settings.persistence.finalizer = f"{GROUPE}/finalizer"
    settings.posting.level = 20  # événements Kubernetes à partir du niveau INFO


# ---------------------------------------------------------------- RegleAlerte

def _supprimer_prometheusrule(namespace: str, nom: str) -> None:
    api = _dyn().resources.get(api_version="monitoring.coreos.com/v1", kind="PrometheusRule")
    try:
        api.delete(name=regles.nom_prometheusrule(namespace, nom), namespace=regles.NAMESPACE_REGLES)
    except kubernetes.client.ApiException as e:
        if e.status != 404:
            raise


@kopf.on.create(GROUPE, VERSION, "reglealertes")
@kopf.on.update(GROUPE, VERSION, "reglealertes")
@kopf.on.resume(GROUPE, VERSION, "reglealertes")
def reconcilier_regle(spec, name, namespace, patch, logger, **_):
    if not spec.get("actif", True):
        _supprimer_prometheusrule(namespace, name)
        patch.status.update({"etat": "Desactivee", "message": "règle retirée de Prometheus", "maj": _maintenant()})
        return
    test = regles.tester_promql(spec["expression"])
    if not test["ok"] and "injoignable" not in test["erreur"]:
        # requête invalide : on n'envoie rien à Prometheus (une règle cassée bloquerait tout son groupe)
        # pas d'exception : on écrit l'erreur dans le status et on attend que l'utilisateur corrige la ressource
        patch.status.update({"etat": "Erreur", "message": test["erreur"], "maj": _maintenant()})
        logger.warning("RegleAlerte %s/%s refusée : %s", namespace, name, test["erreur"])
        return
    corps = regles.prometheusrule(namespace, name, dict(spec))
    api = _dyn().resources.get(api_version="monitoring.coreos.com/v1", kind="PrometheusRule")
    _dyn().server_side_apply(api, body=corps, namespace=regles.NAMESPACE_REGLES,
                             field_manager=GESTIONNAIRE, force_conflicts=True)
    message = (f"{test['series']} série(s) correspondent en ce moment" if test["ok"]
               else "appliquée sans vérification (Prometheus injoignable)")
    patch.status.update({"etat": "Appliquee", "message": message, "alerte": regles.nom_alerte(name),
                         "prometheusRule": corps["metadata"]["name"], "maj": _maintenant()})
    logger.info("RegleAlerte %s/%s appliquée", namespace, name)


@kopf.on.delete(GROUPE, VERSION, "reglealertes")
def supprimer_regle(name, namespace, logger, **_):
    _supprimer_prometheusrule(namespace, name)
    logger.info("RegleAlerte %s/%s retirée", namespace, name)


# ---------------------------------------------------------------- ConfigurationAgent

def reglages_depuis_spec(spec: dict) -> dict:
    """Spec de la CR (camelCase, convention Kubernetes) → réglages de l'agent (snake_case)."""
    correspondance = {"modele": "modele", "temperature": "temperature", "consignes": "consignes",
                      "lignesLogs": "lignes_logs", "memoireMaxMi": "memoire_max_mi",
                      "replicasMax": "replicas_max", "namespacesAutorises": "namespaces_autorises"}
    return {cible: spec[cle] for cle, cible in correspondance.items() if cle in spec}


@kopf.on.create(GROUPE, VERSION, "configurationagents")
@kopf.on.update(GROUPE, VERSION, "configurationagents")
@kopf.on.resume(GROUPE, VERSION, "configurationagents")
def reconcilier_configuration(spec, name, namespace, patch, logger, **_):
    if name != "agent":
        patch.status.update({"etat": "Ignoree", "message": "seule la ConfigurationAgent nommée « agent » est prise en compte"})
        return
    reglages = reglages_depuis_spec(dict(spec))
    configmap = {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "agent-ia-reglages", "namespace": namespace,
                     "labels": {"app.kubernetes.io/managed-by": GESTIONNAIRE}},
        "data": {"reglages.json": json.dumps(reglages, ensure_ascii=False, indent=2)},
    }
    api = _dyn().resources.get(api_version="v1", kind="ConfigMap")
    _dyn().server_side_apply(api, body=configmap, namespace=namespace,
                             field_manager=GESTIONNAIRE, force_conflicts=True)
    patch.status.update({"etat": "Appliquee", "maj": _maintenant(),
                         "message": "ConfigMap agent-ia-reglages à jour ; l'agent la lit en moins de 2 minutes"})
    logger.info("réglages de l'agent mis à jour : %s", ", ".join(sorted(reglages)))
