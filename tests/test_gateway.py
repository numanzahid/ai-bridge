"""Gateway integration tests: eight tools, routing, approval binding, credentials."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from ai_bridge.gateway import load_config
from ai_bridge.gateway_tools import GATEWAY_TOOL_NAMES, OPERATIONS

GATEWAY_TOOL_NAMES = frozenset(GATEWAY_TOOL_NAMES)

# Matches ai_bridge.approvals.ID and gateway.APPROVAL_ID.
FIXTURE_REQUEST_ID = 'ABCDEF0123'

_CLIENT_TOKEN = 'gateway-client-credential-' + ('x' * 20)
_HOST_ALPHA_TOKEN = 'backend-alpha-credential-' + ('a' * 18)
_HOST_BETA_TOKEN = 'backend-beta-credential-' + ('b' * 19)

_BACKEND_BOOT = textwrap.dedent(f'''
    import hmac
    import json
    import sys
    import time
    from pathlib import Path

    import uvicorn
    from mcp.server.mcpserver import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    host_id = sys.argv[1]
    token = sys.argv[2]
    port = int(sys.argv[3])
    state = Path(sys.argv[4])
    state.mkdir(parents=True, exist_ok=True)
    calls = state / 'calls.jsonl'
    pending = state / 'pending.json'
    REQ = '{FIXTURE_REQUEST_ID}'

    mcp = MCPServer(name='gateway-fixture-' + host_id, version='0')


    def _log(entry):
        calls.open('a', encoding='utf-8').write(json.dumps(entry, ensure_ascii=False) + '\\n')


    @mcp.tool()
    def run_command(command: str, cwd: str | None = None, timeout: int = 120, sudo: bool = False) -> str:
        _log({{'tool': 'run_command', 'host_id': host_id, 'command': command, 'sudo': sudo,
              'timeout': timeout}})
        if command.startswith('sleep:'):
            time.sleep(float(command.split(':', 1)[1]))
        if sudo:
            pending.write_text(json.dumps({{'id': REQ}}), encoding='utf-8')
            payload = {{
                'status': 'approval_required',
                'automatic_retry': False,
                'approval': {{
                    'request_id': REQ,
                    'host': host_id + '-machine',
                    'methods': [{{'tool': 'approve_privileged_request', 'request_id': REQ}}],
                }},
                'execution_started': False,
            }}
            return json.dumps(payload)
        padding = 0
        if command.startswith('pad:'):
            padding = int(command.split(':', 1)[1])
        blob = 'x' * padding
        return json.dumps({{'stdout': host_id + '-ok' + blob, 'exit_code': 0, 'timed_out': False}})


    @mcp.tool()
    def start_job(command: str, cwd: str | None = None, sudo: bool = False) -> str:
        jid = 'job-' + host_id
        _log({{'tool': 'start_job', 'host_id': host_id, 'job_id': jid}})
        return json.dumps({{'job_id': jid, 'status': 'running'}})


    @mcp.tool()
    def list_jobs(limit: int = 20, kind: str | None = None) -> str:
        return json.dumps([{{'job_id': 'job-' + host_id, 'status': 'running'}}])


    @mcp.tool()
    def list_instructions(kind: str = 'instructions', limit: int = 30, offset: int = 0) -> str:
        _log({{'tool': 'list_instructions', 'host_id': host_id, 'kind': kind}})
        return json.dumps({{
            'total': 1,
            'instructions': [{{'name': host_id, 'path': '/tmp/' + host_id}}],
        }})


    @mcp.tool()
    def job_status(job_id: str, wait_seconds: int = 0, tail_lines: int = 0,
                   log_offset: int | None = None, log_bytes: int = 4096,
                   generation: str | None = None) -> str:
        _log({{'tool': 'job_status', 'host_id': host_id, 'job_id': job_id, 'log_offset': log_offset}})
        return json.dumps({{'job_id': job_id, 'status': 'running'}})


    @mcp.tool()
    def kill_job(job_id: str) -> str:
        _log({{'tool': 'kill_job', 'host_id': host_id, 'job_id': job_id}})
        return json.dumps({{'job_id': job_id, 'status': 'killed'}})


    @mcp.tool()
    def agent_manage(action: str, agent: str | None = None, session_id: str | None = None,
                     alias: str | None = None, task_id: str | None = None,
                     confirm: bool = False, allow_uninspectable: bool = False) -> str:
        _log({{'tool': 'agent_manage', 'host_id': host_id, 'action': action, 'confirm': confirm}})
        return json.dumps({{'action': action, 'ok': True}})


    @mcp.tool()
    def approve_privileged_request(request_id: str, code: str) -> str:
        _log({{'tool': 'approve_privileged_request', 'host_id': host_id, 'request_id': request_id}})
        saved = json.loads(pending.read_text(encoding='utf-8')) if pending.is_file() else {{}}
        if saved.get('id') == request_id and code == '000000':
            return json.dumps({{'status': 'approved', 'request_id': request_id}})
        return json.dumps({{'status': 'invalid_or_expired_code', 'automatic_retry': False}})


    inner = mcp.streamable_http_app(
        streamable_http_path='/mcp',
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


    class TokenGate:
        def __init__(self, app, secret):
            self.app = app
            self.bearer = ('Bearer ' + secret).encode()

        async def __call__(self, scope, receive, send):
            if scope.get('type') != 'http':
                return await self.app(scope, receive, send)
            if scope.get('path') == '/healthz':
                await send({{'type': 'http.response.start', 'status': 200, 'headers': []}})
                await send({{'type': 'http.response.body', 'body': b'ok'}})
                return
            allowed = False
            for key, value in scope.get('headers', []):
                if key == b'authorization' and hmac.compare_digest(value, self.bearer):
                    allowed = True
                    break
            if not allowed:
                await send({{'type': 'http.response.start', 'status': 404, 'headers': []}})
                await send({{'type': 'http.response.body', 'body': b'not found'}})
                return
            await self.app(scope, receive, send)


    uvicorn.run(TokenGate(inner, token), host='127.0.0.1', port=port, log_level='warning')
''')

_GATEWAY_BOOT = textwrap.dedent('''
    import sys
    from pathlib import Path
    import uvicorn
    from ai_bridge.gateway import Gateway, build_app, load_config

    config_path = Path(sys.argv[1])
    port = int(sys.argv[2])
    timeout = float(sys.argv[3])
    backends, clients = load_config(config_path)
    allowed = [f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}']
    app = build_app(Gateway(backends, clients, timeout=timeout), allowed)
    uvicorn.run(app, host='127.0.0.1', port=port, log_level='warning', access_log=False)
''')


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _python() -> str:
    venv = _repo_root() / '.venv' / 'bin' / 'python'
    return str(venv if venv.is_file() else sys.executable)


def _pick_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _write_token(path: Path, token: str) -> None:
    path.write_text(token + '\n', encoding='utf-8')
    path.chmod(stat.S_IMODE(0o600))


def _full_grants(*hosts: str) -> dict[str, list[str]]:
    actions = sorted(OPERATIONS)
    return {host: actions for host in hosts}


def _write_gateway_config(root: Path, alpha_port: int, beta_port: int) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_token(root / 'client-token', _CLIENT_TOKEN)
    _write_token(root / 'alpha-token', _HOST_ALPHA_TOKEN)
    _write_token(root / 'beta-token', _HOST_BETA_TOKEN)
    config = {
        'backends': {
            'alpha': {'url': f'http://127.0.0.1:{alpha_port}/mcp', 'token_file': 'alpha-token'},
            'beta': {'url': f'http://127.0.0.1:{beta_port}/mcp', 'token_file': 'beta-token'},
        },
        'clients': [{
            'token_file': 'client-token',
            'grants': _full_grants('alpha', 'beta'),
        }],
    }
    path = root / 'gateway.json'
    path.write_text(json.dumps(config), encoding='utf-8')
    path.chmod(stat.S_IMODE(0o600))
    return path


def _wait_health(port: int, process: subprocess.Popen, timeout: float = 12) -> None:
    url = f'http://127.0.0.1:{port}/healthz'
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            out, err = process.communicate()
            raise AssertionError('process exited: ' + (out + err).decode(errors='replace'))
        try:
            with urllib.request.urlopen(url, timeout=0.25) as response:
                if response.read() == b'ok':
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.05)
    raise AssertionError(f'port {port} did not become healthy')


def _read_calls(state_dir: Path) -> list[dict]:
    path = state_dir / 'calls.jsonl'
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


class _GatewayHTTPMixin:
    _initialized = False

    def rpc(self, base, method, params, *, token=_CLIENT_TOKEN, path='/mcp', headers=None):
        hdr = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        if token is not None:
            hdr['Authorization'] = 'Bearer ' + token
        hdr.update(headers or {})
        request = urllib.request.Request(
            base + path,
            data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode(),
            headers=hdr,
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.load(response)
            if 'error' in value:
                raise AssertionError(value['error'])
            return value['result']

    def tool(self, base, name, arguments, *, token=_CLIENT_TOKEN, path='/mcp'):
        if not self._initialized:
            self.rpc(base, 'initialize', {
                'protocolVersion': '2025-06-18',
                'capabilities': {},
                'clientInfo': {'name': 'gateway-test', 'version': '1'},
            }, token=token, path=path)
            self._initialized = True
        value = self.rpc(base, 'tools/call', {'name': name, 'arguments': arguments}, token=token, path=path)
        if value.get('isError'):
            text = value['content'][0]['text']
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {'error': text, 'is_error': True}
        if value.get('structuredContent') is not None:
            return value['structuredContent']
        return json.loads(value['content'][0]['text'])

    @contextmanager
    def backends(self):
        with tempfile.TemporaryDirectory(prefix='gateway-backends-') as tmp:
            root = Path(tmp)
            procs = []
            ports = {}
            try:
                for alias, host_id, token in (
                    ('alpha', 'alpha', _HOST_ALPHA_TOKEN),
                    ('beta', 'beta', _HOST_BETA_TOKEN),
                ):
                    port = _pick_port()
                    ports[alias] = port
                    state = root / alias
                    env = os.environ.copy()
                    env['PYTHONPATH'] = str(_repo_root())
                    procs.append(subprocess.Popen(
                        [_python(), '-c', _BACKEND_BOOT, host_id, token, str(port), str(state)],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                    ))
                for alias in ('alpha', 'beta'):
                    _wait_health(ports[alias], procs[0 if alias == 'alpha' else 1])
                yield root, ports
            finally:
                for proc in procs:
                    proc.terminate()
                    try:
                        proc.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate(timeout=3)

    @contextmanager
    def gateway(self, config_path: Path, *, timeout: float = 30):
        self._initialized = False
        port = _pick_port()
        env = os.environ.copy()
        env['PYTHONPATH'] = str(_repo_root())
        proc = subprocess.Popen(
            [_python(), '-c', _GATEWAY_BOOT, str(config_path), str(port), str(timeout)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        base = f'http://127.0.0.1:{port}'
        try:
            _wait_health(port, proc)
            yield base, port, proc
        finally:
            proc.terminate()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=5)


class GatewayContractTests(unittest.TestCase):
    def test_operations_cover_gateway_tools_and_eight_mcp_tools(self):
        self.assertEqual(len(GATEWAY_TOOL_NAMES), 8)
        for marker in ('run_command', 'run_command.sudo', 'approve_privileged_request', 'list_instructions'):
            self.assertIn(marker, OPERATIONS)


class GatewayHTTPTests(_GatewayHTTPMixin, unittest.TestCase):
    def test_load_config_round_trip(self):
        with tempfile.TemporaryDirectory(prefix='gateway-cfg-') as tmp:
            root = Path(tmp)
            cfg = _write_gateway_config(root, 1, 2)
            backends, clients = load_config(cfg)
            self.assertEqual(set(backends), {'alpha', 'beta'})
            self.assertEqual(len(clients), 1)
            self.assertEqual(clients[0].token, _CLIENT_TOKEN)
            self.assertIn('run_command.sudo', clients[0].grants['alpha'])

    def test_rejects_public_plain_http_and_group_readable_token(self):
        from ai_bridge.gateway import load_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = _write_gateway_config(root, 1, 2)
            data = json.loads(config.read_text())
            credential = root / data['clients'][0]['token_file']
            credential.chmod(0o640)
            with self.assertRaisesRegex(ValueError, 'private regular files'):
                load_config(config)
            credential.chmod(0o600)
            data['backends']['alpha']['url'] = 'http://192.0.2.1/mcp'
            config.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'loopback or Tailscale IP'):
                load_config(config)

    def test_tools_list_is_exactly_eight_approved_names(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                tools = self.rpc(base, 'tools/list', {})['tools']
                names = {row['name'] for row in tools}
                self.assertEqual(names, set(GATEWAY_TOOL_NAMES))

    def test_list_hosts_and_path_token_auth(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                hosts = self.tool(base, 'list_hosts', {})
                aliases = {row['host'] for row in hosts['hosts']}
                self.assertEqual(aliases, {'alpha', 'beta'})
                rendered = json.dumps(hosts)
                self.assertNotIn(_HOST_ALPHA_TOKEN, rendered)
                path_tools = self.rpc(base, 'tools/list', {}, token=None,
                                      path=f'/{_CLIENT_TOKEN}/mcp')['tools']
                self.assertEqual(len(path_tools), 8)

    def test_manage_cannot_stop_or_delete_and_remove_can(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                for action in ('stop', 'archive', 'cleanup_task'):
                    denied = self.tool(base, 'manage', {'host': 'alpha', 'action': action})
                    self.assertIn('error', denied)
                self.assertEqual(_read_calls(root / 'alpha'), [])
                for action in ('status', 'logs'):
                    self.tool(base, 'manage', {'host': 'alpha', 'action': action, 'job_id': 'j1'})
                chat = {'host': 'alpha', 'agent': 'claude', 'session_id': 's1'}
                for action in ('alias', 'unarchive'):
                    self.tool(base, 'manage', {**chat, 'action': action})
                self.tool(base, 'remove', {'host': 'alpha', 'action': 'stop', 'job_id': 'j1'})
                self.tool(base, 'remove', {**chat, 'action': 'archive'})
                self.tool(base, 'remove', {'host': 'alpha', 'action': 'cleanup_task', 'task_id': 't1'})
                calls = [(row['tool'], row.get('action'), row.get('confirm'))
                         for row in _read_calls(root / 'alpha')]
                self.assertEqual(calls, [
                    ('job_status', None, None), ('job_status', None, None),
                    ('agent_manage', 'alias', False), ('agent_manage', 'unarchive', False),
                    ('kill_job', None, None),
                    ('agent_manage', 'archive', False), ('agent_manage', 'cleanup_task', False),
                ])

    def test_list_hosts_shows_purpose_and_only_missing_operations(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            data = json.loads(cfg.read_text())
            data['backends']['alpha']['purpose'] = 'Main development machine'
            data['clients'][0]['grants']['beta'] = sorted(OPERATIONS - {'job.stop'})
            cfg.write_text(json.dumps(data))
            with self.gateway(cfg) as (base, *_):
                self.assertEqual(self.tool(base, 'list_hosts', {})['hosts'], [
                    {'host': 'alpha', 'purpose': 'Main development machine'},
                    {'host': 'beta', 'not_allowed': ['job.stop']},
                ])
            data['backends']['alpha']['purpose'] = 'two\nlines'
            cfg.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'purpose'):
                load_config(cfg)

    def test_descriptions_and_safety_hints(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                started = self.rpc(base, 'initialize', {
                    'protocolVersion': '2025-06-18', 'capabilities': {},
                    'clientInfo': {'name': 'gateway-test', 'version': '1'}})
                self.assertIn('destructive', started['instructions'])
                self.assertIn('list_instructions', started['instructions'])
                self.assertEqual([icon['sizes'] for icon in started['serverInfo']['icons']],
                                 [['128x128'], ['48x48']])
                tools = {row['name']: row for row in self.rpc(base, 'tools/list', {})['tools']}
                for tool, names in (('manage', ('generation',)), ('agent_send', ('remote', 'mode')),
                                    ('remove', ('confirm', 'allow_uninspectable'))):
                    for name in names:
                        self.assertTrue(tools[tool]['inputSchema']['properties'][name].get('description'), name)
                self.assertFalse(tools['manage']['annotations']['destructiveHint'])
                self.assertTrue(tools['remove']['annotations']['destructiveHint'])

    def test_run_command_routes_by_host(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                alpha = self.tool(base, 'run_command', {'host': 'alpha', 'command': 'printf routed'})
                beta = self.tool(base, 'run_command', {'host': 'beta', 'command': 'printf routed'})
                self.assertTrue(alpha['stdout'].startswith('alpha-ok'))
                self.assertTrue(beta['stdout'].startswith('beta-ok'))
                self.assertEqual(len(_read_calls(root / 'alpha')), 1)
                self.assertEqual(len(_read_calls(root / 'beta')), 1)

    def test_unknown_host_is_denied_without_backend_calls(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                result = self.tool(base, 'run_command', {'host': 'missing', 'command': 'printf nope'})
                self.assertIn('error', result)
                if 'automatic_retry' in result:
                    self.assertFalse(result['automatic_retry'])
                self.assertEqual(_read_calls(root / 'alpha'), [])
                self.assertEqual(_read_calls(root / 'beta'), [])

    def test_client_token_does_not_authenticate_backends(self):
        with self.backends() as (root, ports):
            alpha_base = f"http://127.0.0.1:{ports['alpha']}"
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.rpc(alpha_base, 'tools/list', {}, token=_CLIENT_TOKEN)
            self.assertEqual(err.exception.code, 404)
            self.assertEqual(_read_calls(root / 'alpha'), [])

    def test_backend_tokens_do_not_authenticate_gateway(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                with self.assertRaises(urllib.error.HTTPError) as err:
                    self.rpc(base, 'tools/list', {}, token=_HOST_ALPHA_TOKEN)
                self.assertEqual(err.exception.code, 404)

    def test_upstream_timeout_does_not_retry(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg, timeout=1) as (base, *_):
                result = self.tool(base, 'run_command', {
                    'host': 'alpha',
                    'command': 'sleep:3',
                    'timeout': 120,
                })
                self.assertIn('error', result)
                self.assertFalse(result.get('automatic_retry', True))
                self.assertEqual(len(_read_calls(root / 'alpha')), 1)

    def test_sudo_registers_pending_request_id_on_gateway(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                pending = self.tool(base, 'run_command', {
                    'host': 'alpha', 'command': 'privileged', 'sudo': True,
                })
                self.assertEqual(pending['status'], 'approval_required')
                self.assertEqual(pending['approval']['request_id'], FIXTURE_REQUEST_ID)
                self.assertEqual(pending['host'], 'alpha')
                method = pending['approval']['methods'][0]
                self.assertEqual(method['host'], 'alpha')

    def test_wrong_host_approval_denied_before_backend_dispatch(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                self.tool(base, 'run_command', {'host': 'alpha', 'command': 'privileged', 'sudo': True})
                wrong = self.tool(base, 'approve_privileged_request', {
                    'host': 'beta',
                    'request_id': FIXTURE_REQUEST_ID,
                    'code': '000000',
                })
                self.assertIn('error', wrong)
                self.assertEqual(wrong.get('outcome'), 'unavailable')
                if 'automatic_retry' in wrong:
                    self.assertFalse(wrong['automatic_retry'])
                beta_approvals = [r for r in _read_calls(root / 'beta')
                                  if r.get('tool') == 'approve_privileged_request']
                self.assertEqual(beta_approvals, [])
                ok = self.tool(base, 'approve_privileged_request', {
                    'host': 'alpha',
                    'request_id': FIXTURE_REQUEST_ID,
                    'code': '000000',
                })
                self.assertEqual(ok['status'], 'approved')
                self.assertEqual(len([r for r in _read_calls(root / 'alpha')
                                      if r.get('tool') == 'approve_privileged_request']), 1)

    def test_approve_without_gateway_pending_is_denied_before_dispatch(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                result = self.tool(base, 'approve_privileged_request', {
                    'host': 'alpha',
                    'request_id': FIXTURE_REQUEST_ID,
                    'code': '000000',
                })
                self.assertIn('error', result)
                self.assertEqual(_read_calls(root / 'alpha'), [])

    def test_job_and_list_instructions_preserve_ids(self):
        with self.backends() as (root, ports):
            cfg = _write_gateway_config(root / 'gw', ports['alpha'], ports['beta'])
            with self.gateway(cfg) as (base, *_):
                job = self.tool(base, 'run_command', {
                    'host': 'alpha', 'command': 'printf bg', 'background': True,
                })
                self.assertEqual(job['job_id'], 'job-alpha')
                listing = self.tool(base, 'manage', {'host': 'alpha', 'action': 'list'})
                self.assertEqual(listing['jobs'][0]['job_id'], 'job-alpha')
                huge = self.tool(base, 'run_command', {'host': 'alpha', 'command': 'pad:8000'})
                self.assertTrue(huge['stdout'].startswith('alpha-ok'))
                self.assertGreater(len(huge['stdout']), 1000)
                alpha_docs = self.tool(base, 'list_instructions', {'host': 'alpha'})
                self.assertEqual(alpha_docs['instructions'][0]['name'], 'alpha')


if __name__ == '__main__':
    unittest.main()
