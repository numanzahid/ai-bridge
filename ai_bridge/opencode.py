"""OpenCode 2.x adapter. Native commands own all session storage."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

# The job runner invokes this file by absolute path from the project directory.
if __name__ == '__main__' and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = 'ai_bridge'

from .execution import execute
from .provenance import valid_session


def supported_version(version):
    match = re.fullmatch(r'(?:opencode )?v?2\.(\d+)\.(\d+)', version)
    return bool(match and tuple(map(int, match.groups())) >= (4, 5))


def _query(binary, cwd, args, *, missing=False, raw=False):
    result = execute(SimpleNamespace(capture_bytes=2_000_000),
                     [binary, '--standalone', *args], cwd, 15)
    if result['timed_out'] or result['stdout_truncated']:
        raise ValueError('OpenCode discovery timed out or exceeded its output limit.')
    if result['exit_code'] != 0:
        # The native CLI reports a missing exact ID as an JSON on stdout and HTTP 404 on stderr.
        if missing:
            try:
                error = json.loads(result['stdout'])
            except ValueError:
                error = {}
            if isinstance(error, dict) and error.get('_tag') == 'SessionNotFoundError' and 'HTTP 404' in result['stderr']:
                return None
        raise ValueError('OpenCode discovery failed. Check the native CLI and its local configuration.')
    if raw:
        return result['stdout']
    try:
        value = json.loads(result['stdout'])
    except ValueError as error:
        raise ValueError('OpenCode returned invalid discovery JSON.') from error
    if not isinstance(value, dict):
        raise ValueError('OpenCode returned an unexpected discovery response.')
    return value


def _row(value):
    if not isinstance(value, dict) or not valid_session('opencode', value.get('id')):
        return None
    location = value.get('location')
    cwd = location.get('directory') if isinstance(location, dict) else None
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or any(ord(c) < 32 for c in cwd):
        cwd = None
    parent = value.get('parentID')
    parent = parent if valid_session('opencode', parent) else None
    title = value.get('title')
    times = value.get('time')
    updated = times.get('updated') if isinstance(times, dict) else None
    try:
        updated = datetime.fromtimestamp(updated / 1000, timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        updated = ''
    return {'session_id': value['id'], 'title': title[:240] if isinstance(title, str) else '',
            'cwd': cwd, 'updated': updated, 'source': 'opencode_api', 'mode': 'unknown',
            'parent_session_id': parent, 'session_type': 'subagent' if parent else 'main',
            'resumable': bool(cwd and Path(cwd).is_dir()), 'last_used_model': None, 'model_source': None}


def session_info(binary, sid, cwd=None):
    value = _query(binary, cwd or str(Path.home()), ['api', 'session.get', '--param', 'sessionID=' + sid], missing=True)
    row = _row(value.get('data')) if value else None
    if not row or row['session_id'] != sid:
        raise KeyError(f'OpenCode session not found locally: {sid}. No new chat was started.')
    return row


def sessions(binary, cwd, limit):
    directory = os.path.realpath(os.path.expanduser(cwd)) if cwd else None
    if directory and not Path(directory).is_dir():
        return []
    args = ['api', 'session.list', '--param', 'limit=100']
    if directory:
        args += ['--param', 'directory=' + directory]
    rows, cursors, seen = [], set(), set()
    cursor = None
    # Bound native requests even if the upstream cursor never terminates.
    for _ in range(50):
        page = _query(binary, directory or str(Path.home()), args + (['--param', 'cursor=' + cursor] if cursor else []))
        if not isinstance(page.get('data'), list):
            raise ValueError('OpenCode returned an unexpected session list.')
        for value in page['data']:
            row = _row(value)
            if (row and row['session_id'] not in seen and
                    (not directory or row['cwd'] and os.path.realpath(row['cwd']) == directory)):
                seen.add(row['session_id'])
                rows.append(row)
        if limit is not None and len(rows) >= limit:
            break
        next_page = page.get('cursor')
        cursor = next_page.get('next') if isinstance(next_page, dict) else None
        if not cursor:
            break
        if not isinstance(cursor, str) or len(cursor) > 1024 or cursor in cursors or not cursor.isprintable():
            raise ValueError('OpenCode returned an invalid session pagination cursor.')
        cursors.add(cursor)
    else:
        raise ValueError('OpenCode session listing exceeded 5,000 records. Filter by project.')
    return sorted(rows, key=lambda row: row['updated'], reverse=True)[:limit]


def history(binary, sid, cwd):
    value = _query(binary, cwd if cwd and Path(cwd).is_dir() else str(Path.home()), ['session', 'export', sid])
    info = value.get('info')
    if not isinstance(info, dict) or info.get('id') != sid or not isinstance(value.get('messages'), list):
        raise ValueError('OpenCode export did not confirm the requested session.')
    rows = []
    for message in value['messages']:
        if not isinstance(message, dict):
            continue
        kind = message.get('type')
        if kind == 'user' and isinstance(message.get('text'), str):
            rows.append({'role': 'user', 'text': message['text']})
        elif kind == 'assistant' and isinstance(message.get('content'), list):
            parts = [part['text'] for part in message['content'] if isinstance(part, dict)
                     and part.get('type') == 'text' and isinstance(part.get('text'), str)]
            if parts:
                rows.append({'role': 'assistant', 'text': '\n'.join(parts)})
            for part in message['content']:
                if isinstance(part, dict) and part.get('type') == 'tool' and isinstance(part.get('tool'), str):
                    rows.append({'role': 'tool', 'text': part['tool'][:160]})
    return rows


def models(binary):
    raw = _query(binary, str(Path.home()), ['models'], raw=True)
    ids = sorted({line.strip() for line in raw.splitlines()
                  if re.fullmatch(r'[\w.-]+/[\w./:+-]+', line.strip(), flags=re.ASCII) and len(line.strip()) <= 512})
    return {'status': 'live', 'source': 'opencode.models_cli', 'models': [{'id': model} for model in ids],
            'fetched_at': datetime.now(timezone.utc).isoformat(), 'age_seconds': 0,
            'note': 'Native catalog entries do not prove provider access.'}


def build_argv(binary, prompt, sid, permission, model, name=None):
    args = [binary, '--standalone', 'run', '--format', 'json']
    if sid:
        args += ['--session', sid]
    elif name:
        args += ['--title=' + name]
    if model:
        args += ['--model=' + model]
    if permission == 'full':
        args += ['--auto']
    return [sys.executable, str(Path(__file__).resolve()), permission, sid or '', *args, '--', prompt]


def _restrict(env, permission):
    # Apply policy per process without saving a temporary agent ID into the session.
    source = env.get('OPENCODE_CONFIG_CONTENT') or '{}'
    try:
        config = json.loads(source)
        if not isinstance(config, dict) or not isinstance(config.get('policies', []), list):
            raise ValueError()
    except ValueError:
        raise ValueError('Restricted OpenCode turns require a JSON config object with a policies array.') from None
    allowed = ['read', 'grep', 'glob'] + (['edit'] if permission == 'edit' else [])
    bridge_policy = [{'action': 'tool.use', 'resource': '*', 'effect': 'deny'}]
    bridge_policy.extend({'action': 'tool.use', 'resource': action + ':*', 'effect': 'allow'}
                         for action in allowed)
    # Native denials still apply after the bridge allowlist. Drop earlier tool
    # allows that could widen that list, while retaining all native denials.
    existing = config.get('policies', [])
    config['policies'] = bridge_policy + [rule for rule in existing if not (
        isinstance(rule, dict) and rule.get('action') == 'tool.use' and rule.get('effect') == 'allow')]
    env['OPENCODE_CONFIG_CONTENT'] = json.dumps(config)


def _main(argv):
    permission, sid, binary, *args = argv
    cwd = os.getcwd()
    if sid:
        if not valid_session('opencode', sid):
            raise ValueError('Use an exact OpenCode session ID.')
        row = session_info(binary, sid, cwd)
        if not row['resumable'] or os.path.realpath(row['cwd']) != cwd:
            raise ValueError('OpenCode session no longer belongs to this project; no turn was started.')
    env = os.environ.copy()
    if permission != 'full':
        _restrict(env, permission)
    # Exec preserves the process identity and normal bridge cancellation.
    os.execvpe(binary, [binary, *args], env)


if __name__ == '__main__':
    try:
        _main(sys.argv[1:])
    except (KeyError, OSError, ValueError) as error:
        print(json.dumps({'type': 'error', 'error': str(error)}), flush=True)
        raise SystemExit(1)
