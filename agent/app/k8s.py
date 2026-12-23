"""Étapes 4.2 et 4.5 — lire le contexte d'un pod, et appliquer une action de la liste blanche."""
import datetime as dt
import json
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


A_SAVOIR = {
    "Deployment": "L'alerte porte sur le Deployment. Un quota ou une configuration ne se corrige par aucune action : choisis alors « aucune ».",
    "": "Aucune action automatique n'existe pour ce type d'objet : action = « aucune », et la correction exacte dans commande_manuelle.",
}


def faits_d_un_objet(objet: str, namespace: str, nom: str) -> dict:
    """Alerte sans pod (Service, nœud, volume, tâche…) : ses événements. Le reste, c'est l'enquête MCP (TP2) qui le cherche."""
    selecteur = f"involvedObject.kind={objet},involvedObject.name={nom}"
    try:
        liste = (_core().list_namespaced_event(namespace, field_selector=selecteur) if namespace
                 else _core().list_event_for_all_namespaces(field_selector=selecteur)).items
        evts = [f"{e.type} {e.reason}: {(e.message or '')[:200]}" for e in liste[-8:]]
    except client.ApiException:
        evts = []
    return {"objet": objet, "namespace": namespace, "nom": nom, "deployment": nom if objet == "Deployment" else None,
            "conteneurs": [], "limites": {}, "evenements": evts, "logs": "", "a_savoir": A_SAVOIR.get(objet, A_SAVOIR[""])}


def revisions(namespace: str, deployment: str) -> list[dict]:
    """Révisions gardées par Kubernetes, de la plus ancienne à l'actuelle (comme kubectl rollout history)."""
    dep = _apps().read_namespaced_deployment(deployment, namespace)
    sel = ",".join(f"{k}={v}" for k, v in (dep.spec.selector.match_labels or {}).items())
    rss = [
        rs for rs in _apps().list_namespaced_replica_set(namespace, label_selector=sel).items
        if any(r.kind == "Deployment" and r.name == deployment for r in rs.metadata.owner_references or [])
    ]
    revs = [{"revision": int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", 0)),
             "images": {c.name: c.image for c in rs.spec.template.spec.containers}} for rs in rss]
    return sorted(revs, key=lambda r: r["revision"])


def images_precedentes(namespace: str, deployment: str) -> dict | None:
    """Images de la révision juste avant l'actuelle (outil d'écriture du serveur MCP, TP2)."""
    revs = revisions(namespace, deployment)
    return revs[-2]["images"] if len(revs) > 1 else None


def verifier_version(parametres: dict, revs: list[dict]) -> dict:
    """La version est choisie par le MODÈLE ; le code vérifie seulement qu'elle a déjà tourné dans ce Deployment."""
    images = parametres.get("images") or parametres.get("image") or {}
    voulues = {str(i).strip() for i in (images.values() if isinstance(images, dict) else images if isinstance(images, list) else [images])}
    if not voulues:
        raise ActionRefusee("le modèle propose un retour arrière sans dire vers quelle version")
    *anciennes, actuelle = revs or [{"images": {}}]
    for rev in reversed(anciennes):
        if voulues <= set(rev["images"].values()) and rev["images"] != actuelle["images"]:
            return rev["images"]
    connues = sorted({i for r in anciennes for i in r["images"].values()})
    raise ActionRefusee(f"version {', '.join(sorted(voulues))} absente de l'historique du Deployment (connues : {', '.join(connues) or 'aucune'})")


def verifier_lecture(images: dict, vus: dict) -> None:
    """Vraie ou pas, une version que le modèle n'a lue nulle part est une supposition : refusée."""
    lu = json.dumps(vus, ensure_ascii=False, default=str)
    devinees = [i for i in images.values() if i not in lu]
    if devinees:
        raise ActionRefusee(f"version {', '.join(devinees)} donnée par le modèle sans l'avoir lue dans ses faits")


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
        raise ActionRefusee(f"pas d'action automatique sur un objet {faits['objet']}" if faits.get("objet")
                            else "le pod n'appartient pas à un Deployment")
    verifier_namespace(faits["namespace"])
    if action == "augmenter_memoire":
        mi = _memoire_mi(parametres.get("memoire", ""))
        if mi > r["memoire_max_mi"]:
            raise ActionRefusee(f"{mi}Mi dépasse le maximum autorisé ({r['memoire_max_mi']}Mi)")
        conteneur = parametres.get("conteneur") or (faits["conteneurs"] or [{}])[0].get("nom")
        if conteneur not in faits["limites"]:
            raise ActionRefusee(f"conteneur inconnu : {conteneur}")
        actuelle = (faits["limites"][conteneur] or {}).get("memory", "")
        if re.fullmatch(r"\d+(Mi|Gi)", actuelle) and mi <= _memoire_mi(actuelle):
            raise ActionRefusee(f"{mi}Mi n'augmente pas la limite actuelle ({actuelle})")
        return {"memoire": f"{mi}Mi", "conteneur": conteneur}
    if action == "ajuster_replicas":
        n = int(parametres.get("replicas", -1))
        if not 1 <= n <= r["replicas_max"]:
            raise ActionRefusee(f"replicas doit être entre 1 et {r['replicas_max']}")
        return {"replicas": n}
    if action == "revenir_version_precedente":
        revs = faits.get("revisions") or revisions(faits["namespace"], faits["deployment"])
        return {"images": verifier_version(parametres, revs)}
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
