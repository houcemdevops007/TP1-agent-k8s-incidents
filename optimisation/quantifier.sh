#!/usr/bin/env bash
# Compare plusieurs quantifications du même modèle : taille, mémoire, vitesse et NOTE au harness du TP2.
#   ./optimisation/quantifier.sh qwen2.5:7b-instruct-q4_K_M qwen2.5:7b-instruct-q8_0
# Dépôts TP1 et TP2 côte à côte, venv du TP2 activé. Variables : OLLAMA_URL, TP2, PANNES (vide = les douze).
set -euo pipefail
OLLAMA_URL=${OLLAMA_URL:-http://172.16.3.60:11434}
TP1=$(cd "$(dirname "$0")/.." && pwd); TP2=${TP2:-$TP1/../TP2-agent-ia-mcp}
[ $# -gt 0 ] || { sed -n '2,4p' "$0"; exit 1; }
[ -f "$TP2/evaluation/evaluer.py" ] || { echo "Dépôt du TP2 introuvable : TP2=/chemin $0 …"; exit 1; }
printf '%-34s %8s %10s %12s %6s\n' Modèle Disque Mémoire Tokens/s Note
for m in "$@"; do
  curl -sf "$OLLAMA_URL/api/pull" -d "{\"model\":\"$m\",\"stream\":false}" >/dev/null || { echo "$m : téléchargement impossible"; continue; }
  # vitesse : la même question courte, modèle déjà chargé
  q="{\"model\":\"$m\",\"stream\":false,\"options\":{\"num_ctx\":8192,\"num_predict\":80,\"temperature\":0},\"prompt\":\"Explique OOMKilled en trois phrases.\"}"
  curl -sf "$OLLAMA_URL/api/generate" -d "$q" >/dev/null
  vitesse=$(curl -sf "$OLLAMA_URL/api/generate" -d "$q" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(round(d["eval_count"]/d["eval_duration"]*1e9,1))')
  tailles=$(curl -sf "$OLLAMA_URL/api/tags" | M=$m python3 -c 'import json,os,sys; print(next(round(x["size"]/1e9,1) for x in json.load(sys.stdin)["models"] if x["name"]==os.environ["M"]))')
  memoire=$(curl -sf "$OLLAMA_URL/api/ps" | M=$m python3 -c 'import json,os,sys; print(next((round(x["size"]/1e9,1) for x in json.load(sys.stdin)["models"] if x["name"]==os.environ["M"]), "?"))')
  nom="quant-${m//[^a-zA-Z0-9.]/-}"
  (cd "$TP2" && AGENT_TP1="$TP1/agent" python3 -m evaluation.evaluer --moteur ollama --url "$OLLAMA_URL" --modele "$m" --nom "$nom" ${PANNES:+--pannes "$PANNES"} >"/tmp/$nom.log" 2>&1) || true
  note=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["note"])' "$TP2/resultats/$nom.json" 2>/dev/null || echo "?")
  printf '%-34s %6s Go %7s Go %12s %5s%%\n' "$m" "$tailles" "$memoire" "$vitesse" "$note"
done
echo "Détail par panne : $TP2/resultats/, ou « python -m evaluation.comparer » dans ce dossier."
