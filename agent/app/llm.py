"""Étape 4.3 — demander un diagnostic structuré au modèle (Ollama)."""
import json
import math
import re
import time

import httpx

from . import config, runbooks as rag
from .k8s import ACTIONS
from .optim import actif, allegement, gardes, mesures, routage, situer, sortie, souvenirs as memoire

SYSTEME = f"""Tu es un ingénieur SRE Kubernetes d'astreinte.
On te donne une alerte et des FAITS collectés sur le cluster. Tu réponds UNIQUEMENT en JSON :
{{
  "cause": "la cause probable en une phrase, en français",
  "explication": "en français même si les faits sont en anglais, 3 phrases maximum, en citant les faits qui le prouvent",
  "action": "une valeur parmi {list(ACTIONS)}",
  "parametres": {{}},
  "commande_manuelle": "la commande kubectl qu'un humain lancerait",
  "confiance": 0.0
}}
Règles :
- Base-toi seulement sur les faits fournis. Si une information manque, dis-le.
- revenir_version_precedente : image introuvable ou nouvelle version qui plante ;
  parametres = {{"images": {{"nom du conteneur": "image:version"}}}}, une version LUE dans l'historique des révisions, jamais devinée.
  Si les faits ne montrent aucune version précédente, choisis « aucune » et dis ce qui manque.
- augmenter_memoire : seulement si un conteneur s'est arrêté avec la raison OOMKilled ;
  parametres = {{"conteneur": "...", "memoire": "256Mi"}} (plus que la limite actuelle : la règle des consignes de l'équipe si elles en donnent une ;
  sinon le besoin réel lu dans les faits (commande lancée, logs, pic mesuré) plus un quart de marge ; sinon le double ;
  ajoute alors dans parametres "besoin": "200Mi" et "calcul": "200Mi (d'où il vient) + 50Mi de marge = 250Mi" ;
  jamais au-delà de la mémoire maximale autorisée).
- ajuster_replicas : parametres = {{"replicas": 2}}.
- corriger_selecteur : seulement pour un Service dont le sélecteur ne correspond aux labels d'aucun pod ;
  parametres = {{"selecteur": {{"clé": "valeur"}}}}, avec la clé du sélecteur actuel et la valeur LUE dans les labels des pods de la bonne application.
- redemarrer : blocage temporaire sans changement de version.
- aucune : erreur de configuration ou de code qu'aucune de ces actions ne corrige ; explique quoi corriger.
"""


def prompt_systeme(consignes: str = "") -> str:
    """Le prompt de base, suivi des consignes de l'équipe saisies dans la console."""
    if not consignes.strip():
        return SYSTEME
    return SYSTEME + "\nConsignes de l'équipe (à appliquer en priorité : elles précisent les règles ci-dessus ; les garde-fous du code restent appliqués) :\n" + consignes.strip()


def _demande(messages: list[dict], modele: str, temperature: float) -> str:
    """L'appel du diagnostic : au bon modèle (TP7, routage), avec un schéma de réponse (TP7, sortie)."""
    return demander(messages, routage.modele(modele), temperature, sortie.SCHEMA if actif("sortie") else None)


def demander(messages: list[dict], modele: str, temperature: float, schema: dict | None = None) -> str:
    """Un appel au moteur configuré (réglages en vigueur : format d'API, adresse, clé), compté dans tous les cas (TP7, mesures)."""
    r, usage, debut = config.reglages(), {}, time.time()
    try:
        if r["llm_api"] == "openai":
            texte = demande_openai(messages, modele, temperature, r["llm_url"], config.secret("llm_cle"), schema, usage)
        else:
            texte = demande_ollama(messages, modele, temperature, r["llm_url"], schema, usage)
    except Exception as e:
        mesures.appel(modele, duree=time.time() - debut, resultat=type(e).__name__)
        raise
    mesures.appel(usage.pop("modele", "") or modele, duree=time.time() - debut, **usage)      # le modèle qui a VRAIMENT répondu, secours compris
    return texte


def demande_ollama(messages: list[dict], modele: str, temperature: float, url: str, schema: dict | None = None, usage: dict | None = None) -> str:
    options = {"temperature": temperature}
    if sum(len(m["content"]) for m in messages) > 9000 or config.reglages()["mcp_actif"]:
        # au-delà de son contexte (souvent 4096 tokens par défaut), Ollama coupe le message sans prévenir ;
        # avec le module MCP, garder la même taille que l'enquête évite à Ollama de recharger le modèle
        options["num_ctx"] = 8192
    r = httpx.post(
        f"{url.rstrip('/')}/api/chat",
        json={"model": modele, "messages": messages, "stream": False, "format": schema or "json", "options": options},
        timeout=config.OLLAMA_TIMEOUT_S,
    )
    r.raise_for_status()
    d = r.json()
    if usage is not None:
        usage.update(entree=d.get("prompt_eval_count", 0), sortie=d.get("eval_count", 0))
    return d["message"]["content"]


def _relever(usage: dict | None, r) -> None:
    """Tokens et coût d'une réponse au format OpenAI. Le coût vient de l'en-tête de la passerelle LiteLLM ; sans elle, il reste à zéro."""
    u = r.json().get("usage") or {}
    if usage is not None:
        for cle, plus in (("entree", u.get("prompt_tokens")), ("sortie", u.get("completion_tokens")),
                          ("cache", (u.get("prompt_tokens_details") or {}).get("cached_tokens")),
                          ("cout", float(getattr(r, "headers", {}).get("x-litellm-response-cost") or 0))):
            usage[cle] = usage.get(cle, 0) + (plus or 0)
        usage["modele"] = getattr(r, "headers", {}).get("x-litellm-model-name") or ""


def options_raisonnement(modele: str) -> dict:
    """OpenAI, familles GPT-5.6 et GPT-6 : elles raisonnent par défaut, et refusent alors la température et les outils
    sur /v1/chat/completions (erreur 400). On coupe le raisonnement, l'agent garde ainsi les mêmes réglages partout."""
    return {"reasoning_effort": "none"} if re.search(r"(^|/)gpt-(5\.6|6)", modele) else {}


def demande_openai(messages: list[dict], modele: str, temperature: float, url: str, cle: str = "", schema: dict | None = None, usage: dict | None = None) -> str:
    """Même demande au format OpenAI : quatre différences seulement (adresse, format JSON, température, réponse)."""
    entetes = {"Authorization": f"Bearer {cle}"} if cle else {}

    def appel(mode_json: bool):
        corps = {"model": modele, "messages": messages, "temperature": temperature, **options_raisonnement(modele)}
        if mode_json:
            corps["response_format"] = ({"type": "json_schema", "json_schema": {"name": "reponse", "strict": True, "schema": schema}} if schema
                                        else {"type": "json_object"})
        return httpx.post(f"{url.rstrip('/')}/v1/chat/completions", headers=entetes, json=corps,
                          timeout=config.OLLAMA_TIMEOUT_S)

    mode_json = config.LLM_FORMAT_JSON
    r = appel(mode_json)
    if mode_json and r.status_code == 400 and "response_format" in r.text:
        # certains moteurs ou modèles refusent le mode JSON : le prompt l'exige déjà, la réponse est vérifiée ensuite
        mode_json, r = False, appel(False)
    r.raise_for_status()
    _relever(usage, r)
    texte = sans_raisonnement(r.json()["choices"][0]["message"]["content"] or "")
    if mode_json and not schema and not _json_valide(texte):
        # gpt-oss sur Bedrock : avec le mode JSON, le modèle raisonne puis rend parfois un objet cassé ({"{"}) ;
        # sans l'option, il écrit le JSON demandé par le prompt. Mettre LLM_FORMAT_JSON=non évite ce second appel.
        r = appel(False)
        r.raise_for_status()
        _relever(usage, r)
        texte = sans_raisonnement(r.json()["choices"][0]["message"]["content"] or "")
    return texte


def _json_valide(texte: str) -> bool:
    try:
        d = json.loads(texte)
    except ValueError:
        return False
    return isinstance(d, dict) and "cause" in d and "action" in d


def sans_raisonnement(texte: str) -> str:
    """Les modèles qui « raisonnent » (gpt-oss sur Bedrock, DeepSeek…) placent leur réflexion dans le contenu,
    entre balises <reasoning> ou <think>. On la retire, puis on garde le dernier objet JSON s'il reste du texte autour."""
    texte = re.sub(r"<(reasoning|think)>.*?</\1>", "", texte, flags=re.S).strip()
    if texte.startswith("{") and texte.endswith("}"):
        return texte
    fin = texte.rfind("}")
    if fin == -1:
        return texte
    profondeur = 0
    for i in range(fin, -1, -1):  # remonte jusqu'à l'accolade ouvrante qui équilibre la dernière fermante
        profondeur += {"}": 1, "{": -1}.get(texte[i], 0)
        if profondeur == 0:
            return texte[i:fin + 1]
    return texte


def _mi(valeur) -> float | None:
    """« 64M », « 64Mi », « 1Gi » → nombre de Mi (None si illisible)."""
    m = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*([MG])", str(valeur or ""), re.I)
    return float(m.group(1).replace(",", ".")) * (1024 if m.group(2).upper() == "G" else 1) if m else None


def ecart_memoire(d: dict) -> str:
    """Refait l'addition du modèle : besoin + un quart (à 20 % près). Renvoie ce qui ne va pas, ou une chaîne vide."""
    p = d.get("parametres") or {}
    besoin, memoire = _mi(p.get("besoin")), _mi(p.get("memoire"))
    if d.get("action") != "augmenter_memoire" or not besoin or not memoire:
        return ""
    attendu = math.ceil(besoin * 1.25)
    if attendu <= memoire <= attendu * 1.2:
        return ""
    return f"memoire {p['memoire']} ne suit pas la règle : besoin {p['besoin']} plus un quart = {attendu}Mi"


def oubli_selecteur(d: dict, faits: dict) -> str:
    """Le modèle voit que le sélecteur est faux, mais répond « aucune » : on lui rappelle une fois que l'action existe. Il reste libre de confirmer."""
    if faits.get("objet") != "Service" or d.get("action") != "aucune" or not re.search(r"s[ée]lect|label", f"{d['cause']} {d.get('explication')}", re.I):
        return ""
    return ("tu décris un problème de sélecteur, et l'action corriger_selecteur existe. Compare le sélecteur du Service aux labels des pods : si une valeur est mal écrite, "
            'choisis corriger_selecteur avec parametres = {"selecteur": {"clé": "valeur des pods"}}. Sinon, garde « aucune »')


def diagnostiquer(alerte: dict, faits: dict, reglages: dict | None = None, trace: dict | None = None,
                  demande=None, runbooks: list[dict] | None = None, souvenirs: list[dict] | None = None, rappel: str = "") -> dict:
    """Retourne le diagnostic du modèle (dict). Une nouvelle tentative si la réponse n'est pas exploitable.

    reglages : modèle, température et consignes ; par défaut ceux en vigueur (config.reglages()).
    La console les passe explicitement pour tester un prompt avant de l'enregistrer.
    trace : si fourni, reçoit le prompt, les réponses brutes du modèle et la durée (fiche incident de la console).
    demande : fonction d'appel au modèle (par défaut _demande) ; le banc de test de la console en passe une autre.
    runbooks : extraits trouvés par le RAG (TP3), ajoutés après les faits ; le modèle doit citer celui qu'il suit.
    souvenirs : incidents passés sur la même cible (TP7). rappel : pourquoi on redemande, quand un modèle plus fort prend la suite (TP7).
    """
    r = reglages or config.reglages()
    faits = {**faits, "memoire_max_autorisee": f"{r.get('memoire_max_mi') or config.reglages()['memoire_max_mi']}Mi"}
    situer(etape="diagnostic")
    if actif("gardes"):
        faits, retirees = gardes.nettoyer(faits)
        if retirees and trace is not None:
            trace["lignes_retirees"] = retirees
    if actif("compression"):
        faits = allegement.plafonner(allegement.alleger(faits))
    messages = [
        {"role": "system", "content": prompt_systeme(r.get("consignes", "")) + (sortie.CONSIGNE if actif("sortie") else "")},
        {"role": "user", "content": "ALERTE:\n" + json.dumps(alerte, ensure_ascii=False)
            + "\n\nFAITS:\n" + json.dumps(faits, ensure_ascii=False, default=str, separators=(",", ":") if actif("compression") else None)},
    ]
    appeler = demande or _demande
    debut = time.time()
    if runbooks:
        messages[1]["content"] += "\n\n" + rag.pour_le_prompt(runbooks)
    if souvenirs:
        messages[1]["content"] += "\n\n" + memoire.pour_le_prompt(souvenirs)
    if rappel:
        messages[1]["content"] += f"\n\nUN PREMIER DIAGNOSTIC N'A PAS SUFFI : {rappel}. Reprends les FAITS depuis le début."
    if r.get("consignes", "").strip():
        # rappel en fin de message : un petit modèle (7B) suit mieux ce qu'il lit en dernier qu'une fin de prompt système
        messages[1]["content"] += "\n\nCONSIGNES DE L'ÉQUIPE (à appliquer, elles priment sur les valeurs par défaut) :\n" + r["consignes"].strip()
    if trace is not None:
        trace.update({"modele": r["modele"], "temperature": float(r["temperature"]),
                      "prompt_systeme": messages[0]["content"], "message": messages[1]["content"], "reponses": []})
    regle_equipe = bool(runbooks or re.search(r"m[ée]moire|memory|\d\s*[MG]i", r.get("consignes", ""), re.I))      # une règle de l'équipe remplace celle du prompt
    derniere_erreur, a_corriger = "", None
    for _ in range(2):
        texte = appeler(messages, r["modele"], float(r["temperature"]))
        situer(niveau="fort")                 # si cette réponse ne convient pas, la suivante viendra du modèle fort (sans effet sans routage)
        if trace is not None:
            trace["reponses"].append(texte)
            trace["duree_s"] = round(time.time() - debut, 2)
        try:
            d = json.loads(texte)
            if not isinstance(d, dict) or "cause" not in d or "action" not in d:
                raise ValueError("champs cause/action absents")
            if actif("sortie"):
                d = sortie.reconstruire(d)
            d.setdefault("parametres", {})
            d.setdefault("explication", "")
            d.setdefault("commande_manuelle", "")
            if runbooks:
                d["runbook"] = rag.citation(d.get("runbook"), runbooks)
            if d["action"] not in ACTIONS:         # null, mot inventé… : la cause est peut-être juste, on redemande seulement l'action
                a_corriger = a_corriger or d
                raise ValueError(f"action {d['action']!r} inconnue, choisis exactement une valeur parmi {', '.join(ACTIONS)}")
            ecart = "" if a_corriger else oubli_selecteur(d, faits) or ("" if regle_equipe else ecart_memoire(d))
            if not ecart:
                return d
            a_corriger = d                    # réponse utilisable, mais mal calculée : le modèle a une chance de la corriger
            raise ValueError(ecart)
        except ValueError as e:
            derniere_erreur = str(e)
            messages += [{"role": "assistant", "content": texte},
                         {"role": "user", "content": f"Réponse invalide ({e}). Renvoie uniquement le JSON demandé."}]
    if a_corriger:
        return a_corriger
    raise ValueError(f"le modèle n'a pas rendu de JSON exploitable : {derniere_erreur}")
