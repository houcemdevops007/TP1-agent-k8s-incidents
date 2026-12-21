#!/usr/bin/env bash
# TP Bedrock, étape 7 (variante en ligne de commande) — brancher l'agent du TP1 sur Bedrock, puis revenir à Ollama.
# Usage : BEDROCK_REGION=… BEDROCK_MODELE=… BEDROCK_CLE=… ./bedrock/brancher-agent.sh        (brancher)
#         ./bedrock/brancher-agent.sh --ollama                                               (revenir)
set -euo pipefail
if [ "${1:-}" = "--ollama" ]; then
  kubectl -n agent-ia set env deploy/agent-ia LLM_API- OLLAMA_URL- OLLAMA_MODELE- LLM_CLE_API-
  kubectl -n agent-ia delete secret agent-ia-bedrock --ignore-not-found
  kubectl -n agent-ia rollout status deploy/agent-ia
  echo "Agent revenu sur Ollama (valeurs de la ConfigMap agent-ia)."
  exit 0
fi
: "${BEDROCK_REGION:?}" "${BEDROCK_MODELE:?}" "${BEDROCK_CLE:?}"
kubectl -n agent-ia delete secret agent-ia-bedrock --ignore-not-found
kubectl -n agent-ia create secret generic agent-ia-bedrock --from-literal=LLM_CLE_API="$BEDROCK_CLE"
kubectl -n agent-ia set env deploy/agent-ia --from=secret/agent-ia-bedrock
kubectl -n agent-ia set env deploy/agent-ia LLM_API=openai \
  OLLAMA_URL="https://bedrock-runtime.${BEDROCK_REGION}.amazonaws.com/openai" OLLAMA_MODELE="$BEDROCK_MODELE"
kubectl -n agent-ia rollout status deploy/agent-ia
kubectl -n agent-ia logs deploy/agent-ia | grep "agent prêt"
echo "Attention : une ConfigurationAgent (partie 9) qui fixe « modele » ou « llm » l'emporte sur ces variables."
