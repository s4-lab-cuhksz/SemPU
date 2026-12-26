"""Stage the frozen reference training recipe into a new run directory."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PRIOR_REVISION = '8c0c2137238d5da564b47680d949e83c8b115aba'
PRIOR_WEIGHT_SHA256 = '2b2b9fe7dd7afcd178d24939d45a917857f29fbfa50af9a93921d102e6fcb555'

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_directory', type=Path)
    args = parser.parse_args()
    target = args.run_directory.resolve()
    assert not target.exists(), 'Use a new run directory; existing outputs are preserved'
    target.mkdir(parents=True)
    for name in ['train.messages.jsonl', 'validation.messages.jsonl']:
        shutil.copy2(HERE / 'data' / name, target / name)
    for name in ['order.json', 'pilot_common.py', 'train_reference.py']:
        shutil.copy2(HERE / name, target / name)
    shutil.copy2(HERE / 'training_config.json', target / 'pilot_config.json')
    prior = target / 'previous-lora'
    prior.mkdir()
    files = {}
    for name in ['adapter_config.json', 'adapter_model.safetensors']:
        result = subprocess.run(['git', '-C', str(ROOT), 'show', PRIOR_REVISION + ':models/qwen3-8b-value/' + name], check=True, capture_output=True)
        (prior / name).write_bytes(result.stdout)
        files[name] = hashlib.sha256(result.stdout).hexdigest()
    assert files['adapter_model.safetensors'] == PRIOR_WEIGHT_SHA256
    (target / 'previous_adapter_lock.json').write_text(json.dumps({'source_revision': PRIOR_REVISION, 'files': files}, indent=2) + '\n', encoding='utf-8')
    print('Staged training and validation inputs, schedule, reference loop, and verified warm start in', target)

if __name__ == '__main__':
    main()
