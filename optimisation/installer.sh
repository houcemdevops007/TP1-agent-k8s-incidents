#!/usr/bin/env bash
# Installe la passerelle et la base de l'agent. À lancer sur le master, dans le dossier du TP1.
#   IMAGE_PASSERELLE=registre/…/litellm@sha256:… IMAGE_AGENT=registre/…/agent-ia:optim-1 ./optimisation/installer.sh
# On peut le relancer : les mots de passe déjà créés sont gardés. La clé OpenAI est demandée sans s'afficher ; Entrée = pas de fournisseur payant.
set -euo pipefail
cd "$(dirname "$0")"
: "${IMAGE_PASSERELLE:?indiquez votre copie vérifiée de LiteLLM}" "${IMAGE_AGENT:?indiquez l'image de l'agent}"
case "$IMAGE_PASSERELLE" in *@sha256:*) ;; *) echo "IMAGE_PASSERELLE doit finir par @sha256:… : une étiquette peut changer de contenu, pas une empreinte."; exit 1 ;; esac
k="kubectl -n agent-ia"
alea() { openssl rand -hex 24; }
lire() { $k get secret "$1" -o "jsonpath={.data.$2}" 2>/dev/null | base64 -d || true; }

echo "1/4 · Secret et configuration de la passerelle"
cle=$(lire passerelle cle); redis=$(lire passerelle redis); openai=$(lire passerelle openai)
if [ -z "$openai" ]; then read -rsp "Clé OpenAI (Entrée pour s'en passer) : " openai; echo; fi
umask 077; tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT      # par fichiers : une valeur en argument se lirait dans « ps »
printf %s "${cle:-sk-$(alea)}" > "$tmp/cle"; printf %s "${redis:-$(alea)}" > "$tmp/redis"
if [ -n "$openai" ]; then printf %s "$openai" > "$tmp/openai"; fi
$k create secret generic passerelle --from-file="$tmp" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
$k create configmap passerelle --from-file=passerelle/config.yaml --from-file=passerelle/masquage.py --dry-run=client -o yaml | kubectl apply -f - >/dev/null

echo "2/4 · Passerelle"
sed "s#IMAGE_PASSERELLE#$IMAGE_PASSERELLE#" passerelle/passerelle.yaml | kubectl apply -f -
$k rollout restart deploy/passerelle >/dev/null
$k rollout status deploy/passerelle-redis --timeout=180s
$k rollout status deploy/passerelle --timeout=400s

echo "3/4 · Base « agent » dans le PostgreSQL du TP3"
$k get statefulset pgvector >/dev/null 2>&1 || { echo "pgvector absent : faites d'abord l'étape 3.2 du TP3"; exit 1; }
if [ -z "$(lire agent-ia-base BASE_URL)" ]; then
  mdp=$(alea)
  # l'agent a son propre compte et sa propre base : il ne peut pas toucher aux runbooks
  $k exec -i pgvector-0 -- psql -q -v ON_ERROR_STOP=1 -U rag -d rag <<SQL
DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent') THEN CREATE ROLE agent LOGIN; END IF; END \$\$;
ALTER ROLE agent PASSWORD '$mdp';
SELECT 'CREATE DATABASE agent OWNER agent' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'agent') \gexec
SQL
  $k exec -i pgvector-0 -- psql -q -U rag -d agent -c 'CREATE EXTENSION IF NOT EXISTS vector'
  mkdir "$tmp/base"; printf %s "postgresql://agent:$mdp@pgvector.agent-ia.svc:5432/agent" > "$tmp/base/BASE_URL"
  $k create secret generic agent-ia-base --from-file="$tmp/base" --dry-run=client -o yaml | kubectl apply -f -
fi

echo "4/4 · Agent"
$k get configmap agent-ia-optimisations >/dev/null 2>&1 || kubectl apply -f agent-optimisations.yaml
sed "s#IMAGE_AGENT#$IMAGE_AGENT#" ../manifests/07-agent-persistant.yaml | kubectl apply -f -
$k scale deploy/agent-ia --replicas=1 >/dev/null
$k rollout restart deploy/agent-ia >/dev/null
$k rollout status deploy/agent-ia --timeout=180s
$k label svc agent-ia app=agent-ia --overwrite >/dev/null
if kubectl get crd servicemonitors.monitoring.coreos.com >/dev/null 2>&1; then kubectl apply -f supervision.yaml; fi
echo; echo "Passerelle : http://IP_DU_NOEUD:30400     Page des optimisations : http://IP_DU_NOEUD:30880/optimisations"
echo "Clé à donner à la console et à n8n :  kubectl -n agent-ia get secret passerelle -o jsonpath='{.data.cle}' | base64 -d; echo"
