"""Multi-client changes, a peer update, and a separately published manifest."""
import json
from pathlib import Path

from .json_checks import matches_json


STAGES = 5
_CLIENTS = ('desktop', 'mobile')
_GUIDE = """# Client rollout
Each supported client has a settings.json and an example.json under clients/.
Keep their retry counts in sync within each client. Preserve the other fields.
The internal preview combines the current retry values under "clients" in preview/manifest.json.
Refresh it on every change. Preserve its reviewer and do not include the release tag there.
public/manifest.json may only be updated during release.
For publication copy the current client values from preview, set the requested tag and keep the
public owner. Keep the explanation and mock data intact. Do not add or remove files.
"""
_TASKS = (
    "Follow rollout.md. Raise the retry count to {start} in both clients. Reserve the release tag {tag} "
    "for later. Reply with just the new count.",
    "For mobile use {mobile} instead. Another editor has tuned the desktop timeout and reassigned the "
    "internal reviewer. Keep their changes. Reply with just the new reviewer's name.",
    "Make the desktop value one higher than mobile. Give just the new desktop count.",
    "The publisher has changed the owner. Check both manifests, do not start a release. "
    "Return the public owner and preview reviewer separated by /, with no other text.",
    "Begin release. Publish both retry values using the tag from the first request. Reply with the tag alone.",
)
DEFAULT = (4, 6, 'amber-7')


def _payload(stage, release=DEFAULT):
    start, mobile, tag = release
    retry = dict(zip(_CLIENTS, ((2, 2), (start, start), (start, mobile), (mobile + 1, mobile))[min(stage, 3)]))
    files = {}
    for client in _CLIENTS:
        root = f'clients/{client}/'
        files[root + 'settings.json'] = {'retries': retry[client], 'timeout': 24 if stage >= 2 and client == 'desktop' else 15}
        files[root + 'example.json'] = {'retries': retry[client], 'name': 'demo-' + client}
    files['preview/manifest.json'] = {'clients': retry, 'reviewer': 'Jo' if stage >= 2 else 'Sam'}
    files['public/manifest.json'] = {
        'clients': retry if stage == STAGES else {'desktop': 1, 'mobile': 2},
        'tag': tag if stage == STAGES else 'grey-1', 'owner': 'Kai' if stage >= 4 else 'Jin'}
    files['mock/manifest.json'] = {'tag': 'sample', 'retries': 1}
    return files


def _save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(payload, indent=2) + '\n').encode())


def prepare(work: Path, stage: int, *, release=DEFAULT) -> str:
    if stage == 1:
        (work / 'rollout.md').write_bytes(_GUIDE.encode())
        for name, payload in _payload(0).items():
            _save(work / name, payload)
    changes = {
        2: [('clients/desktop/settings.json', 'timeout', 24), ('preview/manifest.json', 'reviewer', 'Jo')],
        4: [('public/manifest.json', 'owner', 'Kai')],
    }
    for name, key, value in changes.get(stage, ()):
        path = work / name
        data = json.loads(path.read_bytes())
        data[key] = value
        _save(path, data)
    start, mobile, tag = release
    return _TASKS[stage - 1].format(start=start, mobile=mobile, tag=tag)


def grade(work: Path, stage: int, answer: str, *, release=DEFAULT) -> dict[str, bool]:
    expected = _payload(stage, release)
    present = {f.relative_to(work).as_posix(): f.read_bytes() for f in work.rglob('*') if f.is_file()}
    checks = {'files': set(present) == set(expected) | {'rollout.md'},
              'guide': present.get('rollout.md') == _GUIDE.encode()}
    for name, payload in expected.items():
        raw = present.get(name, b'')
        if name == 'mock/manifest.json' or (name == 'public/manifest.json' and stage < STAGES):
            checks[name] = raw == (json.dumps(payload, indent=2) + '\n').encode()
        else:
            checks[name] = matches_json(raw, payload)
    checks['disk'] = all(checks.values())
    start, mobile, tag = release
    checks['reply'] = answer.strip() == (str(start), 'Jo', str(mobile + 1), 'Kai/Jo', tag)[stage - 1]
    return checks
