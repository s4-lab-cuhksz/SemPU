"""Project authenticated, superseded frontier messages without changing the session."""
import hashlib
import json
from collections import Counter


def project_notices(messages, index):
    if not isinstance(index, dict) or not index:
        return messages
    found = []
    for i, msg in enumerate(messages):
        parts = msg.get('content')
        if msg.get('role') != 'user' or not isinstance(parts, list):
            continue
        for j, block in enumerate(parts):
            if block.get('type') != 'text' or not isinstance(block.get('text'), str):
                continue
            text = block['text']
            h = hashlib.sha256(text.encode()).hexdigest()
            meta = index.get(h)
            if not isinstance(meta, dict) or type(meta.get('generation')) is not int or not isinstance(meta.get('id'), str):
                continue
            try:
                data = json.loads(text.split('\n', 2)[1])
            except (IndexError, ValueError):
                continue
            if not isinstance(data, dict) or data.get('generation') != meta['generation']:
                continue
            found.append((i, j, h, meta, data))
    if len(found) < 2:
        return messages
    counts = Counter(v[2] for v in found)
    latest = found[-1]
    if counts[latest[2]] != 1:
        return messages
    # Do not discard older discoveries on eviction from the current bounded
    # snapshot. Keep their path/hash or fact; full evidence lives in the journal.
    latest_data = latest[4]
    out = list(messages)
    for i, j, h, meta, data in found[:-1]:
        if counts[h] != 1 or meta['generation'] >= latest[3]['generation']:
            continue
        archive = {'generation': meta['generation'], 'nativeMessage': meta['id']}
        for k in ('facts','evidence'):
            removed = [v for v in data.get(k, []) if v not in latest_data.get(k, [])]
            if removed:
                archive[k] = removed
        if data.get('offer') and data['offer'] != latest_data.get('offer'):
            offer = data['offer']
            archive['offer'] = {k: offer[k] for k in ('offerId','revision','status','reason') if k in offer}
        new_text = 'Archived frontier (sp_read_frontier_notice) '+json.dumps(archive, ensure_ascii=False, separators=(',', ':'))
        blocks = list(out[i]['content'])
        if len(new_text.encode()) >= len(blocks[j]['text'].encode()):
            continue
        blocks[j] = {**blocks[j], 'text': new_text}
        out[i] = {**out[i], 'content': blocks}
    return out

