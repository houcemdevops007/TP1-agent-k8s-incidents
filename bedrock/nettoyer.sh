#!/usr/bin/env bash
# TP Bedrock, étape 11 — ce qu'il faut supprimer après le TP (la clé surtout).
# Usage : BEDROCK_REGION=… UTILISATEUR_CLE=BedrockAPIKey-xxxx ./bedrock/nettoyer.sh
set -uo pipefail
: "${BEDROCK_REGION:?}" "${UTILISATEUR_CLE:?utilisateur IAM de la clé, voir IAM puis Users}"
echo "1. Agent : retour à Ollama";             "$(dirname "$0")/brancher-agent.sh" --ollama || true
echo "2. Clés d'API Bedrock de $UTILISATEUR_CLE"
for id in $(aws iam list-service-specific-credentials --user-name "$UTILISATEUR_CLE" --service-name bedrock.amazonaws.com \
            --query 'ServiceSpecificCredentials[].ServiceSpecificCredentialId' --output text); do
  aws iam delete-service-specific-credential --user-name "$UTILISATEUR_CLE" --service-specific-credential-id "$id" && echo "   clé $id supprimée"
done
echo "3. Journalisation des appels : désactivée"
aws bedrock delete-model-invocation-logging-configuration --region "$BEDROCK_REGION" || true
echo "4. Groupe de logs (contient les prompts, donc des logs de pods)"
aws logs delete-log-group --log-group-name /aws/bedrock/agent-ia --region "$BEDROCK_REGION" || true
echo "5. Tableau de bord CloudWatch agent-ia"
aws cloudwatch delete-dashboards --dashboard-names agent-ia --region "$BEDROCK_REGION" || true
echo "6. À faire dans la console si besoin : supprimer l'utilisateur IAM $UTILISATEUR_CLE, le rôle de journalisation, le budget."
