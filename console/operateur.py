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
    """Spec de la CR (camelCase, convention Kubernetes) → réglages de l'agent (snake_case).
    Les secrets (clé d'API, mot de passe SMTP) ne passent jamais par ici : ils sont dans le Secret agent-ia-secrets."""
    correspondance = {"modele": "modele", "temperature": "temperature", "consignes": "consignes",
                      "lignesLogs": "lignes_logs", "memoireMaxMi": "memoire_max_mi",
                      "replicasMax": "replicas_max", "namespacesAutorises": "namespaces_autorises"}
    r = {cible: spec[cle] for cle, cible in correspondance.items() if cle in spec}
    llm = spec.get("llm") or {}
    r.update({cible: llm[cle] for cle, cible in (("api", "llm_api"), ("url", "llm_url")) if llm.get(cle)})
    mcp = spec.get("mcp") or {}
    r.update({cible: mcp[cle] for cle, cible in (("actif", "mcp_actif"), ("tours", "mcp_tours")) if cle in mcp})
    rag = spec.get("rag") or {}
    r.update({cible: rag[cle] for cle, cible in (("actif", "rag_actif"), ("nombre", "rag_nombre")) if cle in rag})
    smtp = spec.get("smtp") or {}
    for cle, cible in (("hote", "smtp_hote"), ("port", "smtp_port"), ("tls", "smtp_tls"),
                       ("utilisateur", "smtp_utilisateur"), ("expediteur", "mail_expediteur"),
                       ("destinataire", "mail_destinataire")):
        if cle in smtp:
            r[cible] = smtp[cle]
    return r


# ---------------------------------------------------------------- historique des versions de la configuration

HISTORIQUE = "agent-ia-historique"
VERSIONS_GARDEES = 30


def ajouter_version(versions: list, spec: dict, date: str, par: str = "") -> list:
    """Ajoute la spec si elle diffère de la dernière version. Garde les 30 dernières."""
    if versions and versions[-1]["spec"] == spec:
        return versions
    numero = versions[-1]["version"] + 1 if versions else 1
    return (versions + [{"version": numero, "date": date, "par": par, "spec": spec}])[-VERSIONS_GARDEES:]


def lire_historique(namespace: str) -> list:
    try:
        cm = kubernetes.client.CoreV1Api().read_namespaced_config_map(HISTORIQUE, namespace)
        return json.loads((cm.data or {}).get("versions.json", "[]"))
    except (kubernetes.client.ApiException, ValueError):
        return []


def _ecrire_historique(namespace: str, versions: list) -> None:
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": HISTORIQUE, "namespace": namespace,
                       "labels": {"app.kubernetes.io/managed-by": GESTIONNAIRE}},
          "data": {"versions.json": json.dumps(versions, ensure_ascii=False)}}
    api = _dyn().resources.get(api_version="v1", kind="ConfigMap")
    _dyn().server_side_apply(api, body=cm, namespace=namespace, field_manager=GESTIONNAIRE, force_conflicts=True)


@kopf.on.create(GROUPE, VERSION, "configurationagents")
@kopf.on.update(GROUPE, VERSION, "configurationagents")
@kopf.on.resume(GROUPE, VERSION, "configurationagents")
def reconcilier_configuration(spec, name, namespace, patch, logger, meta=None, **_):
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
    # historique : chaque version distincte est gardée (page « Agent et prompt » de la console : écart, retour arrière)
    par = ((meta or {}).get("annotations") or {}).get(f"{GROUPE}/modifie-par", "")
    avant = lire_historique(namespace)
    apres = ajouter_version(avant, dict(spec), _maintenant(), par)
    if apres is not avant:
        _ecrire_historique(namespace, apres)
    patch.status.update({"etat": "Appliquee", "maj": _maintenant(), "version": apres[-1]["version"],
                         "message": "ConfigMap agent-ia-reglages à jour ; l'agent la lit en moins de 2 minutes"})
    logger.info("réglages de l'agent mis à jour : %s", ", ".join(sorted(reglages)))
