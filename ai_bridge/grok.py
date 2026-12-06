"""Unified CLI commands and bounded local session discovery."""
import json
import os
from pathlib import Path
import re
import shlex
import stat
from datetime import datetime
from types import SimpleNamespace

from .execution import execute
from .permissions import native_session_storage_safe, private_primary_group
from .provenance import UUID


def unified_version(version):
    return re.match(r'grok 2\.\d+\.\d+(?:\s|$)', version) is not None


def build_argv(binary, prompt, session_id, permission, model):
    argv = [binary, '--output-format', 'stream-json', '--permission-mode', {
        'readonly': 'plan', 'edit': 'acceptEdits', 'full': 'bypassPermissions',
    }[permission]]
    extra = shlex.split(os.environ.get('AI_BRIDGE_GROK_EXTRA_ARGS', ''))
    argv += extra
    if permission == 'readonly':
        argv += ['--no-subagents', '--tools', 'read_file,grep,list_dir',
                 '--disallowed-tools', 'CallMcpTool,GetMcpTools,FetchMcpResource,ListMcpResources']
    if session_id:
        argv += ['--resume', session_id]
    if model:
        argv += ['--model', model]
    return argv + ['-p', prompt]


def _session_root():
    return Path(os.environ.get('GROK_HOME') or Path.home() / '.grok') / 'agent-host' / 'sessions'


def _directory(path):
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o002:
        return False
    return not metadata.st_mode & 0o020 or (
        private_primary_group(os.getuid(), metadata.st_gid) and
        not {'system.posix_acl_access', 'system.posix_acl_default'}.intersection(
            os.listxattr(path, follow_symlinks=False)))


def _session(path):
    sid = path.name
    if not UUID.fullmatch(sid) or not _directory(path):
        return None
    marker = path / 'meta.json'
    if not native_session_storage_safe(marker, os.getuid()):
        return None
    with marker.open('rb') as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        return None
    info = json.loads(data)
    if (not isinstance(info, dict) or info.get('schemaVersion') != 1 or
            info.get('sessionId') != sid or info.get('origin') != 'host-native'):
        return None
    if not re.fullmatch(r'[0-9a-fA-F]{64}', str(info.get('latestRootBlobIdHex') or '')):
        return None
    store = path / 'session.sqlite'
    if not native_session_storage_safe(store, os.getuid()):
        return None
    paths = info.get('workspacePaths')
    cwd = None
    if isinstance(paths, list) and len(paths) == 1 and isinstance(paths[0], str):
        project = Path(paths[0])
        if project.is_absolute() and '..' not in project.parts and '\0' not in paths[0]:
            cwd = str(project)
    title = info.get('title')
    when = info.get('updatedAtMs') or info.get('createdAtMs')
    updated = datetime.fromtimestamp(when / 1000 if isinstance(when, (int, float))
                                     else marker.stat().st_mtime)
    return {'session_id': sid, 'cwd': cwd, 'title': title[:200] if isinstance(title, str) else '(untitled chat)',
            'updated': updated.isoformat(sep=' ', timespec='seconds'), 'source': 'grok_build',
            'native_source': 'host-native', 'mode': 'noninteractive' if (path / 'grok-headless').is_file() else 'unknown',
            'storage_path': str(store), 'owner_uid': os.getuid(),
            'resumable': bool(cwd and Path(cwd).is_dir()),
            'resume_note': 'Grok Build needs one existing, unambiguous saved workspace.'}


def sessions(cwd, limit):
    root = _session_root()
    try:
        if not all(_directory(path) for path in (root.parent.parent, root.parent, root)):
            raise ValueError('Unsafe Grok session store path.')
    except FileNotFoundError:
        return []
    rows = []
    for path in root.iterdir():
        try:
            row = _session(path)
        except (OSError, ValueError, OverflowError, RecursionError):
            continue
        if row and (cwd is None or (row['cwd'] and
                                    os.path.realpath(row['cwd']) == os.path.realpath(os.path.expanduser(cwd)))):
            rows.append(row)
    return sorted(rows, key=lambda row: (row['updated'], row['session_id']), reverse=True)[:limit]


def history(binary, session_id, cwd):
    if not UUID.fullmatch(session_id):
        raise ValueError('Use the complete Grok Build session UUID.')
    result = execute(SimpleNamespace(capture_bytes=2 * 1024 * 1024),
                     [binary, 'export', session_id], cwd, 20)
    if result['exit_code'] != 0 or result['timed_out'] or result['stdout_truncated']:
        raise ValueError('Native Grok export failed, timed out or exceeded the 2 MiB history limit.')
    entries = []
    role = None
    lines = []
    fence = None
    roles = {'User': 'user', 'Assistant': 'assistant', 'Tool': 'tool'}
    for line in result['stdout'].splitlines():
        heading = roles.get(line[3:]) if line.startswith('## ') and not fence else None
        if heading:
            if role:
                entries.append({'role': role, 'text': '\n'.join(lines).strip()})
            role, lines = heading, []
            continue
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        if role:
            lines.append(line)
    if role:
        entries.append({'role': role, 'text': '\n'.join(lines).strip()})
    elif result['stdout'].strip():
        raise ValueError('Unrecognized native Grok export format.')
    return entries
