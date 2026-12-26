"""Materialize isolated M1 (read-only Team) and frozen native DSH profiles, without starting DSH."""
import argparse
import importlib.util
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("dsh_sp_m0_profile", HERE / "acceptance/host.py")
m0 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m0)


def activate_prepared_pair(root, workspace):
    """Add the M1 bundle only to the experimental home of a fresh M0 pair."""
    workspace = workspace.resolve(strict=True)
    root = root.resolve(strict=True)
    journal = root / "journal"
    if not workspace.is_dir() or workspace == Path(workspace.anchor):
        raise ValueError("Use one specific task workspace")
    if journal.is_relative_to(workspace) or workspace.is_relative_to(journal):
        raise ValueError("The control journal must be outside the task workspace")
    pkg_path = root / "experimental/profiles/headless/package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    bundles = pkg["dsh"]["profile"]["bundles"]
    if bundles.count("@local/dsh-semserve-shadow") != 1 or "@local/dsh-semserve-m1" in bundles:
        raise ValueError("Expected a newly prepared experimental profile")
    local = root / "modules/@local/dsh-semserve-m1"
    local.symlink_to(HERE / "m1-plugin", target_is_directory=True)
    bundles[bundles.index("@local/dsh-semserve-shadow")] = "@local/dsh-semserve-m1"
    pkg_path.write_text(json.dumps(pkg, indent=2) + "\n", encoding="utf-8")
    base = (root / "baseline/profiles/headless/cordis.patch.yml").read_text(encoding="utf-8")
    cfg = {"mode":"active","workspaceRoot":str(workspace),"journalDirectory":str(journal)}
    # JSON-quoted scalar values are valid YAML, including user paths with quotes.
    suffix = "".join(f"    {key}: {json.dumps(value)}\n" for key, value in cfg.items())
    (pkg_path.parent / "cordis.patch.yml").write_text(base + "\n- id: semserve-m1\n  config:\n" + suffix,
                                                       encoding="utf-8")
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New private directory for the two homes")
    parser.add_argument("--workspace", type=Path, required=True, help="Existing task workspace")
    parser.add_argument("--node-modules", type=Path, required=True)
    parser.add_argument("--profile-template", type=Path, required=True)
    args = parser.parse_args()
    root, workspace = args.output.resolve(), args.workspace.resolve(strict=True)
    if root.exists() or not workspace.is_dir() or workspace == Path(workspace.anchor) or root.is_relative_to(workspace):
        parser.error("Use a new output directory outside the existing task workspace")
    info = m0.prepare_pair(root, args.node_modules.resolve(strict=True), args.profile_template.resolve(strict=True), "off")
    config = activate_prepared_pair(root, workspace)
    print(json.dumps({**info, "mode":"active", "m1":config}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
