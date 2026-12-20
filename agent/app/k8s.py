"""Étapes 4.2 et 4.5 — lire le contexte d'un pod, et appliquer une action de la liste blanche."""
import datetime as dt
import re

from kubernetes import client, config as kconfig

from . import config


def connecter() -> None:
    try:
        kconfig.load_incluster_config()
    except kconfig.ConfigException:
        kconfig.load_kube_config()


def _core() -> client.CoreV1Api:
    return client.CoreV1Api()


def _apps() -> client.AppsV1Api:
    return client.AppsV1Api()


# ---------------------------------------------------------------- contexte

def deployment_du_pod(namespace: str, pod) -> str | None:
    """Pod → ReplicaSet → Deployment (par les ownerReferences)."""
    for ref in pod.metadata.owner_references or []:
        if ref.kind == "ReplicaSet":
            rs = _apps().read_namespaced_replica_set(ref.name, namespace)
            for ref2 in rs.metadata.owner_references or []:
                if ref2.kind == "Deployment":
                    return ref2.name
    return None


def faits_du_pod(namespace: str, nom: str, lignes_logs: int = config.LIGNES_LOGS) -> dict:
    """Faits observés par le code (jamais inventés par le LLM)."""
    pod = _core().read_namespaced_pod(nom, namespace)
    conteneurs = []
    for st in pod.status.container_statuses or []:
        c = {"nom": st.name, "image": st.image, "pret": st.ready, "redemarrages": st.restart_count}
        if st.state and st.state.waiting:
            c["en_attente"] = {"raison": st.state.waiting.reason, "message": (st.state.waiting.message or "")[:300]}
        if st.last_state and st.last_state.terminated:
            t = st.last_state.terminated
            c["dernier_arret"] = {"raison": t.reason, "code_sortie": t.exit_code}
        conteneurs.append(c)
    limites = {
        c.name: (c.resources.limits or {}) if c.resources else {}
        for c in pod.spec.containers
    }
    evenements = _core().list_namespaced_event(namespace, field_selector=f"involvedObject.name={nom}")
    evts = [
        f"{e.type} {e.reason}: {(e.message or '')[:200]}"
        for e in sorted(evenements.items, key=lambda e: e.last_timestamp or e.event_time or dt.datetime.min.replace(tzinfo=dt.timezone.utc))[-8:]
    ]
    logs = ""
    for prec in (True, False):  # logs du conteneur précédent (celui qui a planté) d'abord
        try:
            logs = _core().read_namespaced_pod_log(nom, namespace, previous=prec, tail_lines=lignes_logs)
            if logs:
                break
        except client.ApiException:
            continue
    return {
        "namespace": namespace,
        "pod": nom,
        "phase": pod.status.phase,
        "deployment": deployment_du_pod(namespace, pod),
        "conteneurs": conteneurs,
        "limites": limites,
        "evenements": evts,
        "logs": logs[-3000:],
    }


def images_precedentes(namespace: str, deployment: str) -> dict | None:
    """Images de la révision précédente du Deployment (pour un retour arrière)."""
    dep = _apps().read_namespaced_deployment(deployment, namespace)
    sel = ",".join(f"{k}={v}" for k, v in (dep.spec.selector.match_labels or {}).items())
    rss = [
        rs for rs in _apps().list_namespaced_replica_set(namespace, label_selector=sel).items
        if any(r.kind == "Deployment" and r.name == deployment for r in rs.metadata.owner_references or [])
    ]
    rss.sort(key=lambda rs: int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", 0)))
    if len(rss) < 2:
        return None
    return {c.name: c.image for c in rss[-2].spec.template.spec.containers}


# ---------------------------------------------------------------- actions

ACTIONS = ("redemarrer", "revenir_version_precedente", "augmenter_memoire", "ajuster_replicas", "aucune")


class ActionRefusee(Exception):
    pass


def verifier_namespace(namespace: str) -> None:
    if namespace in config.NAMESPACES_INTERDITS:
        raise ActionRefusee(f"namespace {namespace} protégé")
    autorises = config.reglages()["namespaces_autorises"]
    if autorises and namespace not in autorises:
        raise ActionRefusee(f"namespace {namespace} hors du périmètre de l'agent")


def _memoire_mi(valeur: str) -> int:
    m = re.fullmatch(r"(\d+)(Mi|Gi)", str(valeur).strip())
    if not m:
        raise ActionRefusee(f"mémoire invalide : {valeur!r} (attendu : 256Mi, 1Gi…)")
    return int(m.group(1)) * (1024 if m.group(2) == "Gi" else 1)


def valider(action: str, parametres: dict, faits: dict) -> dict:
    """Vérifie l'action proposée par le LLM. Retourne les paramètres nettoyés ou lève ActionRefusee."""
    r = config.reglages()
    if action not in ACTIONS:
        raise ActionRefusee(f"action inconnue : {action}")
    if action == "aucune":
        return {}
    if not faits.get("deployment"):
        raise ActionRefusee("le pod n'appartient pas à un Deployment")
    verifier_namespace(faits["namespace"])
    if action == "augmenter_memoire":
        mi = _memoire_mi(parametres.get("memoire", ""))
        if mi > r["memoire_max_mi"]:
            raise ActionRefusee(f"{mi}Mi dépasse le maximum autorisé ({r['memoire_max_mi']}Mi)")
        conteneur = parametres.get("conteneur") or faits["conteneurs"][0]["nom"]
        if conteneur not in faits["limites"]:
            raise ActionRefusee(f"conteneur inconnu : {conteneur}")
        return {"memoire": f"{mi}Mi", "conteneur": conteneur}
    if action == "ajuster_replicas":
        n = int(parametres.get("replicas", -1))
        if not 1 <= n <= r["replicas_max"]:
            raise ActionRefusee(f"replicas doit être entre 1 et {r['replicas_max']}")
        return {"replicas": n}
    if action == "revenir_version_precedente":
        images = images_precedentes(faits["namespace"], faits["deployment"])
        if not images:
            raise ActionRefusee("aucune révision précédente")
        return {"images": images}
    return {}


def appliquer(action: str, parametres: dict, namespace: str, deployment: str) -> str:
    """Applique une action DÉJÀ validée. Retourne une phrase décrivant ce qui a été fait."""
    verifier_namespace(namespace)
    apps = _apps()
    if action == "redemarrer":
        maintenant = dt.datetime.now(dt.timezone.utc).isoformat()
        apps.patch_namespaced_deployment(deployment, namespace, {"spec": {"template": {"metadata": {
            "annotations": {"kubectl.kubernetes.io/restartedAt": maintenant}}}}})
        return f"Deployment {namespace}/{deployment} redémarré"
    if action == "revenir_version_precedente":
        conteneurs = [{"name": n, "image": i} for n, i in parametres["images"].items()]
        apps.patch_namespaced_deployment(deployment, namespace, {"spec": {"template": {"spec": {"containers": conteneurs}}}})
        return f"Deployment {namespace}/{deployment} remis sur " + ", ".join(parametres["images"].values())
    if action == "augmenter_memoire":
        conteneurs = [{"name": parametres["conteneur"], "resources": {"limits": {"memory": parametres["memoire"]}}}]
        apps.patch_namespaced_deployment(deployment, namespace, {"spec": {"template": {"spec": {"containers": conteneurs}}}})
        return f"Limite mémoire de {parametres['conteneur']} portée à {parametres['memoire']}"
    if action == "ajuster_replicas":
        apps.patch_namespaced_deployment_scale(deployment, namespace, {"spec": {"replicas": parametres["replicas"]}})
        return f"Deployment {namespace}/{deployment} passé à {parametres['replicas']} réplicas"
    raise ActionRefusee(f"rien à appliquer pour {action}")
