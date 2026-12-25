"""Pratique 6 — la mémoire épisodique : ce qui s'est passé la dernière fois sur la même cible.

L'agent a quatre mémoires, chacune à sa place :
  court terme   les messages de l'enquête en cours, perdus à la fin
  épisodique    les incidents passés et la décision humaine (ce fichier)
  sémantique    les runbooks de l'équipe (TP3)
  procédurale   les consignes de l'équipe (page « Agent et prompt »)
"""
import time

from .. import store

JOURS = 90
NOMBRE = 2


def chercher(inc, deployment: str | None) -> list[dict]:
    """Même alerte, même cible. Seulement les incidents où un humain a tranché : un diagnostic non vérifié n'est pas un souvenir."""
    trouves = []
    for i in store.tous():                      # du plus récent au plus ancien
        d = i.diagnostic
        if i.empreinte == inc.empreinte or i.alerte != inc.alerte or i.namespace != inc.namespace or time.time() - i.debut > JOURS * 86400:
            continue
        if not deployment or d.get("deployment") != deployment:
            continue
        if i.avis.get("note") == -1 or i.decision.get("decision") == "refusee":
            vraie = i.avis.get("vraie_cause") or i.decision.get("raison") or "non précisée"
            suite = f"FAUX selon l'équipe. Leur remarque : {vraie}"
        elif i.action_appliquee and i.etat == "resolu":
            suite = f"action appliquée, alerte terminée {max(1, round((i.fin - float(i.decision.get('t') or i.debut)) / 60))} min après"
        elif i.avis.get("note") == 1:
            suite = "jugé juste par l'équipe"
        else:
            continue
        trouves.append({"date": time.strftime("%d/%m/%Y", time.localtime(i.debut)), "cause": d.get("cause"), "action": d.get("action"),
                        "parametres": d.get("parametres"), "suite": suite})
        if len(trouves) == NOMBRE:
            break
    return trouves


def pour_le_prompt(souvenirs: list[dict]) -> str:
    lignes = "\n".join(f"- {s['date']} : {s['cause']} → {s['action']} {s['parametres'] or ''} ; {s['suite']}" for s in souvenirs)
    return ("INCIDENTS DÉJÀ VUS SUR CETTE CIBLE (un indice, pas une preuve : les FAITS d'aujourd'hui passent avant, et une valeur ancienne "
            "peut ne plus convenir) :\n" + lignes)
