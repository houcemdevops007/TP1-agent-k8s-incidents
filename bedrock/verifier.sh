#!/usr/bin/env bash
# TP Bedrock, étape 6 — vérifier la clé, le modèle et le format JSON AVANT de brancher l'agent.
# Usage : BEDROCK_REGION=us-west-2 BEDROCK_MODELE=openai.gpt-oss-20b-1:0 BEDROCK_CLE=… ./bedrock/verifier.sh
set -uo pipefail
: "${BEDROCK_REGION:?définissez BEDROCK_REGION (ex. us-west-2)}"
: "${BEDROCK_MODELE:?définissez BEDROCK_MODELE (identifiant exact du catalogue)}"
: "${BEDROCK_CLE:?définissez BEDROCK_CLE (clé API Bedrock)}"
URL="https://bedrock-runtime.${BEDROCK_REGION}.amazonaws.com/openai"
MESSAGES='[{"role":"system","content":"Tu es un SRE. Réponds UNIQUEMENT en JSON : {\"cause\": \"...\", \"action\": \"...\"}"},
           {"role":"user","content":"Pod demo/web en ImagePullBackOff, image nginx:9.99-nexiste-pas, la version précédente était nginx:1.27."}]'

appel() {  # $1 = corps JSON ; affiche le code HTTP puis le corps
  curl -sS -m 60 -o /tmp/bedrock-reponse.json -w '%{http_code}' "$URL/v1/chat/completions" \
    -H "Authorization: Bearer $BEDROCK_CLE" -H "Content-Type: application/json" -d "$1"
}

echo "1. Adresse que l'agent utilisera : $URL  (il ajoute lui-même /v1/chat/completions)"
echo "2. Appel avec le mode JSON (response_format), comme l'agent :"
code=$(appel "{\"model\":\"$BEDROCK_MODELE\",\"temperature\":0.1,\"response_format\":{\"type\":\"json_object\"},\"messages\":$MESSAGES}")
echo "   HTTP $code"
if [ "$code" = "400" ] && grep -q response_format /tmp/bedrock-reponse.json; then
  echo "   mode JSON refusé par ce modèle : l'agent relancera sans (comportement prévu). Essai sans :"
  code=$(appel "{\"model\":\"$BEDROCK_MODELE\",\"temperature\":0.1,\"messages\":$MESSAGES}")
  echo "   HTTP $code"
fi
if [ "$code" != "200" ]; then
  echo "   ÉCHEC — réponse :"; cat /tmp/bedrock-reponse.json; echo
  echo "   401/403 : clé, région ou droits IAM ; 400/404 « model » : identifiant du modèle ou région ; voir le dépannage du TP."
  exit 1
fi
python3 - <<'PY'
import json, re
r = json.load(open("/tmp/bedrock-reponse.json"))
brut = r["choices"][0]["message"]["content"] or ""
balises = re.findall(r"</?(?:reasoning|think)>", brut)
contenu = re.sub(r"<(reasoning|think)>.*?</\1>", "", brut, flags=re.S).strip()

def dernier_json(t):  # même logique que sans_raisonnement dans agent/app/llm.py
    fin = t.rfind("}"); prof = 0
    for i in range(fin, -1, -1):
        prof += {"}": 1, "{": -1}.get(t[i], 0)
        if prof == 0:
            return t[i:fin + 1]
    return t

if balises:
    print("   balises de raisonnement trouvées :", " ".join(balises), "(l'agent les retire)")
print("   fin de la réponse :", contenu[-200:].replace("\n", " "))
print("   tokens : entrée", r.get("usage", {}).get("prompt_tokens"), "· sortie", r.get("usage", {}).get("completion_tokens"),
      "· arrêt :", r["choices"][0].get("finish_reason"))
try:
    d = json.loads(dernier_json(contenu))
    print("   JSON retenu par l'agent :", json.dumps(d, ensure_ascii=False)[:200])
    print("   JSON exploitable :", "oui" if {"cause", "action"} <= set(d) else "NON (champs cause/action absents)")
except ValueError:
    print("   JSON exploitable : NON — l'agent risque l'email « analyse impossible » avec ce modèle")
PY
echo "3. Depuis le cluster (les pods doivent sortir vers AWS en HTTPS) :"
kubectl run test-bedrock --image=curlimages/curl --restart=Never --quiet -- \
  curl -sS -m 20 -o /dev/null -w 'HTTP %{http_code}\n' "$URL/v1/chat/completions" \
  -H "Authorization: Bearer $BEDROCK_CLE" -H "Content-Type: application/json" \
  -d "{\"model\":\"$BEDROCK_MODELE\",\"messages\":[{\"role\":\"user\",\"content\":\"ok\"}],\"max_tokens\":5}" >/dev/null
sleep 15; echo "   $(kubectl logs test-bedrock 2>&1 | tail -1)   (attendu : HTTP 200)"
kubectl delete pod test-bedrock --now >/dev/null 2>&1
