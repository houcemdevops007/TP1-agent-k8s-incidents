"""Étape 4.6 — mémoire des incidents (SQLite) : un incident = une alerte (fingerprint)."""
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field

from . import config

_verrou = threading.Lock()


@dataclass
class Incident:
    empreinte: str                 # fingerprint de l'alerte Alertmanager
    alerte: str
    namespace: str
    pod: str
    debut: float = field(default_factory=time.time)
    etat: str = "en_analyse"       # en_analyse, ouvert, action_appliquee, refuse, resolu
    diagnostic: dict = field(default_factory=dict)
    jeton: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    action_appliquee: str = ""
    fin: float = 0.0
    # fiche incident de la console : chaque étape horodatée, et ce que le modèle a vraiment reçu et répondu
    chronologie: list = field(default_factory=list)   # [{"t", "etape", "detail"}]
    trace: dict = field(default_factory=dict)          # faits, prompt, réponses brutes, durée
    decision: dict = field(default_factory=dict)       # {"decision": approuvee|refusee, "par", "raison", "t"}
    avis: dict = field(default_factory=dict)           # {"note": 1|-1, "vraie_cause", "action_attendue", "t"}
    objet: str = "Pod"             # type de l'objet en cause ; son nom est dans « pod », quel que soit le type

    @property
    def cible(self) -> str:
        """Ce qu'on affiche : « demo/web-abc » pour un pod, « Service demo/boutique » ou « Node srv-1 » pour le reste."""
        nom = f"{self.namespace}/{self.pod}" if self.namespace else self.pod
        return nom if self.objet == "Pod" else f"{self.objet} {nom}"

    def noter(self, etape: str, detail: str = "") -> None:
        self.chronologie.append({"t": time.time(), "etape": etape, "detail": detail})


def _cnx() -> sqlite3.Connection:
    c = sqlite3.connect(config.BASE_SQLITE)
    c.execute("CREATE TABLE IF NOT EXISTS incidents (empreinte TEXT PRIMARY KEY, donnees TEXT)")
    return c


def sauver(inc: Incident) -> None:
    with _verrou, _cnx() as c:
        c.execute("INSERT OR REPLACE INTO incidents VALUES (?, ?)", (inc.empreinte, json.dumps(asdict(inc))))


def lire(empreinte: str) -> Incident | None:
    with _verrou, _cnx() as c:
        ligne = c.execute("SELECT donnees FROM incidents WHERE empreinte = ?", (empreinte,)).fetchone()
    return Incident(**json.loads(ligne[0])) if ligne else None


def tous() -> list[Incident]:
    with _verrou, _cnx() as c:
        lignes = c.execute("SELECT donnees FROM incidents").fetchall()
    return sorted((Incident(**json.loads(l[0])) for l in lignes), key=lambda i: i.debut, reverse=True)
