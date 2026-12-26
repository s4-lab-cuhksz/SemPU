"""Reject a malformed, completely delivered forced frontier call before DSH parses it."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("expectation_actor", HERE.parent / "expectation-replay/run_cell.py")
parent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(parent)
frontier = parent.previous.old.prior
wire = frontier.frontier_wire


def malformed_object(raw):
    # Delivery completeness and stop reason are checked independently by the SSE reader.
    # Reject ambiguity without using a repaired prefix as executable data.
    if not isinstance(raw, str) or not raw.lstrip().startswith("{") or not raw.rstrip().endswith("}"):
        return False
    try:
        json.loads(raw, object_pairs_hook=wire.prediction_wire._object,
                   parse_constant=wire.prediction_wire._not_number)
    except json.JSONDecodeError:
        return True
    except (ValueError, RecursionError):
        return False
    return False


def install_relay():
    specialize = wire.offer_wire.specialize
    inspect_report = specialize(wire.inspect_report, matches_archived_shape=malformed_object)
    lines = specialize(wire.lines, _inspect=inspect_report)
    relay = frontier.host.CapacityHandler
    handler = relay.do_POST
    routes = handler.__globals__["routes"]
    fingerprint = hashlib.sha256(frontier.HOST_HASH.encode() + b"\0" + Path(__file__).read_bytes()).hexdigest()
    assert sum(label == "frontierWire" for label, *_ in routes) == 1
    updated = [(label, predicate, lines, fingerprint) if label == "frontierWire" else
               (label, predicate, transform, digest) for label, predicate, transform, digest in routes]
    frontier.host.CapacityHandler = type("FrontierSyntaxHandler", (relay,),
                                         {"do_POST": specialize(handler, routes=updated)})
    return fingerprint, lines


HOST_HASH, lines = install_relay()


def stage(dest):
    frozen = parent.stage(dest)
    relay = dest / "m3-runner"
    shutil.copyfile(__file__, relay / "frontier-syntax-host-source.py")
    (relay / "frontier-wire-host.sha256").write_text(HOST_HASH + "\n")
    index = dest / "m3-plugin/index.js"
    old = "Each items element is an object; give every array or object property its own quoted key."
    assert index.read_text().count(old) == 1
    index.write_text(index.read_text().replace(old, "Send exactly one JSON object without trailing characters. Each item is an object with quoted property names."))
    files = {p.relative_to(dest).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in dest.rglob("*") if p.is_file()}
    assert set(files) >= set(frozen) and {k for k in files if frozen.get(k) != files[k]} == {
        "m3-runner/frontier-wire-host.sha256", "m3-runner/frontier-syntax-host-source.py", "m3-plugin/index.js"}
    return files


if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parent / "release59"), str(HERE.parent / "m3-eval")]
    from public_units import register
    import official
    task = sys.argv[sys.argv.index("--task") + 1]
    trial = sys.argv[sys.argv.index("--trial") + 1]
    if task != "C031" and not (task == "MS02" and trial.startswith("offline-")):
        raise ValueError("Unregistered task")
    register(official, task)
    frontier.previous.base.safe_runtime = stage
    frontier.previous.base.ContractProbeBroker = parent.broker_class()
    raise SystemExit(frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
