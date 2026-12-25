"""Ce que les optimisations rapportent : /optimisations (page) et /api/optimisations (JSON)."""
import html
import time

from .. import config, store
from . import OPTIONS, actives, base, file

PERIODE_S = 7 * 86400


def etat() -> dict:
    """Les sept derniers jours, lus dans les fiches des incidents : les chiffres survivent à un redémarrage."""
    recents = [i for i in store.tous() if i.trace.get("consommation") and time.time() - i.debut < PERIODE_S]
    par = {}
    for i in recents:
        for l in i.trace["consommation"]["detail"]:
            t = par.setdefault((l["etape"], l["modele"]), dict.fromkeys(("appels", "entree", "cache", "sortie", "duree_s", "cout"), 0))
            t["appels"] += 1
            for k in ("entree", "cache", "sortie", "duree_s", "cout"):
                t[k] = round(t[k] + l[k], 6)
    caches = [i for i in recents if i.trace.get("cache")]
    pleins = [i for i in recents if not i.trace.get("cache")]
    moyenne = lambda k: sum(i.trace["consommation"][k] for i in pleins) / len(pleins) if pleins else 0
    on = actives()
    return {"options": {n: {"active": n in on, "role": r} for n, r in OPTIONS.items()}, "postgres": bool(base.url()),
            "moteur": config.reglages()["llm_url"], "incidents": len(recents), "servis_par_le_cache": len(caches),
            "moyenne_par_enquete": {k: round(moyenne(k), 6) for k in ("appels", "entree", "sortie", "duree_s", "cout")},
            "evite_par_le_cache": {k: round(moyenne(k) * len(caches), 6) for k in ("entree", "sortie", "duree_s", "cout")},
            "depenses": sorted(({"etape": e, "modele": m, **t} for (e, m), t in par.items()), key=lambda t: (-t["cout"], -t["duree_s"])),
            "file": file.etat() if "file" in on else None}


def html_table(entetes: list[str], lignes: list[list]) -> str:
    cellule = lambda v: f"{v:,.5f}".rstrip("0").rstrip(".").replace(",", " ") if isinstance(v, float) else f"{v:,}".replace(",", " ") if isinstance(v, int) else html.escape(str(v))
    return ("<table><tr>" + "".join(f"<th>{html.escape(e)}</th>" for e in entetes) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{cellule(v)}</td>" for v in l) + "</tr>" for l in lignes) + "</table>")


def html_page() -> str:
    e = etat()
    m, g = e["moyenne_par_enquete"], e["evite_par_le_cache"]
    options = html_table(["Option", "État", "Ce qu'elle fait"], [[n, "active" if o["active"] else "éteinte", o["role"]] for n, o in e["options"].items()])
    depenses = html_table(["Étape", "Modèle", "Appels", "Tokens lus", "dont en cache", "Tokens écrits", "Secondes", "Coût ($)"],
                          [[d[k] for k in ("etape", "modele", "appels", "entree", "cache", "sortie", "duree_s", "cout")] for d in e["depenses"]]) if e["depenses"] else "<p>Aucun incident analysé pour l'instant.</p>"
    attente = f"<p>File d'attente : {e['file']['longueur']} alerte(s), {e['file']['ouvriers']} ouvrier(s).</p>" if e["file"] else ""
    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Optimisations de l'agent</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:1000px;margin:32px auto;padding:0 16px;color:#1d2733}}h1{{font-size:26px}}h2{{font-size:19px;margin-top:32px}}
table{{border-collapse:collapse;width:100%;display:block;overflow-x:auto}}th,td{{text-align:left;padding:8px 14px 8px 0;border-bottom:1px solid #d8dee5;vertical-align:top}}th{{font-weight:600}}</style></head><body>
<h1>Ce que consomme l'agent, sur 7 jours</h1>
<p>{e['incidents']} incident(s) analysé(s), dont {e['servis_par_le_cache']} servi(s) par le cache. Moteur : {html.escape(e['moteur'])}.</p>
<p>Une enquête complète coûte en moyenne {m['entree']:.0f} tokens lus, {m['sortie']:.0f} écrits, {m['duree_s']:.0f} s de modèle et {m['cout']:.5f} $.
Le cache a évité {g['entree'] + g['sortie']:.0f} tokens, {g['duree_s']:.0f} s et {g['cout']:.5f} $.</p>{attente}
<h2>Qui dépense quoi</h2>{depenses}<h2>Options</h2>{options}</body></html>"""
