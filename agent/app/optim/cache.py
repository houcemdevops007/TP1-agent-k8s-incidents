"""Pratique 1 — cache sémantique : la même panne, sur un autre pod, ne mérite pas une deuxième enquête.

Deux contrôles, dans cet ordre :
  1. les FAITS DÉCISIFS sont identiques (alerte, Deployment, images, limites, raisons, versions connues, réglages) : comparaison exacte ;
  2. le TEXTE (événements, logs) est proche : comparaison par le sens, avec les embeddings du TP3.
Le sens seul ne suffit pas : « nginx:1.27 » et « nginx:1.28 » ont presque le même vecteur, et la correction n'est pas la même.
La réponse du cache repasse toujours par les garde-fous et par l'accord humain.
"""
import hashlib
import json
import os

import httpx

from .. import config, runbooks
from . import allegement, base, mesures

SEUIL = float(os.environ.get("CACHE_SEUIL", "0.92"))
HEURES = int(os.environ.get("CACHE_HEURES", "24"))
RECIDIVE_MIN = 30           # la panne revient moins de 30 min après l'action : la réponse gardée n'était pas la bonne


def cle(alerte: str, faits: dict, r: dict) -> str:
    """Tout ce qui changerait la correction. Un seul écart et la clé n'est plus la même."""
    conteneurs = [[c.get("nom"), c.get("image"), (c.get("en_attente") or {}).get("raison"), (c.get("dernier_arret") or {}).get("raison"),
                   (c.get("dernier_arret") or {}).get("code_sortie")] for c in faits.get("conteneurs") or []]
    # un pod qui redémarre passe sans cesse de CrashLoopBackOff à Running : cet état d'attente n'est pas un fait décisif
    for c in conteneurs:
        c[2] = None if c[2] == "CrashLoopBackOff" else "image" if c[2] in ("ImagePullBackOff", "ErrImagePull") else c[2]
    decisif = [alerte, faits.get("namespace"), faits.get("objet"), faits.get("nom"), faits.get("deployment"), conteneurs, faits.get("limites"),
               [v.get("images") for v in faits.get("revisions") or []],
               [r.get(k) for k in ("consignes", "modele", "memoire_max_mi", "rag_actif", "mcp_actif")]]
    return hashlib.sha256(json.dumps(decisif, sort_keys=True, default=str).encode()).hexdigest()


def texte(faits: dict) -> str:
    """Événements et logs, sans les dates ni les identifiants."""
    return allegement.normaliser("\n".join([*(faits.get("evenements") or []), allegement.logs(faits.get("logs") or "")])).strip()[:4000]


def vectoriser(t: str, r: dict) -> list[float]:
    conf = config.integration_rag()
    rep = httpx.post(f"{runbooks.adresse_embeddings(conf, r).rstrip('/')}/api/embed", timeout=30,
                     json={"model": conf["modele_embedding"], "input": ["search_document: " + t]})
    rep.raise_for_status()
    return rep.json()["embeddings"][0]


def chercher(alerte: str, faits: dict, r: dict) -> tuple[dict | None, str]:
    """(entrée, remarque). L'entrée contient le diagnostic et les faits que le modèle avait lus."""
    if faits.get("erreur") or not faits.get("conteneurs"):
        return None, "faits incomplets"            # deux pods illisibles se ressemblent, leurs pannes non ; un Service ou un volume a trop peu de faits
    t, c = texte(faits), cle(alerte, faits, r)
    with base.cnx() as b:
        if b.execute("DELETE FROM cache WHERE cle = %s AND appliquee > now() - make_interval(mins => %s)", (c, RECIDIVE_MIN)).rowcount:
            mesures.compter("cache_recidive")
            return None, "la panne est revenue après l'action : nouvelle enquête"
        recentes = "FROM cache WHERE cle = %s AND cree > now() - make_interval(hours => %s)"
        l = b.execute(f"SELECT diagnostic, vus, origine, 1.0 {recentes} AND texte = %s ORDER BY cree DESC LIMIT 1", (c, HEURES, t)).fetchone()
        if not l and b.execute(f"SELECT 1 {recentes} LIMIT 1", (c, HEURES)).fetchone():
            try:
                v = str(vectoriser(t, r))
                l = b.execute(f"SELECT diagnostic, vus, origine, 1 - (vecteur <=> %s::vector) {recentes} AND vecteur IS NOT NULL ORDER BY vecteur <=> %s::vector LIMIT 1",
                              (v, c, HEURES, v)).fetchone()
            except (httpx.HTTPError, KeyError, ValueError):
                pass                               # pas d'embeddings : seul un texte identique est accepté
    if l and l[3] >= SEUIL:
        mesures.compter("cache_trouve")
        return {"diagnostic": l[0], "vus": l[1], "origine": l[2], "score": round(l[3], 3)}, ""
    mesures.compter("cache_absent")
    return None, f"texte trop différent ({l[3]:.2f} < {SEUIL})" if l else "panne jamais vue"


def ranger(alerte: str, faits: dict, vus: dict, d: dict, r: dict, origine: str) -> None:
    """Seulement un diagnostic que les garde-fous ont accepté."""
    if d.get("refus") or faits.get("erreur") or not faits.get("conteneurs"):
        return
    t = texte(faits)
    try:
        v = str(vectoriser(t, r))
    except (httpx.HTTPError, KeyError, ValueError):
        v = None
    garde = {k: d.get(k) for k in ("cause", "explication", "action", "parametres", "commande_manuelle", "runbook")}
    with base.cnx() as b:
        b.execute("DELETE FROM cache WHERE cree < now() - make_interval(hours => %s)", (HEURES,))
        b.execute("INSERT INTO cache (cle, texte, vecteur, diagnostic, vus, origine) VALUES (%s, %s, %s::vector, %s, %s, %s)",
                  (cle(alerte, faits, r), t, v, json.dumps(garde, ensure_ascii=False), json.dumps(vus, ensure_ascii=False, default=str), origine))


def appliquer(origine: str) -> None:
    """L'action vient d'être appliquée : si la panne revient vite, cette réponse ne servira plus."""
    with base.cnx() as b:
        b.execute("UPDATE cache SET appliquee = now() WHERE origine = %s", (origine,))


def oublier(origine: str) -> None:
    """Un humain a refusé ou mal noté le diagnostic : ne plus jamais le resservir."""
    with base.cnx() as b:
        b.execute("DELETE FROM cache WHERE origine = %s", (origine,))
