"""Immutable experiment identity, with a separate mutable operational status."""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[3]
ROOT = PROJECT / "outputs/dsh-sp-m3-20261126-r1"
STUDY = ROOT.name
PLAN = PROJECT / "gateways/dsh-sp/M3同题配对实验方案.md"
TASKS = {"C049": ("M", 8, 12), "C031": ("M", 9, 13),
         "C055": ("M", 9, 13), "MS02": ("H", 9, 13)}

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def now():
    return datetime.now(timezone.utc).isoformat()

def write(path, data, *, exclusive=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    packed = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if exclusive:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(packed)
        return
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + "-", delete=False) as handle:
        handle.write(packed)
        temp = handle.name
    os.replace(temp, path)

def manifest():
    trials = []
    for repeat in (1, 2, 3):
        for index, task in enumerate(TASKS):
            order = "AB" if (repeat - 1 + index) % 2 == 0 else "BA"
            for arm in order:
                trials.append(dict(trial_id=f"m3-{task.lower()}-r{repeat}-{arm.lower()}",
                                   task=task, arm=arm, repeat=repeat,
                                   pilot=len(trials)<4, max_output_tokens=32768))
    return dict(schema="dsh-sp-m3-registration/1", study=STUDY,
                authorization="用户 2026-11-26 明确批准 M3 24 次、共 72 美元；先通过离线验收，再跑 C049、C031 四个试点，通过后自动跑其余二十次。",
                trials=trials, model="deepseek-v4-pro", thinking={"type":"disabled"},
                trial_cpu_shared_by_children=True, per_trial_usd=3, batch_usd=72,
                paid_retries=0, trial_solve_seconds=3600, active_trials=1, active_children=2,
                actual_http_concurrency=4, critic_per_B=1, critic_max_output_tokens=512,
                archive_sha256="a57c75131a14b9860507f91c8d17da9e7a4b79c548ea9f8dfac90806d972f9fc",
                release_commit="669bc935d89b58350962efaf523be5884e7e8677",
                plan_sha256=sha(PLAN), policy="delivery-bonus-50-v1",
                task_checks={k:dict(difficulty=v[0],api=v[1],registered=v[2]) for k,v in TASKS.items()},
                peak_usd_per_million={"cache_hit":0.044,"cache_miss":1.32,"output":3.96},
                off_peak_usd_per_million={"cache_hit":0.022,"cache_miss":0.66,"output":1.98},
                prices_checked="2026-11-26", prices_source="https://api-docs.deepseek.com/quick_start/pricing/",
                primary_cost="settled usage at fixed peak; not invoice",
                eligibility="Technical score receipt, request settlement, native trace, frozen mode and artifacts. Zero children, no offer, low score are eligible.",
                independent_repetitions=True)

if __name__ == "__main__":
    m = manifest()
    assert len(m["trials"]) == len({x["trial_id"] for x in m["trials"]}) == 24
    assert [x["task"] for x in m["trials"][:4]] == ["C049","C049","C031","C031"]
    path = ROOT/"manifest.json"
    if path.exists():
        assert read(path) == m, "existing registration differs"
    else:
        write(path, m, exclusive=True)
    if not (ROOT/"status.json").exists():
        write(ROOT/"status.json", dict(updated=now(), phase="offline-admission", planned=24,
              finished=0,running=0,pending=24,model_requests=0,known_cost_usd=0,unknown=0,
              pilot_passed=False,remaining20_released=False), exclusive=True)
    print(STUDY, "24 registered, 4 included pilot;", sha(path))
