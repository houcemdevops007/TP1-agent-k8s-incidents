# TP Bedrock — l'agent du TP1 avec Amazon Bedrock

Énoncé : `bedrock.html` (à la racine du dépôt), relié depuis le TP1 (parties 8.6 et 9.8).

| Fichier | Rôle |
|---|---|
| `verifier.sh` | Teste la clé, le modèle, le mode JSON et la sortie du cluster vers AWS, avant de brancher l'agent |
| `brancher-agent.sh` | Branche l'agent sur Bedrock en ligne de commande ; `--ollama` pour revenir |
| `politique-candidat.json` | Politique IAM minimale : une clé limitée aux deux modèles du TP |
| `budget.json`, `budget-alertes.json` | Budget mensuel de 10 $ et alertes, pour `aws budgets create-budget` |
| `tableau-de-bord.json` | Tableau de bord CloudWatch `agent-ia` : appels, tokens, latence, analyses de l'agent |
| `requetes-logs-insights.txt` | Requêtes CloudWatch Logs Insights sur les journaux d'appels |
| `nettoyer.sh` | Supprime la clé, la journalisation et les journaux après le TP |

Les images de `assets/bedrock/` sont de vraies captures de la console AWS (en français, région Oregon, décembre 2026),
avec repères numérotés ; l'identifiant du compte et la clé sont masqués. Seule `13-couts.png` est un schéma.
