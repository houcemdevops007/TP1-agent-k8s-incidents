"""Génère index.html : tp/source.html + lecture guidée du code (tp/explications.py)."""
import ast
import html
import pathlib
import sys

RACINE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE / "tp"))
from explications import EXPLICATIONS, RAPPELS_PYTHON  # noqa: E402

ORDRE = ["config.py", "store.py", "k8s.py", "enquete.py", "runbooks.py", "suivi.py", "llm.py", "mail.py", "main.py"]


def noeuds(source: str) -> dict:
    """nom → (première ligne, dernière ligne) de chaque définition de premier niveau."""
    arbre = ast.parse(source)
    res, entete_fin = {}, 0
    for i, n in enumerate(arbre.body):
        debut = min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])])
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            res[n.name] = (debut, n.end_lineno)
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            cible = n.targets[0] if isinstance(n, ast.Assign) else n.target
            res[ast.unparse(cible)] = (debut, n.end_lineno)
        if isinstance(n, (ast.Import, ast.ImportFrom)) or (i == 0 and isinstance(n, ast.Expr)):
            if entete_fin == 0 or debut <= entete_fin + 2:
                entete_fin = n.end_lineno
    res["@entete"] = (1, entete_fin)
    return res


def bloc_code(lignes: list[str], debut: int, fin: int) -> str:
    texte = "\n".join(lignes[debut - 1:fin]).rstrip()
    return f'<div class="bloc"><pre><code>{html.escape(texte)}</code></pre></div>'


def lecture_guidee() -> str:
    sortie = ['<div class="rappels"><h4>Rappels Python utiles pour lire le code</h4>', RAPPELS_PYTHON, "</div>"]
    for f in ORDRE:
        source = (RACINE / "agent/app" / f).read_text()
        lignes = source.splitlines()
        defs = noeuds(source)
        exp = EXPLICATIONS[f]
        couverts = set()
        parties = []
        for m in exp["morceaux"]:
            d, _ = defs[m["de"]]
            _, a = defs[m.get("a", m["de"])]
            couverts.update(n for n, (x, y) in defs.items() if x >= d and y <= a)
            parties.append(
                f'<div class="morceau"><div class="lignes">lignes {d} à {a}</div>{bloc_code(lignes, d, a)}'
                f'<div class="explication">{m["texte"]}</div></div>'
            )
        oublies = set(defs) - couverts
        if oublies:
            raise SystemExit(f"{f} : définitions sans explication : {sorted(oublies)}")
        sortie.append(
            f'<details class="fichier"><summary>agent/app/{f} <span>— {len(lignes)} lignes</span></summary>'
            f'<div class="contenu"><p class="role"><b>Rôle du fichier.</b> {exp["role"]}</p>{"".join(parties)}</div></details>'
        )
    return "\n".join(sortie)


source = (RACINE / "tp/source.html").read_text()
(RACINE / "index.html").write_text(source.replace("{{fichiers}}", lecture_guidee()))
print("index.html généré")

# Annexe Bedrock : même style (en-tête et script de source.html), contenu de tp/bedrock.frag.html.
debut, fin = source.index('<header class="tete">'), source.index("<script>")
tete = source[:debut].replace("<title>TP — Agent IA d'incidents Kubernetes</title>",
                              "<title>TP — L'agent d'incidents avec Amazon Bedrock</title>")
script = source[fin:].replace("var cle='tp1-agent-k8s-incidents'", "var cle='tp1-agent-k8s-incidents-bedrock'")
assert tete != source[:debut] and script != source[fin:], "repères de source.html introuvables"
(RACINE / "bedrock.html").write_text(tete + (RACINE / "tp/bedrock.frag.html").read_text() + "\n\n" + script)
print("bedrock.html généré")

# TP7 : l'atelier d'optimisation, même style, contenu de tp/optimisation.frag.html.
tete7 = tete.replace("L'agent d'incidents avec Amazon Bedrock", "TP7 : optimiser l'agent IA et n8n")
(RACINE / "optimisation.html").write_text(tete7 + (RACINE / "tp/optimisation.frag.html").read_text() + "\n\n" + script.replace("-bedrock'", "-optimisation'"))
print("optimisation.html généré")
