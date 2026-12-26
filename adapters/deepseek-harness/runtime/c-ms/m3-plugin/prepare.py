"""Prepare an independently registered M3 arm inside an isolated DSH home."""
import json
from pathlib import Path

def activate(root, workspace, registration, arm):
    root, workspace = Path(root).resolve(strict=True), Path(workspace).resolve(strict=True)
    if arm == "A":
        return {"home":str(root/"baseline"),"arm":arm}
    if arm != "B":
        raise ValueError("Use arm A or B")
    reserved = {"mode", "workspaceRoot", "journalDirectory"}
    if reserved.intersection(registration) or not {"brokerSocket","slots","rootCheck","exportPaths","criticUrl"}.issubset(registration):
        raise ValueError("Invalid M3 registration")
    package_path = root/"experimental/profiles/headless/package.json"
    pkg = json.loads(package_path.read_text())
    bundles = pkg["dsh"]["profile"]["bundles"]
    if bundles.count("@local/dsh-semserve-shadow") != 1:
        raise ValueError("M3 needs an independently prepared DSH profile")
    name = "@local/dsh-semserve-m5-port-v1"
    (root/"modules"/name).symlink_to(Path(__file__).resolve().parent, target_is_directory=True)
    bundles[bundles.index("@local/dsh-semserve-shadow")] = name
    config = dict(registration, mode="active", workspaceRoot=str(workspace), journalDirectory=str(root/"journal-m5-port-v1"))
    original = (root/"baseline/profiles/headless/cordis.patch.yml").read_text()
    rows = "".join("    " + k + ": " + json.dumps(v) + "\n" for k,v in config.items())
    (package_path.parent/"cordis.patch.yml").write_text(original+"\n- id: semserve-m5-port-v1\n  config:\n"+rows)
    package_path.write_text(json.dumps(pkg,indent=2)+"\n")
    return {"arm":arm,"home":str(root/"experimental"),"config":config}
