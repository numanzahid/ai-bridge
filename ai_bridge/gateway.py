"""An optional MCP gateway for a fixed inventory of AI Bridge backends."""
from __future__ import annotations

import argparse
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import urlsplit

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

from . import __version__
from .icons import icons

NAME = re.compile(r'[a-z][a-z0-9-]{0,62}')
TOKEN = re.compile(r'[A-Za-z0-9_-]{32,256}')
TAILNET = ipaddress.ip_network('100.64.0.0/10')
REQUEST_CLIENT: ContextVar[Client | None] = ContextVar('gateway_client', default=None)
APPROVAL_ID = re.compile(r'[0-9A-F]{10}')
INSTRUCTIONS = (
    'Choose a host with list_hosts. Call list_instructions for that host before working on it. '
    'Reuse that host with returned job, session and approval IDs. '
    'Confirm high-risk destructive actions with the user before running them. '
    'Use manage for command and agent output. For a privileged request, show the target, exact operation '
    'and request ID and wait for verified host approval or a user-provided authenticator code. '
    'After approval repeat the exact original call. Never guess or echo approval codes. '
    'An unknown outcome may already have run. Inspect the target before retrying.'
)


@dataclass(frozen=True)
class Backend:
    url: str
    token: str = field(repr=False)
    host_header: str | None = None
    purpose: str | None = None


@dataclass(frozen=True)
class Client:
    token: str = field(repr=False)
    grants: dict[str, frozenset[str]]


def _read_private(path: Path, max_bytes: int) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o077):
            raise ValueError('Gateway configuration and credential files must be private regular files.')
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError('Gateway configuration or credential exceeds its size limit.')
    return raw.decode()


def _token(root: Path, value: str) -> str:
    token = _read_private(root / value, 512).strip()
    if not TOKEN.fullmatch(token):
        raise ValueError('Gateway credentials must use 32-256 URL-safe characters.')
    return token


def _endpoint(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme not in ('https', 'http') or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or url.path != '/mcp'
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)):
        raise ValueError('Use a fixed backend URL ending in /mcp, with a separate credential file.')
    if url.scheme == 'http':
        try:
            address = ipaddress.ip_address(url.hostname)
        except ValueError:
            raise ValueError('HTTP backends need a loopback or Tailscale IP; use HTTPS for DNS names.') from None
        if not (address.is_loopback or address in TAILNET):
            raise ValueError('HTTP backends need a loopback or Tailscale IP.')
    # Parse the port here so malformed endpoints fail at startup.
    _ = url.port
    return value


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate key in gateway configuration.')
    return obj


def load_config(path: Path) -> tuple[dict[str, Backend], tuple[Client, ...]]:
    from .gateway_tools import OPERATIONS
    data = json.loads(_read_private(path, 65536), object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or set(data) != {'backends', 'clients'}:
        raise ValueError('Gateway configuration needs backends and clients.')
    backend_data, client_data = data['backends'], data['clients']
    if not isinstance(backend_data, dict) or not backend_data or not isinstance(client_data, list) or not client_data:
        raise ValueError('Configure at least one backend and client.')
    backends = {}
    for alias, spec in backend_data.items():
        if (not NAME.fullmatch(alias) or not isinstance(spec, dict)
                or not {'url', 'token_file'} <= spec.keys()
                or spec.keys() - {'url', 'token_file', 'host_header', 'purpose'}):
            raise ValueError('Invalid gateway backend definition.')
        header = spec.get('host_header')
        if header is not None and (not isinstance(header, str) or not re.fullmatch(r'[a-zA-Z0-9.\[\]:-]+', header)):
            raise ValueError('Invalid backend Host header.')
        purpose = spec.get('purpose')
        if purpose is not None and (not isinstance(purpose, str) or not 1 <= len(purpose) <= 200
                                    or not purpose.isprintable()):
            raise ValueError('A backend purpose must be 1-200 printable characters.')
        # host_header is used for a backend's existing DNS-rebinding checks.
        backends[alias] = Backend(_endpoint(spec['url']), _token(path.parent, spec['token_file']),
                                  header, purpose)
    if len({backend.url for backend in backends.values()}) != len(backends):
        raise ValueError('A backend URL can only have one gateway host alias.')
    clients = []
    used_tokens = {backend.token for backend in backends.values()}
    privileged_backends = {}
    for spec in client_data:
        if not isinstance(spec, dict) or set(spec) != {'token_file', 'grants'}:
            raise ValueError('Each gateway client needs a token_file and grants.')
        token = _token(path.parent, spec['token_file'])
        if token in used_tokens:
            raise ValueError('Gateway client credentials must be unique and separate from backend credentials.')
        used_tokens.add(token)
        grants = spec['grants']
        if not isinstance(grants, dict) or not grants or grants.keys() - backends.keys():
            raise ValueError('Client grants must name configured hosts.')
        scope = {}
        for alias, actions in grants.items():
            if not isinstance(actions, list) or not actions or any(not isinstance(a, str) for a in actions):
                raise ValueError('Client grants must list allowed operations.')
            allowed = frozenset(actions)
            if allowed - OPERATIONS:
                raise ValueError('Unknown gateway operation in client grants.')
            if 'approve_privileged_request' in allowed and 'run_command.sudo' not in allowed:
                raise ValueError('Approving requests requires permission to run privileged commands.')
            if 'run_command.sudo' in allowed:
                credential = backends[alias].token
                if privileged_backends.get(credential, token) != token:
                    raise ValueError('Use one privileged gateway client per backend approval store.')
                privileged_backends[credential] = token
            scope[alias] = allowed
        clients.append(Client(token, scope))
    return backends, tuple(clients)


class Gateway:
    def __init__(self, backends, clients, timeout=135):
        self.backends = backends
        self.clients = clients
        self.timeout = timeout
        self.slots = asyncio.Semaphore(12)
        self.pending: dict[tuple[str, str], float] = {}

    def hosts(self):
        """Granted hosts with their purpose, listing only what each one does not allow."""
        from .gateway_tools import OPERATIONS
        client = REQUEST_CLIENT.get()
        rows = []
        for host, actions in sorted(client.grants.items()) if client else ():
            row = {'host': host}
            if self.backends[host].purpose:
                row['purpose'] = self.backends[host].purpose
            if OPERATIONS - actions:
                row['not_allowed'] = sorted(OPERATIONS - actions)
            rows.append(row)
        return rows

    async def call(self, host, operation, backend_tool, args):
        client = REQUEST_CLIENT.get()
        if client is None or operation not in client.grants.get(host, ()):
            return {'host': host, 'outcome': 'unavailable',
                    'error': 'Host or operation is unavailable to this client.', 'automatic_retry': False}
        backend = self.backends[host]
        now = time.monotonic()
        self.pending = {key: expiry for key, expiry in self.pending.items() if expiry > now}
        if operation == 'approve_privileged_request' and (host, args.get('request_id')) not in self.pending:
            return {'host': host, 'outcome': 'unavailable',
                    'error': 'Issue the original privileged call through this gateway first.',
                    'automatic_retry': False}
        if self.slots.locked():
            return {'host': host, 'outcome': 'unavailable',
                    'error': 'Gateway is busy. This call was not dispatched.', 'automatic_retry': False}
        request_id = secrets.token_hex(8)
        headers = {'Authorization': 'Bearer ' + backend.token}
        if backend.host_header:
            headers['Host'] = backend.host_header
        dispatched = False
        try:
            async with self.slots, asyncio.timeout(self.timeout), httpx2.AsyncClient(
                headers=headers, timeout=self.timeout, follow_redirects=False, trust_env=False,
            ) as http:
                async with streamable_http_client(backend.url, http_client=http) as streams:
                    async with ClientSession(*streams[:2]) as session:
                        await session.initialize()
                        dispatched = True
                        result = await session.call_tool(backend_tool, args)
            if result.is_error:
                return {'host': host, 'request_id': request_id, 'outcome': 'unknown',
                        'error': 'Backend rejected or failed the MCP tool call.', 'automatic_retry': False}
            value = result.structured_content
            if isinstance(value, dict) and set(value) == {'result'} and isinstance(value['result'], str):
                # The SDK represents a standalone tool's string return both as
                # text and as a structured result wrapper.
                value = json.loads(value['result'])
            if value is None and len(result.content) == 1 and result.content[0].type == 'text':
                value = json.loads(result.content[0].text)
            if backend_tool == 'list_jobs' and isinstance(value, list):
                value = {'jobs': value}
            if not isinstance(value, dict):
                raise ValueError('Unexpected backend result.')
        except Exception:
            return {'host': host, 'request_id': request_id,
                    'outcome': 'unknown' if dispatched else 'unavailable',
                    'error': 'Backend result was unavailable.' if dispatched else 'Could not connect to backend.',
                    'automatic_retry': False}
        approval = value.get('approval')
        if operation == 'run_command.sudo' and value.get('status') == 'approval_required' and isinstance(approval, dict):
            pending_id = approval.get('request_id')
            if isinstance(pending_id, str) and APPROVAL_ID.fullmatch(pending_id):
                if len(self.pending) >= 256:
                    self.pending.pop(next(iter(self.pending)))
                self.pending[host, pending_id] = time.monotonic() + 600
                for method in approval.get('methods') or ():
                    if isinstance(method, dict) and method.get('tool') == 'approve_privileged_request':
                        method['host'] = host
                tip = approval.get('approve_with_authenticator')
                if isinstance(tip, dict):
                    tip['host'] = host
        elif operation == 'approve_privileged_request' and value.get('status') == 'approved':
            self.pending.pop((host, args['request_id']), None)
        credentials = [item.token for item in self.backends.values()] + [item.token for item in self.clients]
        if backend_tool == 'approve_privileged_request' and isinstance(args.get('code'), str):
            credentials.append(args['code'])

        def redact(item):
            if isinstance(item, str):
                for secret in credentials:
                    if secret:
                        item = item.replace(secret, '[REDACTED]')
                return item
            if isinstance(item, list):
                return [redact(entry) for entry in item]
            if isinstance(item, dict):
                return {redact(key): redact(entry) for key, entry in item.items()}
            return item

        return {'host': host, **redact({key: val for key, val in value.items() if key != 'host'})}


class Auth:
    def __init__(self, app, clients):
        self.app = app
        self.clients = clients

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        path = scope['path']
        if path == '/healthz' and scope['method'] == 'GET':
            return await self.reply(send, 200, b'ok')
        headers = [value for key, value in scope.get('headers', ()) if key == b'authorization']
        if path == '/mcp' and len(headers) == 1 and headers[0].startswith(b'Bearer '):
            supplied = headers[0][7:]
        elif not headers and path.startswith('/') and path.endswith('/mcp') and path.count('/') == 2:
            supplied = path[1:-4].encode()
            scope = dict(scope, path='/mcp', raw_path=b'/mcp')
        else:
            return await self.reply(send, 404, b'not found')
        principal = None
        for client in self.clients:
            if hmac.compare_digest(client.token.encode(), supplied):
                principal = client
        if principal is None:
            return await self.reply(send, 404, b'not found')
        context = REQUEST_CLIENT.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            REQUEST_CLIENT.reset(context)

    @staticmethod
    async def reply(send, status, body):
        await send({'type': 'http.response.start', 'status': status,
                    'headers': [(b'content-type', b'text/plain')]})
        await send({'type': 'http.response.body', 'body': body})


def build_app(gateway: Gateway, allowed_hosts: list[str], allowed_origins: list[str] | None = None):
    from .gateway_tools import register_tools
    server = MCPServer(name='ai-bridge-gateway', title='AI Bridge', version=__version__, icons=icons(),
                       instructions=INSTRUCTIONS)
    register_tools(server, gateway)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                          allowed_hosts=allowed_hosts, allowed_origins=allowed_origins or [])
    mcp = server.streamable_http_app(streamable_http_path='/mcp', stateless_http=True,
                                    json_response=True, transport_security=security)
    return Auth(mcp, gateway.clients)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--allow-host', action='append', default=[])
    parser.add_argument('--allow-origin', action='append', default=[])
    options = parser.parse_args()
    try:
        backends, clients = load_config(options.config)
    except (OSError, ValueError, TypeError):
        parser.error('Invalid gateway configuration. Check the file format, permissions and configured grants.')
    allowed_hosts = [f'127.0.0.1:{options.port}', f'localhost:{options.port}',
                     f'[::1]:{options.port}', *options.allow_host]
    app = build_app(Gateway(backends, clients), allowed_hosts, options.allow_origin)
    uvicorn.run(app, host=options.host, port=options.port, log_level='warning',
                access_log=False, proxy_headers=False, timeout_graceful_shutdown=10)


if __name__ == '__main__':
    main()
