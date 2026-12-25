"""Les pannes du TP2 : le vrai client Kubernetes parle à un faux serveur d'API, qui garde les objets et applique les droits."""
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import kubernetes
import pytest
import yaml
from cryptography import x509

from console import pannes, pannes_objets as po

CLE_JETON = "authorization"
MANIFESTES = Path(__file__).resolve().parents[2] / "manifests"


def droits() -> list[tuple]:
    r = []
    for f in ("05-console.yaml", "08-console-pannes.yaml"):
        for d in yaml.safe_load_all((MANIFESTES / f).read_text()):
            if d and d["kind"] in ("Role", "ClusterRole"):
                r += [(d["metadata"].get("namespace", ""), x) for x in d["rules"]]
    return r


def fusion(a, b):
    for k, v in b.items():
        a[k] = fusion(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a


@pytest.fixture
def api(monkeypatch):
    objets, appels, regles = {}, [], droits()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def traiter(self):
            assert self.headers["Authorization"] == "Bearer jeton"
            corps = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
            m = re.match(r"/apis?/(?:([a-z0-9.]+)/)?v1/(?:namespaces/([a-z-]+)/)?([a-z]+)(?:/([a-z-]+))?$", self.path)
            groupe, ns, type_, nom = m[1] or "", m[2] or "", m[3], m[4]
            verbe = {"GET": "get", "POST": "create", "PATCH": "patch", "DELETE": "delete"}[self.command]
            appels.append((verbe, type_, nom or corps["metadata"]["name"]))
            if not any(n == ns and groupe in x["apiGroups"] and type_ in x["resources"] and verbe in x["verbs"] and (not x.get("resourceNames") or nom in x["resourceNames"]) for n, x in regles):
                return self.rendre(403, {})
            cle = (ns, type_, nom or corps["metadata"]["name"])
            if verbe == "create":
                if cle in objets:
                    return self.rendre(409, {})
                objets[cle] = corps
            elif cle not in objets:
                return self.rendre(404, {})
            if verbe == "patch":
                assert self.headers["Content-Type"] == "application/merge-patch+json"
                fusion(objets[cle], corps)
            self.rendre(200, objets.pop(cle) if verbe == "delete" else objets[cle])

        def rendre(self, code, o):
            d = json.dumps(o).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)  # noqa: E702
        do_GET = do_POST = do_PATCH = do_DELETE = traiter

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    c = kubernetes.client.Configuration(); c.host = f"http://127.0.0.1:{s.server_port}"; c.proxy = None; c.api_key = {CLE_JETON: "Bearer jeton"}  # noqa: E702
    monkeypatch.setattr(kubernetes.client.Configuration, "_default", c)
    yield objets, appels
    s.shutdown()


@pytest.mark.parametrize("cle, apres", [("service", "saine"), ("pvc", "absente"), ("quota", None), ("tache", "absente"), ("noeud", "absente"), ("certificat", "saine")])
def test_casser_deux_fois_puis_reparer_avec_les_droits_du_manifeste(api, cle, apres):
    objets, _ = api
    assert po.etat(cle)["etat"] == "absente"
    assert "rien à réparer" in po.reparer(cle)
    pannes.casser(cle)
    assert pannes.etat(cle)["etat"] == "en_panne"
    pannes.casser(cle)                                   # déjà installée : pas d'erreur
    assert pannes.etat(cle)["etat"] == "en_panne"
    pannes.reparer(cle)
    if apres:
        assert pannes.etat(cle)["etat"] == apres
    if apres == "absente":
        assert not objets
    if cle == "quota":                                   # 4 voulus + 1 pendant la mise à jour
        assert int(objets[("demo-quota", "resourcequotas", "limite-equipe")]["spec"]["hard"]["pods"]) >= 5
    if apres == "saine":                                 # réparée, puis recassée
        pannes.casser(cle)
        assert pannes.etat(cle)["etat"] == "en_panne"


def test_certificat_lisible_et_date_juste(api):
    objets, appels = api
    po.casser("certificat")
    c = x509.load_pem_x509_certificate(base64.b64decode(objets[("demo", "secrets", "vitrine-tls")]["data"]["tls.crt"]))
    assert 4 <= (c.not_valid_after_utc - c.not_valid_before_utc).days <= 5
    assert ("get", "secrets", "vitrine-tls") not in appels      # la console n'a pas à lire la clé privée


def test_pvc_deja_corrige_a_la_main(api):
    objets, _ = api
    po.casser("pvc")
    objets[("demo", "persistentvolumeclaims", "archives-donnees")]["spec"]["storageClassName"] = "local-path"
    assert "cliquez d'abord Réparer" in po.casser("pvc")


def test_volume_reste_manuel():
    assert "mount -t tmpfs" in po.PANNES["volume"]["manuel"]
    assert not any("persistentvolumes" in x["resources"] for _, x in droits())
