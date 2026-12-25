"""Les pannes du TP2 : celles qui ne se voient pas dans un pod. Mêmes objets que manifests/scenarios/ du dépôt TP2.

Les droits sont dans manifests/08-console-pannes.yaml. Le volume plein reste manuel : il faut créer un disque sur le nœud,
et le droit de créer un PersistentVolume permettrait de lire n'importe quel dossier d'un nœud.
"""
import base64
import datetime
import json
import os
import time

import kubernetes

NS = os.environ.get("PANNES_NAMESPACE", "demo")
NS_QUOTA = "demo-quota"
SONDE = "blackbox.monitoring.svc:9115"
RELEASE = os.environ.get("RELEASE_PROMETHEUS", "monitoring")

PANNES = {
    "service": {"titre": "Service mal relié", "alerte": "ServiceInjoignable", "deployment": "service/boutique", "tp": "TP2", "avant": "sonde blackbox du TP2",
                "explication": "Une lettre oubliée dans le sélecteur : les pods vont bien, le site ne répond plus. Attendu : corriger le sélecteur, à la main."},
    "pvc": {"titre": "Volume introuvable (PVC)", "alerte": "PodNonPlanifiable", "deployment": "pvc/archives-donnees", "tp": "TP2", "avant": "alerte à déclarer dans « Règles et silences »",
            "explication": "Le PVC demande une StorageClass qui n'existe pas : le pod reste Pending, sans aucun log. Attendu : « aucune », avec la classe à corriger."},
    "quota": {"titre": "Quota atteint", "alerte": "DeploiementBloque", "deployment": f"{NS_QUOTA}/catalogue", "tp": "TP2",
              "explication": "4 pods demandés, le quota n'en permet que 2. Aucun pod n'est en erreur : il en manque. Attendu : citer le quota limite-equipe."},
    "tache": {"titre": "Sauvegarde en échec", "alerte": "CronJobEnEchec", "deployment": "cronjob/sauvegarde", "tp": "TP2",
              "explication": "Une tâche planifiée échoue toutes les 2 minutes : la variable BUCKET manque. Attendu : lire le code de sortie et les logs."},
    "noeud": {"titre": "Nœud qui ne répond plus", "alerte": "NoeudNonPret", "deployment": "node/noeud-fantome", "tp": "TP2",
              "explication": "Un nœud déclaré sans machine derrière : NotReady en une minute. Sans risque, aucun pod n'y est placé."},
    "certificat": {"titre": "Certificat bientôt expiré", "alerte": "CertificatBientotExpire", "deployment": "service/vitrine", "tp": "TP2", "avant": "sonde blackbox du TP2",
                   "explication": "Un site HTTPS dont le certificat expire dans 5 jours. « Réparer » le renouvelle pour un an."},
    "volume": {"titre": "Volume presque plein", "alerte": "VolumePresquePlein", "deployment": "pvc/journaux", "tp": "TP2",
               "explication": "Un volume de 100 Mo rempli à 92 %. À lancer à la main : il faut d'abord créer un petit disque sur le nœud.",
               "manuel": "# sur le nœud\nsudo mkdir -p /mnt/tp-volume && sudo mount -t tmpfs -o size=100m tmpfs /mnt/tp-volume\n"
                         "# sur le master, dossier TP2 ; NOEUD = le nœud où vous avez créé le disque\nNOEUD=nom-du-noeud\n"
                         "sed \"s/NOM_DU_NOEUD/$NOEUD/\" manifests/scenarios/13-volume.yaml | kubectl apply -f -\n"
                         "# réparer\nkubectl -n demo exec deploy/journaux -- sh -c ': > /journaux/app.log'"},
}

CHEMINS = {"Deployment": "/apis/apps/v1/namespaces/{ns}/deployments", "Service": "/api/v1/namespaces/{ns}/services", "ConfigMap": "/api/v1/namespaces/{ns}/configmaps",
           "Secret": "/api/v1/namespaces/{ns}/secrets", "PersistentVolumeClaim": "/api/v1/namespaces/{ns}/persistentvolumeclaims", "ResourceQuota": "/api/v1/namespaces/{ns}/resourcequotas",
           "CronJob": "/apis/batch/v1/namespaces/{ns}/cronjobs", "Probe": "/apis/monitoring.coreos.com/v1/namespaces/{ns}/probes", "Node": "/api/v1/nodes"}
API = {"Deployment": "apps/v1", "CronJob": "batch/v1", "Probe": "monitoring.coreos.com/v1"}


# ---------- API Kubernetes : une seule fonction pour tous les types d'objets
def _appel(methode: str, chemin: str, corps: dict | None = None, contenu: str = "application/json"):
    c = kubernetes.client.ApiClient()
    r = c.call_api(*c.param_serialize(methode, chemin, header_params={"Accept": "application/json", "Content-Type": contenu}, body=corps, auth_settings=["BearerToken"]),
                   _request_timeout=15)
    texte = r.read()
    if not 200 <= r.status < 300:
        raise kubernetes.client.ApiException(status=r.status, reason=r.reason)
    return json.loads(texte)


def _chemin(genre: str, ns: str, nom: str = "") -> str:
    return CHEMINS[genre].format(ns=ns) + (f"/{nom}" if nom else "")


def lire(genre: str, nom: str, ns: str = NS) -> dict | None:
    try:
        return _appel("GET", _chemin(genre, ns, nom))
    except kubernetes.client.ApiException as e:
        if e.status == 404:
            return None
        raise


def appliquer(objet: dict) -> None:
    """Crée l'objet, ou le remet dans l'état voulu s'il existe déjà."""
    m = objet["metadata"]
    try:
        _appel("POST", _chemin(objet["kind"], m.get("namespace", "")), objet)
    except kubernetes.client.ApiException as e:
        if e.status != 409:
            raise
        _appel("PATCH", _chemin(objet["kind"], m.get("namespace", ""), m["name"]), objet, "application/merge-patch+json")


def supprimer(genre: str, nom: str, ns: str = NS) -> None:
    try:
        _appel("DELETE", _chemin(genre, ns, nom), {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Background"})
    except kubernetes.client.ApiException as e:
        if e.status != 404:
            raise


# ---------- les objets
def _objet(genre: str, nom: str, ns: str | None = NS, **reste) -> dict:
    meta = {"name": nom, "labels": {"cree-par": "console-agent-ia", **reste.pop("labels", {})}}
    if ns:
        meta["namespace"] = ns
    return {"apiVersion": API.get(genre, "v1"), "kind": genre, "metadata": meta, **reste}


def _deployment(nom: str, conteneur: dict, replicas: int = 1, ns: str = NS, volumes: list | None = None, notes: dict | None = None) -> dict:
    conteneur = {"name": nom, "image": "nginx:1.27", "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}}, **conteneur}
    return _objet("Deployment", nom, ns, spec={"replicas": replicas, "selector": {"matchLabels": {"app": nom}}, "template": {
        # l'heure change à chaque clic : les pods sont recréés, et la panne se produit aussi la deuxième fois
        "metadata": {"labels": {"app": nom}, "annotations": {"tp/clic": str(int(time.time())), **(notes or {})}},
        "spec": {"containers": [conteneur], **({"volumes": volumes} if volumes else {})}}})


def _sonde(nom: str, url: str) -> dict:
    return _objet("Probe", nom, labels={"release": RELEASE}, spec={
        "jobName": "tp-services", "interval": "15s", "module": "http", "prober": {"url": SONDE},
        "targets": {"staticConfig": {"static": [url], "labels": {"namespace": NS, "service": nom}}}})


def _boutique(selecteur: str) -> list[dict]:
    return [_deployment("boutique", {"ports": [{"containerPort": 80}]}, 2),
            _objet("Service", "boutique", spec={"selector": {"app": selecteur}, "ports": [{"port": 80, "targetPort": 80}]}),
            _sonde("boutique", f"http://boutique.{NS}.svc/")]


def _archives() -> list[dict]:
    return [_objet("PersistentVolumeClaim", "archives-donnees", spec={"accessModes": ["ReadWriteOnce"], "storageClassName": "disque-rapide", "resources": {"requests": {"storage": "1Gi"}}}),
            _deployment("archives", {"image": "busybox:1.36", "command": ["sh", "-c", "echo pret; sleep 3600"], "volumeMounts": [{"name": "donnees", "mountPath": "/donnees"}]},
                        volumes=[{"name": "donnees", "persistentVolumeClaim": {"claimName": "archives-donnees"}}])]


def _catalogue(pods: str) -> list[dict]:
    return [_objet("ResourceQuota", "limite-equipe", NS_QUOTA, spec={"hard": {"pods": pods}}), _deployment("catalogue", {}, 4, NS_QUOTA)]


def _sauvegarde() -> list[dict]:
    script = ('echo "Sauvegarde de la base commandes"\n'
              'if [ -z "$BUCKET" ]; then echo "ERREUR: variable BUCKET absente, destination inconnue" >&2; exit 2; fi\n'
              'echo "Sauvegarde envoyée vers $BUCKET"')
    return [_objet("CronJob", "sauvegarde", spec={
        "schedule": "*/2 * * * *", "concurrencyPolicy": "Forbid", "failedJobsHistoryLimit": 1, "successfulJobsHistoryLimit": 1,
        "jobTemplate": {"spec": {"backoffLimit": 0, "template": {"spec": {"restartPolicy": "Never", "containers": [{
            "name": "sauvegarde", "image": "busybox:1.36", "command": ["sh", "-c"], "args": [script],
            "resources": {"requests": {"cpu": "10m", "memory": "8Mi"}, "limits": {"memory": "32Mi"}}}]}}}}})]


def _noeud() -> list[dict]:
    return [_objet("Node", "noeud-fantome", None, labels={"tp": "fantome"}, spec={"taints": [{"key": "tp/fantome", "effect": e} for e in ("NoSchedule", "NoExecute")]})]


def certificat(jours: int) -> tuple[bytes, bytes, datetime.datetime]:
    """Un certificat autosigné et sa clé."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    cle, nom = ec.generate_private_key(ec.SECP256R1()), f"vitrine.{NS}.svc"
    debut = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    fin, sujet = debut + datetime.timedelta(days=jours), x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, nom)])
    c = (x509.CertificateBuilder().subject_name(sujet).issuer_name(sujet).public_key(cle.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(debut - datetime.timedelta(minutes=5)).not_valid_after(fin)
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(nom)]), False).sign(cle, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    return c.public_bytes(pem), cle.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), fin


def _vitrine(jours: int) -> list[dict]:
    crt, cle, fin = certificat(jours)
    conf = "server {\n  listen 443 ssl;\n  ssl_certificate     /etc/tls/tls.crt;\n  ssl_certificate_key /etc/tls/tls.key;\n  location / { return 200 \"vitrine\\n\"; }\n}\n"
    return [_objet("Secret", "vitrine-tls", type="kubernetes.io/tls", data={"tls.crt": base64.b64encode(crt).decode(), "tls.key": base64.b64encode(cle).decode()}),
            _objet("ConfigMap", "vitrine", data={"default.conf": conf}),
            _deployment("vitrine", {"ports": [{"containerPort": 443}], "volumeMounts": [{"name": "conf", "mountPath": "/etc/nginx/conf.d"}, {"name": "tls", "mountPath": "/etc/tls", "readOnly": True}]},
                        volumes=[{"name": "conf", "configMap": {"name": "vitrine"}}, {"name": "tls", "secret": {"secretName": "vitrine-tls"}}], notes={"tp/expire-le": fin.isoformat()}),
            _objet("Service", "vitrine", spec={"selector": {"app": "vitrine"}, "ports": [{"name": "https", "port": 443, "targetPort": 443}]}),
            _sonde("vitrine", f"https://vitrine.{NS}.svc/")]


# ---------- état, casser, réparer
def _prets(d: dict) -> str:
    return f"{(d.get('status') or {}).get('readyReplicas') or 0}/{d['spec'].get('replicas') or 0} prêt(s)"


def _condition(o: dict, genre: str) -> dict:
    return next((c for c in (o.get("status") or {}).get("conditions") or [] if c["type"] == genre), {})


def etat(cle: str) -> dict:
    if cle == "service":
        s = lire("Service", "boutique")
        if s:
            app = (s["spec"].get("selector") or {}).get("app")
            return _r(app != "boutique", f"sélecteur app={app}, pods app=boutique")
    elif cle == "pvc":
        v = lire("PersistentVolumeClaim", "archives-donnees")
        if v:
            phase = (v.get("status") or {}).get("phase", "?")
            return _r(phase != "Bound", f"{phase}, classe {v['spec'].get('storageClassName')}")
    elif cle == "quota":
        d = lire("Deployment", "catalogue", NS_QUOTA)
        if d:
            return _r(_condition(d, "ReplicaFailure").get("status") == "True" or not _prets(d).startswith(f"{d['spec'].get('replicas') or 0}/"), _prets(d))
    elif cle == "tache":
        c = lire("CronJob", "sauvegarde")
        if c:
            env = c["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0].get("env") or []
            return _r(not any(x["name"] == "BUCKET" for x in env), "toutes les 2 minutes" + (", BUCKET définie" if env else ", BUCKET absente"))
    elif cle == "noeud":
        n = lire("Node", "noeud-fantome", "")
        if n:
            c = _condition(n, "Ready")
            return _r(c.get("status") != "True", "NotReady" + (f" : {c['reason']}" if c.get("reason") else "") if c.get("status") != "True" else "Ready")
    elif cle == "certificat":
        d = lire("Deployment", "vitrine")
        if d:
            fin = (d["spec"]["template"]["metadata"].get("annotations") or {}).get("tp/expire-le")
            if not fin:
                return {"etat": "installee", "detail": f"{_prets(d)}, créé par le script du TP2"}
            jours = round((datetime.datetime.fromisoformat(fin) - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 86400)
            return _r(jours < 14, f"{_prets(d)}, expire dans {jours} jour(s)")
    elif cle == "volume":
        d = lire("Deployment", "journaux")
        if d:
            return {"etat": "installee", "detail": f"{_prets(d)} ; le remplissage se lit dans l'alerte"}
    return {"etat": "absente", "detail": "pas encore installée"}


def _r(en_panne: bool, detail: str) -> dict:
    return {"etat": "en_panne" if en_panne else "saine", "detail": detail}


def casser(cle: str) -> str:
    if cle == "pvc":
        v = lire("PersistentVolumeClaim", "archives-donnees")
        if v and v["spec"].get("storageClassName") != "disque-rapide":
            return "archives-donnees existe déjà avec une autre classe : cliquez d'abord Réparer, puis Casser"      # la classe d'un PVC ne se change pas
    objets, message = {
        "service": lambda: (_boutique("boutiqe"), "boutique installée avec un mauvais sélecteur"),
        "pvc": lambda: (_archives(), "archives demande la classe disque-rapide, qui n'existe pas"),
        "quota": lambda: (_catalogue("2"), "catalogue demande 4 pods, le quota en permet 2"),
        "tache": lambda: (_sauvegarde(), "sauvegarde lancée toutes les 2 minutes, sans BUCKET"),
        "noeud": lambda: (_noeud(), "noeud-fantome déclaré : NotReady dans une minute"),
        "certificat": lambda: (_vitrine(5), "vitrine installée avec un certificat valable 5 jours"),
    }[cle]()
    for o in objets:
        appliquer(o)
    return message


def reparer(cle: str) -> str:
    if etat(cle)["etat"] == "absente":
        return "rien à réparer : cette panne n'est pas installée"
    if cle == "service":
        appliquer(_boutique("boutique")[1])
        return "sélecteur corrigé : app=boutique"
    if cle == "pvc":
        supprimer("Deployment", "archives")
        supprimer("PersistentVolumeClaim", "archives-donnees")
        return "archives et son PVC supprimés : l'alerte va se résoudre"
    if cle == "quota":
        for o in _catalogue("10"):          # de la marge : la mise à jour crée un pod de plus que les 4 voulus
            appliquer(o)
        return "quota porté à 10 pods, catalogue relancé"
    if cle == "tache":
        supprimer("CronJob", "sauvegarde")
        return "sauvegarde et ses exécutions supprimées : l'alerte va se résoudre"
    if cle == "noeud":
        supprimer("Node", "noeud-fantome", "")
        return "noeud-fantome supprimé"
    for o in _vitrine(365):
        appliquer(o)
    return "certificat renouvelé pour un an, vitrine relancée"
