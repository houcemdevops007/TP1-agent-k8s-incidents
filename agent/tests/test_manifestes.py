"""07-agent-persistant.yaml (TP2) doit rester le Deployment de 03-agent.yaml, au stockage près."""
import copy
import pathlib

import yaml

DOSSIER = pathlib.Path(__file__).resolve().parents[2] / "manifests"


def _docs(nom):
    return {d["kind"]: d for d in yaml.safe_load_all((DOSSIER / nom).read_text()) if d}


def test_meme_deployment_au_stockage_pres():
    tp1, tp2 = _docs("03-agent.yaml")["Deployment"], _docs("07-agent-persistant.yaml")
    attendu = copy.deepcopy(tp1)
    pod = attendu["spec"]["template"]["spec"]
    pod["securityContext"] = {"fsGroup": 65534}
    volume = next(v for v in pod["volumes"] if v["name"] == "data")
    del volume["emptyDir"]
    volume["persistentVolumeClaim"] = {"claimName": tp2["PersistentVolumeClaim"]["metadata"]["name"]}
    assert tp2["Deployment"] == attendu and attendu["spec"]["strategy"]["type"] == "Recreate"
