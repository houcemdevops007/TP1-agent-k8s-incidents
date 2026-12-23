"""TP3 dans l'agent — chaque incident devient une trace Langfuse : enquête, diagnostic, avis humain. Désactivé par défaut."""
import contextlib
import logging
import re

from . import config

# La bibliothèque langfuse est importée dans _client : tant que le module est désactivé, l'agent ne la charge pas.

log = logging.getLogger("agent")
_clients: dict = {}
DELAI_S = 5

# Les logs d'une application contiennent parfois des secrets : on les masque avant l'envoi
SECRETS = [
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|mot[_ ]de[_ ]passe)[\w-]*[\"']?\s*[=:]\s*[\"']?)[^\s\"',;&}]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[\w.~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(://[^\s:/@]+:)[^\s@]+(@)"), r"\1***\2"),
    (re.compile(r"\b(?:sk-[\w-]{16,}|AKIA[0-9A-Z]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+)"), "***"),
]


def masquer(data, **_):
    """Remplace ce qui ressemble à un secret, à tous les niveaux. Appelée par Langfuse sur chaque entrée et chaque sortie."""
    if isinstance(data, str):
        for motif, neuf in SECRETS:
            data = motif.sub(neuf, data)
        return data
    if isinstance(data, dict):
        return {k: masquer(v) for k, v in data.items()}
    return [masquer(v) for v in data] if isinstance(data, (list, tuple)) else data


def _client():
    """Le client Langfuse (carte Langfuse de la console), ou None si l'envoi des incidents n'est pas activé."""
    c = config.integration_langfuse()
    if c["incidents"] != "oui" or not c["url"]:
        return None
    acces = (c["url"].rstrip("/"), config.secret("langfuse_cle_publique"), config.secret("langfuse_cle_secrete"))
    if not all(acces):
        raise RuntimeError("clés Langfuse absentes")
    if acces not in _clients:
        from langfuse import Langfuse
        lf = Langfuse(host=acces[0], public_key=acces[1], secret_key=acces[2], mask=masquer, timeout=DELAI_S)
        lf.auth_check()                       # adresse ou clés fausses : on le sait tout de suite, et on le dit dans la fiche
        _clients[acces] = lf
    return _clients[acces]


class Suivi:
    """Ce que main.py utilise pendant une analyse. Sans client, chaque méthode ne fait rien."""
    def __init__(self, lf=None, racine=None):
        self.lf, self.racine, self.rappels, self.lien = lf, racine, [], {}
        if lf:
            from langfuse.langchain import CallbackHandler
            self.rappels = [CallbackHandler(public_key=config.secret("langfuse_cle_publique"))]      # suit la boucle LangGraph
            self.lien = {"trace_id": racine.trace_id, "url": lf.get_trace_url(trace_id=racine.trace_id)}

    def etape(self, nom: str, type_: str = "span", **contenu) -> None:
        """Ajoute une étape terminée : runbooks trouvés, diagnostic, garde-fous."""
        if self.lf:
            with contextlib.suppress(Exception):
                self.lf.start_observation(name=nom, as_type=type_, **contenu).end()

    def conclure(self, diagnostic: dict) -> None:
        if self.lf:
            with contextlib.suppress(Exception):
                self.racine.update(output={k: diagnostic.get(k) for k in ("cause", "action", "parametres", "refus")})


@contextlib.contextmanager
def incident(inc, modele: str):
    """Ouvre la trace d'un incident. Langfuse en panne ne doit jamais empêcher le diagnostic : on le note et on continue."""
    with contextlib.ExitStack() as pile:
        suivi = Suivi()
        try:
            lf = _client()
            if lf:
                from langfuse import propagate_attributes
                pile.enter_context(propagate_attributes(trace_name=inc.alerte[:200], session_id=inc.empreinte[:200], tags=["incident", modele[:200]],
                                                        user_id=config.integration_langfuse()["candidat"][:200] or None))
                racine = pile.enter_context(lf.start_as_current_observation(name="incident", as_type="agent",
                                                                            input={"alerte": inc.alerte, "cible": inc.cible}))
                suivi = Suivi(lf, racine)
        except Exception as e:
            log.warning("suivi Langfuse impossible : %s", e)
            inc.noter("suivi_indisponible", f"incident non envoyé à Langfuse : {type(e).__name__} : {str(e)[:150]}")
        yield suivi


def noter(inc, nom: str, valeur: float, commentaire: str = "") -> None:
    """Le jugement humain (décision, avis) rejoint la trace. Un même score envoyé deux fois est remplacé, pas doublé."""
    trace_id = (inc.trace.get("langfuse") or {}).get("trace_id")
    if not trace_id:
        return
    try:
        lf = _client()
        if lf:
            lf.create_score(trace_id=trace_id, score_id=f"{trace_id}-{nom}", name=nom, value=valeur, comment=masquer(commentaire) or None)
    except Exception as e:
        log.warning("score Langfuse non envoyé : %s", e)


def fermer() -> None:
    """À l'arrêt de l'agent : envoie ce qui attend encore."""
    for lf in _clients.values():
        with contextlib.suppress(Exception):
            lf.shutdown()
