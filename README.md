# TP1 — Agent IA d'incidents Kubernetes

**Énoncé :** ouvrir `index.html`. Annexe AWS : `bedrock.html`. **TP7, optimiser l'agent et n8n : `optimisation.html`** (régénération des trois pages : `python3 tp/build.py`).

```bash
git clone https://github.com/houcemdevops007/TP1-agent-k8s-incidents.git
cd TP1-agent-k8s-incidents
```

Chaque candidat monte sur son propre cluster une chaîne complète :

```
Prometheus (règles) → Alertmanager → agent IA (Python + Ollama) → emails Mailpit
                                          └→ bouton « Appliquer » → correction validée → email de résolution
```



| Dossier | Contenu |
|---|---|
| `agent/` | Code de l'agent (FastAPI), tests, Dockerfile |
| `manifests/00-mailpit.yaml` | Boîte mail du TP (SMTP 1025, interface web NodePort 30825) |
| `manifests/01-prometheus-values.yaml` | Valeurs Helm de kube-prometheus-stack, routage Alertmanager |
| `manifests/02-regles-alertes.yaml` | Règles : image introuvable, OOMKilled, CrashLoop |
| `manifests/03-agent.yaml` | RBAC minimal, ConfigMap, Deployment et Service (NodePort 30880) de l'agent |
| `manifests/scenarios/` | Trois applications à casser |
| `manifests/04-crds.yaml` | CRD `RegleAlerte` et `ConfigurationAgent` (partie 9) |
| `manifests/05-console.yaml` | Console web + opérateur kopf (un pod, deux conteneurs, NodePort 30881) |
| `manifests/06-configuration-agent.yaml` | Configuration de départ de l'agent |
| `manifests/07-agent-persistant.yaml` | À partir du TP2 : PVC et Deployment de l'agent, à la place de celui de `03-agent.yaml` |
| `manifests/09-agent-services.yaml` | Droit de corriger le sélecteur d'un Service, dans `demo` seulement (alerte `ServiceInjoignable` du TP2) |
| `bedrock/` | Annexe Amazon Bedrock : vérification, branchement de l'agent, politique IAM, budget, requêtes Logs Insights, nettoyage |
| `console/` | Opérateur (`operateur.py`), API et page de la console (`web.py`, `static/index.html`), tests |
| `tp/` | Source de l'énoncé et `build.py` qui régénère `index.html` |

Garde-fous de l'agent : liste blanche de 5 actions, namespaces autorisés, bornes (mémoire ≤ 1 Gi,
réplicas 1–5), validation humaine par lien à jeton unique valable 1 h, compte de service sans accès aux Secrets.

Tests locaux (sans cluster) :

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r console/requirements.txt pytest aiosmtpd
(cd agent && python -m pytest -q tests)      # agent
python -m pytest -q console/tests            # opérateur et console
```

Partie 9 : la console (`http://IP_NOEUD:30881`) permet de déclarer des alertes (ressources `RegleAlerte`,
transformées en PrometheusRule par l'opérateur), de régler le modèle, la température, les consignes du prompt
et les garde-fous (ressource `ConfigurationAgent` → ConfigMap relue à chaud par l'agent), et de comparer
deux prompts sur les pannes du TP dans un bac à sable.

Elle sert aussi de poste de pilotage :

| Page | Fonctions |
|---|---|
| Barre d'état | Agent, modèle, Prometheus, Alertmanager, messagerie, opérateur, synchronisation ; mise à jour en direct (Server-Sent Events) et notifications du navigateur |
| Vue d'ensemble | Chiffres clés, qualité de l'agent (temps d'analyse, part approuvée, avis), frise des incidents sur 1, 6 ou 24 h |
| Incidents | Fiche détaillée : chronologie horodatée, faits, prompt, réponses brutes du modèle ; approuver ou refuser (avec raison) ; noter le diagnostic ; export JSONL du jeu d'évaluation |
| Démo : pannes | Casser et réparer les trois applications du namespace `demo` |
| Règles et silences | Règles d'alerte (test et aperçu sur la dernière heure), silences Alertmanager |
| Agent et prompt | Modèle, température, consignes, garde-fous ; historique des versions avec écart et retour arrière |
| Bac à sable et banc | Deux réponses et leur écart ; banc de test de plusieurs modèles ou moteurs sur toutes les pannes, avec un score |
| Enquête MCP | Atelier facultatif : question libre au cluster, ReAct ou code mode (service du TP2, partie 8.5) |
| MLOps | Utile au TP4 : examen de plusieurs configurations de l'agent, notes panne par panne, mise en service après accord humain |
| Intégrations | Serveur MCP (TP2), RAG (TP3 ; activable avant chaque diagnostic, partie 9.12), Langfuse (TP3), MLflow, service d'anomalies et Argo (TP4), n8n (TP5) |
| Paramètres | Moteur LLM (Ollama ou API compatible OpenAI : vLLM, OpenRouter, OpenAI, Amazon Bedrock) et SMTP, avec clé et mot de passe dans un Secret |

Deux rôles : formateur et candidat (lecture seule), selon le Secret `agent-ia-console` (jeton partagé avec l'agent,
mot de passe formateur). Mode projecteur et affichage adapté au téléphone.

### Partie 8 — Pour aller plus loin

Sept exercices guidés dans l'énoncé (alerte au niveau du Deployment, action `augmenter_cpu`, un email par panne, Gmail, métriques et tableau Grafana, changer de moteur LLM, sécurité : injection de prompt et secrets dans les logs). Corrections dans `corrections/` : `git apply corrections/08-agent.patch` applique le code des exercices 8.1, 8.2, 8.3 et 8.5 et leurs tests (8.4 et 8.6 se font par configuration) ; `git apply corrections/08-7-securite.patch` celui de l'exercice 8.7 (scénario : `manifests/scenarios/04-rapport-piege.yaml`).

### Annexe — Amazon Bedrock

`bedrock.html` : configurer Bedrock dans la console AWS (région, modèle `gpt-oss`, clé d'API longue durée, politique IAM restreinte, budget, journalisation des appels), brancher l'agent par l'API compatible OpenAI (`https://bedrock-runtime.<région>.amazonaws.com/openai`), rejouer les pannes et les retrouver dans CloudWatch (métriques et journaux), CloudTrail et Cost Explorer, puis comparer avec Ollama et nettoyer. Scripts et fichiers dans `bedrock/`. Les images de `assets/bedrock/` sont des captures réelles de la console AWS (compte et clé masqués).

Khlifi Houcem — Lead DevSecOps & Cloud

## TP7 : optimiser l'agent et n8n

`optimisation.html` : audit de vingt pratiques, puis installation et mesure, une par une.

| Dossier | Contenu |
|---|---|
| `agent/app/optim/` | Douze options, éteintes par défaut (`OPTIMISATIONS=cache,routage,…`) |
| `optimisation/passerelle/` | LiteLLM : modèles, secours, budget, masquage des secrets |
| `optimisation/installer.sh` | Passerelle, base PostgreSQL de l'agent, options, supervision |
| `optimisation/quantifier.sh` | Compare plusieurs quantifications d'un modèle : vitesse, mémoire, note |

Tests avec PostgreSQL : `TEST_BASE_URL=postgresql://… python -m pytest agent/tests` (sans cette variable, les tests du cache et de la file sont sautés).
