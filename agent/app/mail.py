"""Étape 4.4 — emails HTML envoyés à l'astreinte (Mailpit dans le TP)."""
import html
import smtplib
import time
from email.message import EmailMessage

from . import config
from .store import Incident

_STYLE = "font-family:Arial,sans-serif;font-size:14px;color:#1f2933;max-width:680px"


def _envoyer(sujet: str, corps_html: str) -> None:
    msg = EmailMessage()
    r = config.reglages()
    msg["From"] = r["mail_expediteur"]
    msg["To"] = r["mail_destinataire"]
    msg["Subject"] = sujet
    msg.set_content("Ouvrez ce message dans un client qui affiche le HTML.")
    msg.add_alternative(f'<div style="{_STYLE}">{corps_html}</div>', subtype="html")
    with smtplib.SMTP(r["smtp_hote"], int(r["smtp_port"]), timeout=15) as s:
        if r["smtp_tls"]:                 # chiffrement STARTTLS (obligatoire chez Gmail, Office 365…)
            s.starttls()
        if r["smtp_utilisateur"]:         # authentification ; Mailpit n'en demande pas
            s.login(r["smtp_utilisateur"], config.secret("smtp_mot_de_passe"))
        s.send_message(msg)


def _e(t) -> str:
    return html.escape(str(t))


def _duree(secondes: float) -> str:
    m, s = divmod(int(secondes), 60)
    return f"{m} min {s:02d} s" if m else f"{s} s"


def incident_ouvert(inc: Incident, faits: dict) -> None:
    d = inc.diagnostic
    lien = f"{config.URL_PUBLIQUE}/approuver/{inc.empreinte}?jeton={inc.jeton}"
    if d.get("action") and d["action"] != "aucune" and not d.get("refus"):
        bouton = (f'<p><a href="{lien}" style="background:#0b6e4f;color:#fff;padding:10px 16px;'
                  f'text-decoration:none;border-radius:4px">Appliquer : {_e(d["action"])} {_e(d.get("parametres", {}))}</a></p>'
                  f'<p style="color:#52606d">Lien valable {config.VALIDITE_APPROBATION_S // 60} min, utilisable une fois.</p>')
    elif d.get("refus"):
        bouton = f'<p><b>Action proposée refusée par les garde-fous :</b> {_e(d["refus"])}</p>'
    else:
        bouton = "<p><b>Aucune action automatique possible :</b> une intervention humaine est nécessaire.</p>"
    conteneurs = "".join(
        f"<li>{_e(c['nom'])} — redémarrages : {c['redemarrages']}"
        f"{' — ' + _e(c['en_attente']['raison']) if c.get('en_attente') else ''}"
        f"{' — dernier arrêt : ' + _e(c['dernier_arret']['raison']) if c.get('dernier_arret') else ''}</li>"
        for c in faits.get("conteneurs", [])
    )
    # TP2 : le chemin suivi par l'agent, seulement si l'enquête MCP est activée
    appels = [x for x in inc.trace.get("enquete", {}).get("evenements", []) if x["type"] == "appel"]
    enquete = ("<h3>Enquête de l'agent (outils MCP)</h3><ol>" + "".join(
        f"<li>{_e(x['outil'])}({_e(', '.join(f'{k}={v}' for k, v in x['arguments'].items()))})</li>" for x in appels) + "</ol>") if appels else ""
    extraits = inc.trace.get("runbooks") or []   # TP3 : seulement si le RAG est activé
    consultes = ""
    if extraits:
        cite = d.get("runbook")
        consultes = (f"<h3>Runbooks de l'équipe</h3><p><b>Suivi par l'agent :</b> {_e(cite or 'aucun')}</p><ul>"
                     + "".join(f"<li>{_e(x['source'])} — {_e(x['section'])}</li>" for x in extraits) + "</ul>")
    _envoyer(
        f"[INCIDENT] {inc.alerte} — {inc.cible}",
        f"<h2 style='color:#b42318'>Incident détecté : {_e(inc.alerte)}</h2>"
        f"<p><b>{'Pod' if inc.objet == 'Pod' else 'Objet'} :</b> {_e(inc.cible)} · <b>Deployment :</b> {_e(faits.get('deployment') or '—')}</p>"
        f"<h3>Diagnostic de l'agent</h3><p><b>Cause probable :</b> {_e(d.get('cause', '?'))}</p>"
        f"<p>{_e(d.get('explication', ''))}</p>"
        f"<p><b>Confiance :</b> {_e(d.get('confiance', '?'))}</p>"
        f"{bouton}{enquete}{consultes}"
        f"<h3>Commande manuelle</h3><pre style='background:#f0f4f8;padding:8px'>{_e(d.get('commande_manuelle', ''))}</pre>"
        f"<h3>Faits observés</h3><ul>{conteneurs}</ul>"
        f"<pre style='background:#f0f4f8;padding:8px;white-space:pre-wrap'>{_e(chr(10).join(faits.get('evenements', [])))}</pre>"
        f"<h3>Dernières lignes de logs</h3><pre style='background:#f0f4f8;padding:8px;white-space:pre-wrap'>{_e(faits.get('logs', '')[-1500:])}</pre>",
    )


def _describe(inc: Incident) -> str:
    """La première commande à lancer à la main. Un certificat n'est pas un objet Kubernetes : on regarde le Service qui le présente."""
    ns = f" -n {inc.namespace}" if inc.namespace else ""
    return f"kubectl{ns} describe {'service' if inc.objet == 'Certificat' else inc.objet.lower()} {inc.pod}"


def analyse_impossible(inc: Incident, erreur: str) -> None:
    _envoyer(
        f"[INCIDENT] {inc.alerte} — {inc.cible} (analyse IA indisponible)",
        f"<h2 style='color:#b42318'>Incident détecté : {_e(inc.alerte)}</h2>"
        f"<p>L'agent n'a pas pu produire de diagnostic : {_e(erreur)}</p>"
        f"<p>Commencez par : <code>{_e(_describe(inc))}</code></p>",
    )


def action_appliquee(inc: Incident, resultat: str) -> None:
    _envoyer(
        f"[ACTION] {inc.alerte} — {inc.cible}",
        f"<h2 style='color:#9a6700'>Action appliquée</h2><p>{_e(resultat)}</p>"
        "<p>L'agent attend maintenant que l'alerte se résolve dans Prometheus.</p>",
    )


def incident_resolu(inc: Incident) -> None:
    action = inc.action_appliquee or "aucune action de l'agent"
    _envoyer(
        f"[RÉSOLU] {inc.alerte} — {inc.cible}",
        f"<h2 style='color:#0b6e4f'>Incident résolu</h2>"
        f"<p><b>Durée :</b> {_duree((inc.fin or time.time()) - inc.debut)}</p>"
        f"<p><b>Cause retenue :</b> {_e(inc.diagnostic.get('cause', '?'))}</p>"
        f"<p><b>Action :</b> {_e(action)}</p>",
    )
