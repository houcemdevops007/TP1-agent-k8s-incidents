"""Pratique 13 — les alertes attendent dans PostgreSQL, un ouvrier les traite une par une.

Avant : chaque alerte lançait aussitôt son analyse, en mémoire. Dix pods en panne = dix analyses en même temps sur un Ollama sans GPU,
qui dépassent toutes leur délai. Et un redémarrage de l'agent perdait les analyses en cours.

Un ouvrier réserve une ligne avec un verrou consultatif, tenu par SA connexion. Le pod meurt ? La connexion tombe, PostgreSQL rend le verrou,
et la ligne est reprise par le suivant. Aucun délai d'expiration à régler, et plusieurs réplicas peuvent travailler ensemble.
"""
import json
import logging
import os
import threading

from .. import store
from . import base, mesures

log = logging.getLogger("agent")
OUVRIERS = int(os.environ.get("FILE_OUVRIERS", "1"))
ESSAIS_MAX = 3
ESPACE = 7002                     # premier numéro du verrou : réservé à cette file
_reveil, _arret = threading.Event(), threading.Event()


def ajouter(empreinte: str, alerte: dict) -> None:
    priorite = {"critical": 0, "warning": 1}.get(alerte.get("labels", {}).get("severity"), 2)
    with base.cnx() as c:
        c.execute("INSERT INTO file (empreinte, priorite, alerte) VALUES (%s, %s, %s) ON CONFLICT (empreinte) DO NOTHING",
                  (empreinte, priorite, json.dumps(alerte, ensure_ascii=False)))
    _reveil.set()


def prendre(c) -> tuple[int, str, dict] | None:
    """La plus grave d'abord, puis la plus ancienne. c : la connexion de l'ouvrier, en autocommit, qui portera le verrou."""
    for id_, in c.execute("SELECT id FROM file ORDER BY priorite, cree LIMIT 20").fetchall():
        if not c.execute("SELECT pg_try_advisory_lock(%s, %s)", (ESPACE, id_ % 2**31)).fetchone()[0]:
            continue                                          # un autre ouvrier s'en occupe
        ligne = c.execute("UPDATE file SET essais = essais + 1 WHERE id = %s RETURNING empreinte, alerte, essais", (id_,)).fetchone()
        if ligne and ligne[2] <= ESSAIS_MAX:
            return id_, ligne[0], ligne[1]
        if ligne:                                             # trois arrêts brutaux sur la même alerte : elle fait peut-être tomber l'agent
            log.error("analyse de %s abandonnée après %d essais", ligne[0], ESSAIS_MAX)
            mesures.compter("file_abandon")
        finir(c, id_)
    return None


def finir(c, id_: int) -> None:
    c.execute("DELETE FROM file WHERE id = %s", (id_,))
    c.execute("SELECT pg_advisory_unlock(%s, %s)", (ESPACE, id_ % 2**31))


def etat() -> dict:
    with base.cnx() as c:
        lignes = c.execute("SELECT empreinte, priorite, extract(epoch FROM now() - cree)::int, essais FROM file ORDER BY priorite, cree").fetchall()
    return {"ouvriers": OUVRIERS, "longueur": len(lignes), "alertes": [dict(zip(("empreinte", "priorite", "attente_s", "essais"), l)) for l in lignes]}


def _traiter(c, analyser) -> bool:
    suivante = prendre(c)
    if not suivante:
        return False
    id_, empreinte, alerte = suivante
    try:
        inc = store.lire(empreinte)
        if not inc or inc.etat != "en_analyse":               # terminée pendant l'attente, ou déjà analysée avant un arrêt : rien à dépenser
            mesures.compter("file_deja_traitee")
        else:
            analyser(empreinte, alerte)
    except Exception:
        log.exception("analyse de %s interrompue", empreinte)
    finir(c, id_)
    return True


def _ouvrier(analyser) -> None:
    while not _arret.is_set():
        try:
            import psycopg
            with psycopg.connect(base.url(), autocommit=True, connect_timeout=6, keepalives_idle=30) as c:
                while not _arret.is_set():
                    if not _traiter(c, analyser):
                        _reveil.wait(5)
                        _reveil.clear()
        except Exception as e:                                # base coupée : on se reconnecte, les lignes sont toujours là
            log.warning("file : %s", e)
            _arret.wait(5)


def demarrer(analyser) -> None:
    _arret.clear()
    for i in range(OUVRIERS):
        threading.Thread(target=_ouvrier, args=(analyser,), name=f"ouvrier-{i}", daemon=True).start()


def arreter() -> None:
    _arret.set()
    _reveil.set()
