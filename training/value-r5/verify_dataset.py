"""Verify the frozen R5 release using only the Python standard library."""
import collections
import hashlib
import json
import math
from pathlib import Path
import struct

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

def load(path):
    return json.loads(path.read_text(encoding='utf-8'))

def rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else hashlib.sha256(stream.read()).hexdigest()

def label(row):
    value = json.loads(row['messages'][-1]['content'])
    assert set(value) == {'worth_parallel'} and type(value['worth_parallel']) is bool
    return value['worth_parallel']

def main():
    checksums = load(HERE / 'checksums.json')
    for relative, expected in checksums.items():
        assert digest(ROOT / relative) == expected, relative
    train = rows(HERE / 'data/train.messages.jsonl')
    validation = rows(HERE / 'data/validation.messages.jsonl')
    assert len(train) == 448 and len(validation) == 43
    assert collections.Counter(map(label, train)) == {True: 224, False: 224}
    assert collections.Counter(map(label, validation)) == {True: 8, False: 35}
    def prompt(row):
        return json.dumps(row['messages'][:2], sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    assert len({row['id'] for row in train}) == 448
    assert not {row['id'] for row in train} & {row['id'] for row in validation}
    assert len({prompt(row) for row in train}) == 448
    assert not {prompt(row) for row in train} & {prompt(row) for row in validation}
    annotations = {row['id']: row for row in rows(HERE / 'data/annotations.jsonl')}
    assert len(annotations) == 448
    assert len({row['family'] for row in annotations.values()}) == 32
    fields = {'schema', 'original_task', 'execution_backend', 'frontier', 'branch_profiles', 'runtime'}
    for row in train:
        packet = json.loads(row['messages'][1]['content'])
        ann = annotations[row['id']]
        assert set(packet) == fields and packet['schema'] == 'semserve.value8b.compact.v1'
        assert packet == ann['model_input']
        assert label(row) is ann['ground_truth']['worth_parallel']
        assert ann['source'] == 'codex_synthetic_policy_v1' and ann['outcome_measured'] is False
    order = load(HERE / 'order.json')
    assert len(order) == 8
    frequencies = collections.Counter()
    for epoch, batches in enumerate(order):
        indices = [index for batch in batches for index in batch]
        assert len(batches) == 35 and len(indices) == len(set(indices)) == 280
        assert sum(label(train[index]) for index in indices) == 224
        assert all(len(batch) == 8 and sum(label(train[index]) for index in batch) in (6, 7) for batch in batches)
        frequencies.update(indices)
        if epoch >= 4:
            assert set(indices) == {index for batch in order[epoch-4] for index in batch}
    assert all(frequencies[index] == (8 if label(row) else 2) for index, row in enumerate(train))
    selected_indices = [index for epoch in order[:3] for batch in epoch for index in batch]
    assert len(selected_indices) == 840 and len(set(selected_indices)) == 392
    summary = load(HERE / 'evaluation/paper-diagnostic-31.json')
    assert (summary['tp'], summary['fn'], summary['tn'], summary['fp'], summary['invalid']) == (15, 0, 9, 7, 0)
    assert summary['total'] == 31 and math.isclose(summary['decision_accuracy'], 24/31)
    assert math.isclose(summary['low_value_rejection_rate'], 9/16)
    model = ROOT / 'models/qwen3-8b-value'
    manifest = load(model / 'manifest.json')
    assert manifest['checkpoint'] == 'checkpoint-105'
    assert digest(model / 'adapter_model.safetensors') == manifest['adapter_sha256']
    with (model / 'adapter_model.safetensors').open('rb') as stream:
        header = json.loads(stream.read(struct.unpack('<Q', stream.read(8))[0]))
    tensors = [entry for key, entry in header.items() if key != '__metadata__']
    assert len(tensors) == 144 and sum(math.prod(entry['shape']) for entry in tensors) == 7667712
    print('PASS: file hashes; 448 training / 43 validation; 32 families; exact-input separation')
    print('PASS: 8 epochs / 280 updates / 2240 presentations; selected 105 / 840 / 392 unique')
    print('PASS: R5 adapter identity and tensor shapes; paper diagnostic aggregate 24/31')

if __name__ == '__main__':
    main()
