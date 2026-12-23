"""Configuration de l'agent : tout vient des variables d'environnement."""
import json
import os


def _int(nom: str, defaut: int) -> int:
    return int(os.environ.get(nom, defaut))


OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://172.16.3.60:11434")
OLLAMA_MODELE = os.environ.get("OLLAMA_MODELE", "qwen2.5:7b")
OLLAMA_TIMEOUT_S = _int("OLLAMA_TIMEOUT_S", 120)
# Format d'API du moteur : « ollama » (API native /api/chat) ou « openai » (API compatible OpenAI
# /v1/chat/completions : vLLM, llama.cpp, LM Studio, OpenRouter, OpenAI… et Ollama lui-même).
# OLLAMA_URL est alors simplement l'adresse du moteur.
LLM_API = os.environ.get("LLM_API", "ollama").lower()
# API compatible OpenAI : demander le mode JSON (response_format) ? « non » pour les modèles qui le gèrent mal (gpt-oss sur Bedrock)
LLM_FORMAT_JSON = os.environ.get("LLM_FORMAT_JSON", "oui").lower() != "non"

SMTP_HOTE = os.environ.get("SMTP_HOTE", "mailpit.mailpit.svc")
SMTP_PORT = _int("SMTP_PORT", 1025)
SMTP_TLS = os.environ.get("SMTP_TLS", "false").lower() in ("1", "true", "oui")   # STARTTLS (Gmail, Office 365…)
SMTP_UTILISATEUR = os.environ.get("SMTP_UTILISATEUR", "")                         # vide = pas d'authentification
MAIL_EXPEDITEUR = os.environ.get("MAIL_EXPEDITEUR", "agent-ia@lab.local")
MAIL_DESTINATAIRE = os.environ.get("MAIL_DESTINATAIRE", "astreinte@lab.local")

# URL par laquelle le navigateur du candidat joint l'agent (liens « Appliquer »)
URL_PUBLIQUE = os.environ.get("URL_PUBLIQUE", "http://localhost:8080").rstrip("/")

BASE_SQLITE = os.environ.get("BASE_SQLITE", "/data/incidents.db")
VALIDITE_APPROBATION_S = _int("VALIDITE_APPROBATION_S", 3600)
LIGNES_LOGS = _int("LIGNES_LOGS", 40)

# Garde-fous des actions
MEMOIRE_MAX_MI = _int("MEMOIRE_MAX_MI", 1024)
REPLICAS_MAX = _int("REPLICAS_MAX", 5)
# Namespaces où l'agent a le droit d'agir (vide = tous sauf les namespaces système)
NAMESPACES_AUTORISES = [n for n in os.environ.get("NAMESPACES_AUTORISES", "").split(",") if n]
NAMESPACES_INTERDITS = ["kube-system", "kube-public", "monitoring", "agent-ia", "mailpit"]

# ---------------------------------------------------------------- réglages modifiables à chaud (partie 9)
# L'opérateur écrit ce fichier (ConfigMap agent-ia-reglages montée en volume). Kubernetes met à jour
# le fichier monté sans redémarrer le pod : l'agent le relit à chaque incident.
FICHIER_REGLAGES = os.environ.get("FICHIER_REGLAGES", "/etc/agent/reglages.json")
# Secrets (clé d'API du LLM, mot de passe SMTP) : un fichier par clé, monté depuis le Secret agent-ia-secrets
# (écrit par la console, page Paramètres). À défaut, variable d'environnement.
DOSSIER_SECRETS = os.environ.get("DOSSIER_SECRETS", "/etc/agent-secrets")
SECRETS = {"llm_cle": "LLM_CLE_API", "smtp_mot_de_passe": "SMTP_MOT_DE_PASSE", "rag_mot_de_passe": "RAG_MOT_DE_PASSE",
           "langfuse_cle_publique": "LANGFUSE_PUBLIC_KEY", "langfuse_cle_secrete": "LANGFUSE_SECRET_KEY"}
# RAG du TP3 : la connexion vient de la carte RAG de la console (page Intégrations), montée à côté des réglages
FICHIER_INTEGRATIONS = os.environ.get("FICHIER_INTEGRATIONS", "/etc/agent/integrations.json")
RAG_DEFAUTS = {"hote": "pgvector.agent-ia.svc", "port": "5432", "base": "rag", "utilisateur": "rag",
               "modele_embedding": "nomic-embed-text", "ollama_url": ""}
# MCP du TP2 : l'adresse vient de la carte MCP de la même page ; durée maximale d'une enquête
MCP_URL = os.environ.get("MCP_URL", "http://mcp-k8s.agent-ia.svc:8080/mcp")
MCP_DUREE_MAX_S = _int("MCP_DUREE_MAX_S", 900)
# Approbation depuis la console : jeton partagé par l'agent et la console (vide = désactivée)
JETON_CONSOLE = os.environ.get("CONSOLE_JETON", "")


def secret(nom: str) -> str:
    """Valeur d'un secret : fichier monté s'il existe, sinon variable d'environnement, sinon chaîne vide."""
    try:
        with open(os.path.join(DOSSIER_SECRETS, nom), encoding="utf-8") as f:
            valeur = f.read().strip()
        if valeur:
            return valeur
    except OSError:
        pass
    return os.environ.get(SECRETS.get(nom, nom.upper()), "")


def reglages() -> dict:
    """Réglages en vigueur : valeurs de l'environnement, remplacées par celles du fichier s'il existe."""
    r = {
        "modele": OLLAMA_MODELE,
        "temperature": float(os.environ.get("TEMPERATURE", "0.1")),
        "consignes": os.environ.get("PROMPT_CONSIGNES", ""),
        "lignes_logs": LIGNES_LOGS,
        "memoire_max_mi": MEMOIRE_MAX_MI,
        "replicas_max": REPLICAS_MAX,
        "namespaces_autorises": NAMESPACES_AUTORISES,
        # moteur LLM et messagerie : modifiables à chaud depuis la page Paramètres de la console
        "llm_api": LLM_API,
        "llm_url": OLLAMA_URL,
        "smtp_hote": SMTP_HOTE,
        "smtp_port": SMTP_PORT,
        "smtp_tls": SMTP_TLS,
        "smtp_utilisateur": SMTP_UTILISATEUR,
        "mail_expediteur": MAIL_EXPEDITEUR,
        "mail_destinataire": MAIL_DESTINATAIRE,
        # TP2 : enquêter avec les outils MCP avant de diagnostiquer
        "mcp_actif": os.environ.get("MCP_ACTIF", "non").lower() in ("1", "true", "oui"),
        "mcp_tours": _int("MCP_TOURS", 5),
        # TP3 : chercher les runbooks avant de diagnostiquer
        "rag_actif": os.environ.get("RAG_ACTIF", "non").lower() in ("1", "true", "oui"),
        "rag_nombre": _int("RAG_NOMBRE", 3),
    }
    try:
        with open(FICHIER_REGLAGES, encoding="utf-8") as f:
            fichier = json.load(f)
        r.update({k: v for k, v in fichier.items() if k in r and v is not None and (v != "" or k == "smtp_utilisateur")})
    except (OSError, ValueError):
        pass  # pas de fichier (partie 9 pas encore faite) ou fichier illisible : valeurs par défaut
    return r


def _carte(nom: str) -> dict:
    """Ce qui a été saisi dans une carte de la page Intégrations (vide si rien, ou si la console n'est pas déployée)."""
    try:
        with open(FICHIER_INTEGRATIONS, encoding="utf-8") as f:
            return json.load(f).get(nom) or {}
    except (OSError, ValueError):
        return {}


def adresse_mcp() -> str:
    return _carte("mcp").get("url") or MCP_URL


def integration_rag() -> dict:
    """Connexion à la base des runbooks : valeurs par défaut, remplacées par celles de la carte RAG."""
    carte = _carte("rag")
    return {**RAG_DEFAUTS, **{k: v for k, v in carte.items() if k in RAG_DEFAUTS and v}}


def integration_langfuse() -> dict:
    """Carte Langfuse : adresse, identifiant du candidat, et « incidents » = oui pour envoyer les vrais incidents."""
    return {"url": "", "candidat": "", "incidents": "non", **{k: str(v) for k, v in _carte("langfuse").items() if v}}
