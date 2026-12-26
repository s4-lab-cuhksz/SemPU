"""Verify the two archived Nanobot runtime inventories without a provider."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def verify(profile, entries, count):
    base = ROOT / profile
    seen = set()
    for name, digest in entries:
        path = (base / name).resolve()
        if not path.is_relative_to(base) or path in seen:
            raise ValueError(f"Invalid path in {profile} manifest: {name}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Checksum mismatch: {profile}/{name}")
        seen.add(path)
    if len(seen) != count:
        raise ValueError(f"Incomplete manifest: {profile}")
    print(f"{profile}: verified {count} files")


if __name__ == "__main__":
    provenance = ROOT / "portable/SOURCE-PROVENANCE.json"
    portable = json.loads(provenance.read_bytes())["frozen_runtime_files"]
    verify("portable", portable.items(), 94)
    lines = (ROOT / "glm/SHA256SUMS").read_text(encoding="utf-8").splitlines()
    verify("glm", (line.split("  ", 1)[::-1] for line in lines if line), 11)
