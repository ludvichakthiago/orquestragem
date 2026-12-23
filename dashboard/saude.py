"""Read bounded local health evidence without exposing stored content."""
import json
import math
import os
from pathlib import Path
import re
import time



def _read(path, limit):
    try:
        with path.open('rb') as stream:
            data = stream.read(limit + 1)
        return data.decode('utf-8') if len(data) <= limit else ''
    except (OSError, UnicodeError):
        return ''


def snapshot(home=None, now=None):
    home = Path(home) if home is not None else Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'hermes'
    now = time.time() if now is None else now
    integration = dict(state='unknown', fresh=False, ageSeconds=None)
    try:
        value = json.loads(_read(home / 'state/integration-preservation.json', 8192))
        if isinstance(value, dict) and value.get('state') in ('verified', 'restored', 'blocked'):
            integration['state'] = value['state']
            stamp = value.get('time')
            if type(stamp) in (int, float) and math.isfinite(stamp):
                age = now - stamp
                integration['ageSeconds'] = age
                integration['fresh'] = 0 <= age <= 120
    except (ValueError, TypeError, OverflowError):
        pass
    learning = dict(approved=0, repairs=0, lastModel=None)
    seen = set()
    for line in _read(home / 'state/verified-learning/history.jsonl', 262144).splitlines():
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            receipt, signature = row.get('receipt'), row.get('hash')
            tests, repairs = row.get('tests'), row.get('repairs')
            if (not isinstance(receipt, str) or not re.fullmatch(r'[a-fA-F0-9]{32}', receipt)
                    or not isinstance(signature, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', signature)
                    or row.get('model') != 'gemma4:12b-worker-local'
                    or type(repairs) is not int or not 0 <= repairs <= 2
                    or not isinstance(tests, list) or len(tests) != 2
                    or any(type(code) is not int or code != 0 for code in tests)
                    or receipt.lower() in seen):
                continue
            seen.add(receipt.lower())
            learning['approved'] += 1
            learning['repairs'] += repairs
            learning['lastModel'] = row['model']
        except (ValueError, TypeError):
            continue
    return dict(integration=integration, learning=learning,
                ready=integration['fresh'] and integration['state'] in ('verified', 'restored'))
