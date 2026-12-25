"""Partie 9 — ce que l'agent offre à la console : fiche incident, décisions, avis, réglages à chaud."""
import json
import os

import pytest

from app import config, llm, mail, main
from tests.test_agent import alerte, env, lus  # noqa: F401  (env est une fixture)

DIAG = json.dumps({"cause": "Mémoire insuffisante", "explication": "OOMKilled", "action": "augmenter_memoire",
                   "parametres": {"conteneur": "stress", "memoire": "128Mi"}, "commande_manuelle": "kubectl …",
                   "confiance": 0.9})


@pytest.fixture()
def jeton(monkeypatch):
    monkeypatch.setattr(config, "JETON_CONSOLE", "secret-console")
    return {"X-Jeton-Console": "secret-console"}


def test_fiche_incident_et_chronologie(env, monkeypatch):
    client, boite, _ = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)
    client.post("/alertmanager", json=alerte("firing", "c1"))
    fiche = client.get("/api/incidents/c1").json()
    etapes = [e["etape"] for e in fiche["chronologie"]]
    assert etapes == ["alerte_recue", "faits_collectes", "diagnostic", "garde_fous", "email_envoye"]
    assert "jeton" not in fiche
    assert fiche["trace"]["reponses"] == [DIAG] and "SRE Kubernetes" in fiche["trace"]["prompt_systeme"]
    assert fiche["trace"]["faits"]["pod"] == "traitement-lots-abc" and fiche["trace"]["modele"]
    liste = client.get("/api/incidents").json()
    assert "trace" not in liste[0] and "jeton" not in liste[0] and liste[0]["chronologie"]
    assert client.get("/api/incidents/inconnu").status_code == 404


def test_decision_depuis_la_console(env, monkeypatch, jeton):
    client, boite, appels = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)
    client.post("/alertmanager", json=alerte("firing", "c2"))
    url = "/api/incidents/c2/decision"
    assert client.post(url, json={"decision": "approuver"}).status_code == 403                  # sans jeton
    assert client.post(url, json={"decision": "approuver"}, headers={"X-Jeton-Console": "x"}).status_code == 403
    assert client.post(url, json={"decision": "refuser"}, headers=jeton).status_code == 422      # raison obligatoire
    r = client.post(url, json={"decision": "approuver", "par": "formateur"}, headers=jeton)
    assert r.status_code == 200 and appels == [("augmenter_memoire", {"memoire": "128Mi", "conteneur": "stress"},
                                                 "demo", "traitement-lots")]
    fiche = client.get("/api/incidents/c2").json()
    assert fiche["decision"]["par"] == "formateur" and fiche["etat"] == "action_appliquee"
    assert client.post(url, json={"decision": "approuver"}, headers=jeton).status_code == 409   # une seule fois

    client.post("/alertmanager", json=alerte("firing", "c3"))
    r = client.post("/api/incidents/c3/decision", json={"decision": "refuser", "raison": "pas en production"},
                    headers=jeton)
    assert r.json()["etat"] == "refuse" and len(appels) == 1
    # l'email reçu ensuite ne peut plus appliquer l'action
    lien = [c for s, c in lus(boite) if "c3" in c][0]
    assert "Rien à faire" in client.get(f"/approuver/c3?jeton={main.store.lire('c3').jeton}").text
    assert lien
    client.post("/alertmanager", json=alerte("resolved", "c3"))
    assert client.get("/api/incidents/c3").json()["etat"] == "resolu"


def test_decisions_desactivees_sans_jeton(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setattr(config, "JETON_CONSOLE", "")
    r = client.post("/api/incidents/x/decision", json={"decision": "approuver"}, headers={"X-Jeton-Console": ""})
    assert r.status_code == 403 and "désactivées" in r.json()["detail"]


def test_avis_et_jeu_d_evaluation(env, monkeypatch, jeton):
    client, _, _ = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)
    client.post("/alertmanager", json=alerte("firing", "c4"))
    client.post("/alertmanager", json=alerte("firing", "c5"))
    assert client.post("/api/incidents/c4/avis", json={"note": 1}, headers=jeton).status_code == 200
    client.post("/api/incidents/c5/avis", json={"note": -1, "vraie_cause": "fuite mémoire du code",
                                                "action_attendue": "aucune"}, headers=jeton)
    assert client.post("/api/incidents/c5/avis", json={"note": 5}, headers=jeton).status_code == 422
    jeu = {e["note"]: e for e in client.get("/api/evaluation").json()}
    assert jeu[1]["attendu"] == {"cause": "Mémoire insuffisante", "action": "augmenter_memoire"}
    assert jeu[-1]["attendu"] == {"cause": "fuite mémoire du code", "action": "aucune"}
    assert jeu[-1]["faits"]["pod"] == "traitement-lots-abc"


def test_email_impossible_n_arrete_pas_l_agent(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setattr(llm, "_demande", lambda *_: DIAG)

    def panne(*_):
        raise OSError("connexion SMTP refusée")
    monkeypatch.setattr(mail, "incident_ouvert", panne)
    client.post("/alertmanager", json=alerte("firing", "c6"))
    fiche = client.get("/api/incidents/c6").json()
    assert fiche["etat"] == "ouvert" and fiche["chronologie"][-1]["etape"] == "email_echec"


def test_reglages_a_chaud_llm_et_smtp(monkeypatch, tmp_path):
    """Les réglages écrits par l'opérateur (page Paramètres) et les secrets montés sont relus à chaque appel."""
    fichier, secrets = tmp_path / "reglages.json", tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setattr(config, "FICHIER_REGLAGES", str(fichier))
    monkeypatch.setattr(config, "DOSSIER_SECRETS", str(secrets))
    fichier.write_text(json.dumps({"llm_api": "openai", "llm_url": "https://openrouter.ai/api",
                                   "smtp_hote": "smtp.gmail.com", "smtp_port": 587, "smtp_tls": True,
                                   "smtp_utilisateur": "astreinte@gmail.com"}))
    (secrets / "llm_cle").write_text("sk-or-123\n")
    (secrets / "smtp_mot_de_passe").write_text("abcd efgh")
    vus = {}

    def faux_openai(messages, modele, temperature, url, cle="", *_):
        vus.update(url=url, cle=cle)
        return "{}"
    monkeypatch.setattr(llm, "demande_openai", faux_openai)
    llm._demande([], "m", 0.1)
    assert vus == {"url": "https://openrouter.ai/api", "cle": "sk-or-123"}

    appels = []

    class FauxSMTP:
        def __init__(self, hote, port, timeout):
            appels.append(("connexion", hote, port))
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def starttls(self):
            appels.append(("starttls",))
        def login(self, u, p):
            appels.append(("login", u, p))
        def send_message(self, m):
            appels.append(("envoi", m["Subject"]))
    monkeypatch.setattr(mail.smtplib, "SMTP", FauxSMTP)
    mail._envoyer("test", "<p>x</p>")
    assert appels == [("connexion", "smtp.gmail.com", 587), ("starttls",),
                      ("login", "astreinte@gmail.com", "abcd efgh"), ("envoi", "test")]
    # sans secret monté : variable d'environnement, puis rien
    os.remove(secrets / "llm_cle")
    monkeypatch.setenv("LLM_CLE_API", "depuis-env")
    assert config.secret("llm_cle") == "depuis-env"


def test_format_openai(monkeypatch):
    vu = {}

    class Reponse:
        status_code, text = 200, "{}"
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": '{"cause": "c", "action": "aucune"}'}}]}

    def faux_post(url, headers, json, timeout):
        vu.update(url=url, headers=headers, corps=json)
        return Reponse()
    monkeypatch.setattr(llm.httpx, "post", faux_post)
    llm.demande_openai([{"role": "user", "content": "x"}], "qwen", 0.1, "http://vllm:8000/", "cle")
    assert vu["url"] == "http://vllm:8000/v1/chat/completions" and vu["headers"] == {"Authorization": "Bearer cle"}
    assert vu["corps"]["response_format"] == {"type": "json_object"}


def test_format_openai_sans_mode_json(monkeypatch):
    """Moteur qui refuse response_format (400) : on relance sans l'option."""
    corps_envoyes = []

    class Reponse:
        def __init__(self, statut, texte):
            self.status_code, self.text = statut, texte
        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.text)
        def json(self):
            return {"choices": [{"message": {"content": '{"cause": "c", "action": "aucune"}'}}]}

    def faux_post(url, headers, json, timeout):
        corps_envoyes.append(dict(json))
        if "response_format" in json:
            return Reponse(400, '{"error": "response_format is not supported for this model"}')
        return Reponse(200, "{}")
    monkeypatch.setattr(llm.httpx, "post", faux_post)
    assert llm.demande_openai([], "openai.gpt-oss-20b-1:0", 0.1, "https://bedrock-runtime.us-west-2.amazonaws.com/openai", "k") == '{"cause": "c", "action": "aucune"}'
    assert "response_format" in corps_envoyes[0] and "response_format" not in corps_envoyes[1]


def test_reponse_avec_raisonnement():
    """gpt-oss sur Bedrock renvoie son raisonnement dans le contenu, avant le JSON : seul le JSON est gardé."""
    from app.llm import sans_raisonnement
    brut = ('<reasoning>We need JSON {"cause": "...", "action": "..."}. The image tag does not exist.</reasoning>'
            '{"cause": "image introuvable", "action": "revenir_version_precedente"}')
    assert json.loads(sans_raisonnement(brut)) == {"cause": "image introuvable", "action": "revenir_version_precedente"}
    assert sans_raisonnement('Voici : {"cause": "a", "action": "aucune", "parametres": {"x": 1}} fin') == \
        '{"cause": "a", "action": "aucune", "parametres": {"x": 1}}'
    assert sans_raisonnement('{"cause": "a", "action": "aucune"}') == '{"cause": "a", "action": "aucune"}'


def test_mode_json_casse_relance_sans(monkeypatch):
    """Cas réel gpt-oss sur Bedrock : avec response_format, le contenu final est {"{"} ; on relance sans l'option."""
    corps_envoyes = []
    bon = '<reasoning>ok</reasoning>{"cause": "image introuvable", "action": "revenir_version_precedente"}'

    class Reponse:
        status_code, text = 200, "{}"
        def __init__(self, contenu):
            self.contenu = contenu
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": self.contenu}}]}

    def faux_post(url, headers, json, timeout):
        corps_envoyes.append(dict(json))
        return Reponse('<reasoning>We need JSON.</reasoning>{"{"}' if "response_format" in json else bon)
    monkeypatch.setattr(llm.httpx, "post", faux_post)
    texte = llm.demande_openai([], "openai.gpt-oss-20b-1:0", 0.1, "https://bedrock-runtime.us-west-2.amazonaws.com/openai", "k")
    assert json.loads(texte)["action"] == "revenir_version_precedente" and len(corps_envoyes) == 2
    monkeypatch.setattr(llm.config, "LLM_FORMAT_JSON", False)   # LLM_FORMAT_JSON=non : un seul appel, sans l'option
    corps_envoyes.clear()
    llm.demande_openai([], "m", 0.1, "https://x/openai", "k")
    assert len(corps_envoyes) == 1 and "response_format" not in corps_envoyes[0]


def test_consignes_rappelees_en_fin_de_message(monkeypatch):
    """Les consignes sont dans le prompt système ET rappelées à la fin du message : un modèle 7B les suit mieux."""
    vus = []
    monkeypatch.setattr(llm, "_demande", lambda m, modele, t: vus.append(m) or json.dumps({"cause": "c", "action": "aucune"}))
    llm.diagnostiquer({"nom": "PodOOMKilled"}, {"limites": {}}, {"modele": "qwen2.5:7b", "temperature": 0.1,
                                                                 "consignes": "Double + 64Mi de marge."})
    assert "Double + 64Mi" in vus[0][0]["content"]
    assert vus[0][1]["content"].rstrip().endswith("Double + 64Mi de marge.")
    vus.clear()
    llm.diagnostiquer({"nom": "X"}, {}, {"modele": "m", "temperature": 0.1, "consignes": ""})
    assert "CONSIGNES" not in vus[0][1]["content"]


def test_gpt6_sans_raisonnement(monkeypatch):
    """GPT-6 refuse température et outils quand il raisonne : l'agent coupe le raisonnement, pour ces modèles seulement."""
    from app import config, enquete
    assert llm.options_raisonnement("gpt-6-luna") == llm.options_raisonnement("openai/gpt-5.6-luna") == {"reasoning_effort": "none"}
    assert llm.options_raisonnement("gpt-5.4-mini") == llm.options_raisonnement("openai.gpt-oss-20b-1:0") == {}
    monkeypatch.setattr(config, "secret", lambda nom: "cle")
    m = enquete.modele({"llm_api": "openai", "modele": "gpt-6-luna", "temperature": 0.1, "llm_url": "https://api.openai.com"})
    assert m.reasoning_effort == "none" and m.temperature == 0.1 and m.use_responses_api is False


def test_conclusion_en_francais_sans_la_reflexion():
    from app.enquete import conclusion
    attendu = "La cause est que le conteneur « stress » a dépassé la limite de mémoire allouée (32Mi). Le fait est confirmé par la description du pod."
    # cas réel : réflexion en anglais, sans balises, collée à la réponse
    brut = ("We see revision 4 has pods_prets 0. The pod is OOMKilled. The limit is 32Mi. The stress image likely uses memory. "
            "We can also check events for OOM. Already see OOMKilled. So cause: container exceeded memory limit of 32Mi. "
            "Provide proof: pod description shows OOMKilled and memory limit 32Mi.")
    assert conclusion(brut + attendu) == attendu
    assert conclusion(brut + "**CONCLUSION :** " + attendu) == attendu
    assert conclusion("I must start with CONCLUSION : then two sentences. CONCLUSION : " + attendu) == attendu
    assert conclusion("<think>We need…</think>" + attendu) == attendu == conclusion(attendu)
    assert conclusion("The pod is OOMKilled.") == "The pod is OOMKilled."      # rien en français : on garde le texte
