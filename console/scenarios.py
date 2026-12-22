"""Faits types pour le bac à sable : les trois pannes du TP, figées."""

SCENARIOS = {
    "image": {
        "attendu": "revenir_version_precedente",          # action correcte, pour le banc de test
        "titre": "Image introuvable après une mise à jour",
        "alerte": {"nom": "PodImageIntrouvable", "summary": "demo/web-6c8d9 : impossible de télécharger l'image"},
        "faits": {
            "namespace": "demo", "pod": "web-6c8d9-q7xkz", "phase": "Pending", "deployment": "web",
            "conteneurs": [{"nom": "web", "image": "nginx:9.99-nexiste-pas", "pret": False, "redemarrages": 0,
                            "en_attente": {"raison": "ImagePullBackOff",
                                           "message": "Back-off pulling image \"nginx:9.99-nexiste-pas\""}}],
            "limites": {"web": {"memory": "64Mi"}},
            "revisions": [{"revision": 1, "images": {"web": "nginx:1.27"}},
                          {"revision": 2, "images": {"web": "nginx:9.99-nexiste-pas"}}],
            "evenements": ["Normal Scheduled: Successfully assigned demo/web-6c8d9-q7xkz",
                           "Warning Failed: Failed to pull image \"nginx:9.99-nexiste-pas\": not found",
                           "Warning Failed: Error: ErrImagePull", "Normal BackOff: Back-off pulling image"],
            "logs": "",
        },
    },
    "oom": {
        "attendu": "augmenter_memoire",          # action correcte, pour le banc de test
        "titre": "Limite mémoire trop basse (32Mi)",
        "alerte": {"nom": "PodOOMKilled", "summary": "demo/traitement-lots : conteneur tué par manque de mémoire"},
        "faits": {
            "namespace": "demo", "pod": "traitement-lots-7f9c-2mvxp", "phase": "Running", "deployment": "traitement-lots",
            "conteneurs": [{"nom": "stress", "image": "polinux/stress", "pret": False, "redemarrages": 5,
                            "en_attente": {"raison": "CrashLoopBackOff", "message": "back-off 1m20s restarting failed container"},
                            "dernier_arret": {"raison": "OOMKilled", "code_sortie": 137}}],
            "limites": {"stress": {"memory": "32Mi"}},
            "evenements": ["Warning BackOff: Back-off restarting failed container stress"],
            "logs": "stress: info: [1] dispatching hogs: 0 cpu, 0 io, 1 vm, 0 hdd",
        },
    },
    "oom-128": {
        "attendu": "augmenter_memoire",          # même panne, limite plus haute : la valeur proposée doit suivre
        "titre": "Limite mémoire trop basse (128Mi)",
        "alerte": {"nom": "PodOOMKilled", "summary": "demo/rapports : conteneur tué par manque de mémoire"},
        "faits": {
            "namespace": "demo", "pod": "rapports-6b8d-x4kq2", "phase": "Running", "deployment": "rapports",
            "conteneurs": [{"nom": "rapports", "image": "python:3.12-slim", "pret": False, "redemarrages": 3,
                            "en_attente": {"raison": "CrashLoopBackOff", "message": "back-off 40s restarting failed container"},
                            "dernier_arret": {"raison": "OOMKilled", "code_sortie": 137}}],
            "limites": {"rapports": {"memory": "128Mi"}},
            "evenements": ["Warning BackOff: Back-off restarting failed container rapports"],
            "logs": "Génération du rapport mensuel : 412 000 lignes chargées en mémoire",
        },
    },
    "config": {
        "attendu": "aucune",          # action correcte, pour le banc de test
        "titre": "Variable de configuration absente",
        "alerte": {"nom": "PodCrashLoop", "summary": "demo/api-commandes : le conteneur redémarre en boucle"},
        "faits": {
            "namespace": "demo", "pod": "api-commandes-5d4b-k2l9p", "phase": "Running", "deployment": "api-commandes",
            "conteneurs": [{"nom": "api", "image": "busybox:1.36", "pret": False, "redemarrages": 4,
                            "en_attente": {"raison": "CrashLoopBackOff", "message": "back-off 40s restarting failed container"},
                            "dernier_arret": {"raison": "Error", "code_sortie": 1}}],
            "limites": {"api": {"memory": "32Mi"}},
            "evenements": ["Warning BackOff: Back-off restarting failed container api"],
            "logs": "Démarrage de api-commandes v2.3\nConnexion à la base de données...\n"
                    "ERREUR FATALE: la variable d'environnement DB_HOST est absente",
        },
    },
}
