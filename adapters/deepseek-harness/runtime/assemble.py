"""Verify frozen DSH profiles, optionally materializing one in a new directory."""
import argparse
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "c-ms"
PROFILES = ("c-ms", "mp-n")


def files(profile):
    folder = ROOT / profile
    result = {}
    for line in (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        path = Path(name)
        if path.as_posix() != name or path.anchor or ".." in path.parts or name in result:
            raise ValueError(f"Invalid file in {profile} manifest: {name}")
        source = folder / name
        if not source.is_file():
            source = BASE / name
        data = source.read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"{profile} checksum mismatch: {name}")
        result[name] = data
    if len(result) != 160:
        raise ValueError(f"Incomplete manifest for {profile}")
    result["SHA256SUMS"] = (folder / "SHA256SUMS").read_bytes()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES, nargs="?")
    parser.add_argument("--output", type=Path, help="New directory for the selected profile")
    args = parser.parse_args()
    if args.output and not args.profile:
        parser.error("--output needs a profile")
    for profile in ([args.profile] if args.profile else PROFILES):
        snapshot = files(profile)
        if args.output:
            args.output.mkdir(parents=True, exist_ok=False)
            for name, body in snapshot.items():
                dest = args.output / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
        print(f"{profile}: verified {len(snapshot) - 1} files")


if __name__ == "__main__":
    main()
