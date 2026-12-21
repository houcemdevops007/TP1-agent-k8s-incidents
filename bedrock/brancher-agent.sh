#!/usr/bin/env bash
# TP Bedrock, étape 7 (variante en ligne de commande) — brancher l'agent du TP1 sur Bedrock, puis revenir à Ollama.
# Usage : BEDROCK_REGION=… BEDROCK_MODELE=… BEDROCK_CLE=… ./bedrock/brancher-agent.sh        (brancher)
#         ./bedrock/brancher-agent.sh --ollama                                               (revenir)
set -euo pipefail
if [ "${1:-}" = "--ollama" ]; then
  kubectl -n agent-ia set env deploy/agent-ia LLM_API- OLLAMA_URL- OLLAMA_MODELE- LLM_CLE_API- LLM_FORMAT_JSON-
  if kubectl -n agent-ia get configurationagent agent >/dev/null 2>&1; then
    kubectl -n agent-ia patch configurationagent agent --type merge -p '{"spec":{"modele":"qwen2.5:7b"}}'
    kubectl -n agent-ia patch configurationagent agent --type json -p '[{"op":"remove","path":"/spec/llm"}]' 2>/dev/null || true
  fi
  kubectl -n agent-ia delete secret agent-ia-bedrock --ignore-not-found
  kubectl -n agent-ia rollout status deploy/agent-ia
  echo "Agent revenu sur Ollama (valeurs de la ConfigMap agent-ia)."
  exit 0
fi
: "${BEDROCK_REGION:?}" "${BEDROCK_MODELE:?}" "${BEDROCK_CLE:?}"
kubectl -n agent-ia delete secret agent-ia-bedrock --ignore-not-found
kubectl -n agent-ia create secret generic agent-ia-bedrock --from-literal=LLM_CLE_API="$BEDROCK_CLE"
kubectl -n agent-ia set env deploy/agent-ia --from=secret/agent-ia-bedrock
# LLM_FORMAT_JSON=non : gpt-oss sur Bedrock rend un JSON cassé quand on lui impose le mode JSON (response_format)
kubectl -n agent-ia set env deploy/agent-ia LLM_API=openai LLM_FORMAT_JSON=non \
  OLLAMA_URL="https://bedrock-runtime.${BEDROCK_REGION}.amazonaws.com/openai" OLLAMA_MODELE="$BEDROCK_MODELE"
# Partie 9 faite ? La ConfigurationAgent l'emporte sur les variables : on la met à jour aussi (l'opérateur l'applique à chaud).
if kubectl -n agent-ia get configurationagent agent >/dev/null 2>&1; then
  kubectl -n agent-ia patch configurationagent agent --type merge -p "{\"spec\":{\"modele\":\"$BEDROCK_MODELE\",\"llm\":{\"api\":\"openai\",\"url\":\"https://bedrock-runtime.${BEDROCK_REGION}.amazonaws.com/openai\"}}}"
fi
kubectl -n agent-ia rollout status deploy/agent-ia
sleep 5
kubectl -n agent-ia logs deploy/agent-ia | grep "agent prêt"
echo "Réglages en vigueur (la ConfigurationAgent est appliquée en une à deux minutes) :"
kubectl -n agent-ia get configurationagent agent 2>/dev/null || true
