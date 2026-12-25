"""Étapes 4.2 et 4.5 — lire le contexte d'un pod, et appliquer une action de la liste blanche."""
import datetime as dt
import difflib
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
    "Service": "Une seule action existe pour un Service : corriger_selecteur, si son sélecteur ne correspond aux labels d'aucun pod. "
               "Toute autre cause : action = « aucune », et la correction exacte dans commande_manuelle.",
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


def verifier_lecture(valeurs: dict, vus: dict, quoi: str = "version") -> None:
    """Vraie ou pas, une valeur que le modèle n'a lue nulle part est une supposition : refusée."""
    lu = json.dumps(vus, ensure_ascii=False, default=str)
    devinees = [v for v in valeurs.values() if v not in lu]
    if devinees:
        raise ActionRefusee(f"{quoi} {', '.join(devinees)} donnée par le modèle sans l'avoir lue dans ses faits")


# ---------------------------------------------------------------- actions

ACTIONS = ("redemarrer", "revenir_version_precedente", "augmenter_memoire", "ajuster_replicas", "corriger_selecteur", "aucune")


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


def _selecteur(valeur) -> dict:
    """{"app": "boutique"}, ou le texte « app=boutique » que certains modèles écrivent."""
    if isinstance(valeur, str):
        valeur = dict(re.findall(r"([\w./-]+)\s*[=:]\s*([\w.-]+)", valeur))
    if not isinstance(valeur, dict) or not valeur or not all(isinstance(v, str) and re.fullmatch(r"[\w.-]{1,63}", v) for v in valeur.values()):
        raise ActionRefusee("le modèle propose de corriger le sélecteur sans donner sa nouvelle valeur")
    return valeur


def verifier_selecteur(parametres: dict, faits: dict) -> dict:
    """La valeur est choisie par le MODÈLE ; le code vérifie que c'est bien une faute de frappe, et que des pods prêts attendent derrière."""
    if faits.get("objet") != "Service":
        raise ActionRefusee("corriger_selecteur ne s'applique qu'à un Service")
    ns, nom = faits["namespace"], faits["nom"]
    verifier_namespace(ns)
    voulu = _selecteur(parametres.get("selecteur"))
    try:
        actuel = _core().read_namespaced_service(nom, ns).spec.selector or {}
    except client.ApiException as e:
        if e.status == 403:
            raise ActionRefusee(f"l'agent n'a pas le droit de lire les Services de {ns} : kubectl apply -f manifests/09-agent-services.yaml")
        raise ActionRefusee(f"Service {ns}/{nom} illisible : {e.status} {e.reason}")
    if set(voulu) != set(actuel):
        raise ActionRefusee(f"le sélecteur actuel utilise {', '.join(actuel) or 'aucun label'} : l'agent ne change que les valeurs, jamais les clés")
    if voulu == actuel:
        raise ActionRefusee("ce sélecteur est déjà celui du Service")
    pods = _core().list_namespaced_pod(ns).items
    vise = lambda sel: [p for p in pods if all((p.metadata.labels or {}).get(k) == v for k, v in sel.items())]
    if vise(actuel):
        raise ActionRefusee("le sélecteur actuel trouve déjà des pods : la panne vient d'ailleurs")
    prets = [p for p in vise(voulu) if any(c.type == "Ready" and c.status == "True" for c in p.status.conditions or [])]
    if not prets:
        raise ActionRefusee(f"aucun pod prêt ne porte {', '.join(f'{k}={v}' for k, v in voulu.items())}")
    for k, v in voulu.items():       # « boutiqe » → « boutique » : oui. « boutique » → « paiement » : c'est une autre application
        if v != actuel[k] and v != nom and difflib.SequenceMatcher(None, v, actuel[k]).ratio() < 0.75:
            raise ActionRefusee(f"{actuel[k]} → {v} n'est pas une faute de frappe : le Service viserait une autre application")
    return {"selecteur": voulu}


def valider(action: str, parametres: dict, faits: dict) -> dict:
    """Vérifie l'action proposée par le LLM. Retourne les paramètres nettoyés ou lève ActionRefusee."""
    r = config.reglages()
    if action not in ACTIONS:
        raise ActionRefusee(f"action inconnue : {action}")
    if action == "aucune":
        return {}
    if action == "corriger_selecteur":
        return verifier_selecteur(parametres, faits)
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


def change_depuis(namespace: str, deployment: str, faits: dict) -> str:
    """Entre le diagnostic et le clic, quelqu'un a-t-il touché au Deployment ? Renvoie ce qui a changé, ou une chaîne vide (TP7)."""
    dep = _apps().read_namespaced_deployment(deployment, namespace)
    avant = {n: (l or {}).get("memory") for n, l in (faits.get("limites") or {}).items()}
    for c in dep.spec.template.spec.containers:
        maintenant = ((c.resources.limits or {}) if c.resources else {}).get("memory")
        if c.name in avant and maintenant != avant[c.name]:
            return f"mémoire de {c.name} : {avant[c.name] or 'sans limite'} → {maintenant or 'sans limite'}"
    revs = faits.get("revisions") or []
    images = {c.name: c.image for c in dep.spec.template.spec.containers}
    if revs and images != revs[-1]["images"]:
        return f"image : {', '.join(revs[-1]['images'].values())} → {', '.join(images.values())}"
    return ""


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
    if action == "corriger_selecteur":         # ici, « deployment » est le nom du Service ; entre l'email et le clic, il a pu changer
        voulu = verifier_selecteur(parametres, {"objet": "Service", "namespace": namespace, "nom": deployment})["selecteur"]
        _core().patch_namespaced_service(deployment, namespace, {"spec": {"selector": voulu}})
        return f"Service {namespace}/{deployment} relié aux pods " + ", ".join(f"{k}={v}" for k, v in voulu.items())
    raise ActionRefusee(f"rien à appliquer pour {action}")
