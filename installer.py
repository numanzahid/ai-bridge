#!/usr/bin/env python3
"""Terminal update/setup flow with numbered steps and verified completion."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import deploy
from ai_bridge.local_instructions import install as install_local_instructions
from uninstall import OWNED_DROPIN, follow_current_dropin

UNIT_FILE = Path('/etc/systemd/system/ai-bridge.service')
PASS_FILE = Path('/etc/ai-bridge/sudo.pass')
# Stdin is "password\npassword"; sudo consumes the first line when it asks for one.
STORE_PASSWORD = """
import os,sys,tempfile
from pathlib import Path
path=Path(sys.argv[1])
fd,name=tempfile.mkstemp(prefix=".sudo-pass-",dir=path.parent)
try:
    with os.fdopen(fd,"wb") as stream:
        os.fchmod(stream.fileno(),0o600)
        stream.write(sys.stdin.buffer.read().split(b"\\n")[-1])
        stream.flush();os.fsync(stream.fileno())
    os.replace(name,path)
finally:
    if os.path.exists(name):os.unlink(name)
"""


def say(message):
    print(message, flush=True)


def run_command(argv, label, *, interactive=False):
    if interactive:
        subprocess.run(argv, check=True)
        return
    started = time.monotonic()
    with subprocess.Popen(argv) as process:
        while True:
            try:
                code = process.wait(timeout=5)
                break
            except subprocess.TimeoutExpired:
                say(f'    {label}: still working ({int(time.monotonic() - started)}s elapsed).')
            except KeyboardInterrupt:
                process.terminate()
                raise
    if code:
        raise RuntimeError(f'{label} failed (exit {code}).')


def read_settings(path):
    settings = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, separator, value = line.partition('=')
        if separator:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            settings[key.strip()] = value
    return settings


def service_state():
    result = subprocess.run(['systemctl', 'show', 'ai-bridge', '--no-pager',
                             '--property=ActiveState', '--property=SubState', '--property=MainPID',
                             '--property=ExecStart'], capture_output=True, text=True, check=True, timeout=5)
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def process_executable(pid):
    try:
        return Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')[0].decode()
    except (OSError, UnicodeDecodeError):
        return ''


def live_info(settings):
    # Keep credentials in memory/headers. Never print settings, request headers or response bodies.
    port = int(settings.get('AI_BRIDGE_PORT') or '8765')
    base = f'http://127.0.0.1:{port}'
    with urllib.request.urlopen(base + '/healthz', timeout=2) as response:
        if response.read(16) != b'ok':
            raise ValueError('Health check did not return ok.')
    headers = {'Authorization': 'Bearer ' + settings['AI_BRIDGE_TOKEN'],
               'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
    allowed_host = settings.get('AI_BRIDGE_ALLOWED_HOSTS', '').split(',')[0].strip()
    if allowed_host:
        headers['Host'] = allowed_host
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'system_info', 'arguments': {}}}
    request = urllib.request.Request(base + '/mcp', data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=3) as response:
        payload = json.load(response)
    return json.loads(payload['result']['content'][0]['text'])


class Installer:
    def __init__(self, source=None, root=None, env_file=Path('/etc/ai-bridge/ai-bridge.env'), unit=UNIT_FILE):
        self.unit = Path(unit)
        self.drop_in = self.unit.with_name(self.unit.name + '.d') / 'follow-current.conf'
        self.source = Path(source or Path(__file__).resolve().parent)
        self.root = Path(root or Path.home() / '.local/share/ai-bridge')
        self.env_file = Path(env_file)
        self.current_step = 'preparation'

    def step(self, number, total, text):
        self.current_step = text
        say(f'\n[{number}/{total}] {text}')

    def sudo(self, *args):
        return ([] if os.geteuid() == 0 else ['sudo']) + list(args)

    def follows_current(self):
        """True when the service starts from 'current', so updates need no root."""
        return self.drop_in.is_file()

    def require_install(self):
        if not (self.root / 'current').is_dir():
            raise ValueError('No installation found for this account. Run bash install.sh first.')

    def authenticate(self):
        self.require_install()
        if self.follows_current():
            say("    The service follows 'current'. No Linux password is needed.")
            return
        say('    Your Linux password may be requested. It stays hidden; authenticator codes are visible.')
        if os.geteuid() != 0:
            run_command(['sudo', '-v'], 'Checking installation privileges', interactive=True)

    def enroll(self, *, offer=False):
        settings = read_settings(self.env_file)
        python = self.root / 'current/venv/bin/python'
        script = self.root / 'current/app/ai_bridge/approvals.py'
        args = [str(python), '-I', str(script), '--env-file', str(self.env_file)]
        if settings.get('AI_BRIDGE_STATE_DIR'):
            args += ['--state-dir', settings['AI_BRIDGE_STATE_DIR']]
        result = subprocess.run(args + ['totp-status'], capture_output=True, text=True, check=True, timeout=5)
        enrolled = json.loads(result.stdout).get('authenticator') in ('ready', 'locked')
        if enrolled and settings.get('AI_BRIDGE_SUDO_TOTP_SECRET'):
            say('    Authenticator already enrolled. Keeping your existing setup; no new code needed.')
            return
        if offer and input('    Set up phone authenticator approval now? [Y/n] ').strip().lower() in ('n', 'no'):
            say('    Skipped. Host approval remains available. Set up later: bash install.sh --setup-authenticator')
            return
        say('    Opening authenticator setup. Scan the QR and enter the six-digit code shown by your app.')
        run_command(args + ['totp-rotate' if enrolled else 'totp-setup'], 'Authenticator setup', interactive=True)

    def request_restart(self, state):
        pid = state.get('MainPID', '0')
        if self.follows_current():
            if pid != '0':
                # Restart=always brings it back on whatever 'current' points to.
                try:
                    os.kill(int(pid), signal.SIGTERM)
                    return
                except ProcessLookupError:
                    return
                except PermissionError:
                    pass
            elif state.get('ActiveState') == 'activating':
                return
        run_command(self.sudo('systemctl', '--no-block', 'restart', 'ai-bridge'), 'Requesting service restart')

    def restart(self, *, timeout=180, use_systemctl=False):
        expected = deploy.release_info((self.root / 'current').resolve())['version']
        expected_executable = str((self.root / 'current').resolve() / 'venv/bin/python')
        previous_state = service_state()
        before = previous_state.get('MainPID', '0')
        settings = read_settings(self.env_file)
        say('    Requesting restart. Waiting for the old server to stop and the new server to respond...')
        if use_systemctl:
            run_command(self.sudo('systemctl', '--no-block', 'restart', 'ai-bridge'), 'Requesting service restart')
        else:
            self.request_restart(previous_state)
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            state = service_state()
            active, substate = state.get('ActiveState', 'unknown'), state.get('SubState', 'unknown')
            say(f'    Service: {active}/{substate} | {int(time.monotonic() - started)}s elapsed')
            if active == 'failed':
                raise RuntimeError('Service failed to start. Check: sudo journalctl -u ai-bridge -n 50')
            pid = state.get('MainPID', '0')
            if active == 'active' and substate == 'running' and pid not in ('0', before) \
                    and (process_executable(pid) == expected_executable if self.follows_current()
                         else expected_executable in state.get('ExecStart', '')):
                try:
                    info = live_info(settings)
                    if info.get('bridge_version') == expected:
                        return info
                except (OSError, ValueError, KeyError, TypeError):
                    say('    Waiting for the new version and authenticated health check...')
            time.sleep(2)
        raise RuntimeError('Restart timed out. Check: systemctl status ai-bridge --no-pager')

    def complete(self, info, release=None):
        say('\nCOMPLETE — AI Bridge is running and the authenticated health check passed.')
        say(f'    Version: {info["bridge_version"]}')
        say(f'    Authenticator: {info.get("sudo_authenticator", "unknown")}')
        if release and (release / 'test-summary.json').is_file():
            summary = json.loads((release / 'test-summary.json').read_text())
            say(f'    Tests: {summary["passed"]} passed, {summary["failed"]} failed, '
                f'{summary["errors"]} errors, {summary["skipped"]} skipped.')
        if info.get('sudo_authenticator') == 'unavailable':
            say('    Authenticator needs attention. Run: bash install.sh --setup-authenticator')
        say('    Reconnect your MCP client. You can close this terminal; no more input is needed.')

    def local_agent_instructions(self):
        say('    Updating local Codex and Claude Code tool preferences (web MCP guidance stays separate).')
        for result in install_local_instructions():
            say(f'    {result["status"]}: {result["path"]}')
        say('    Start new local agent sessions to load these preferences.')

    def update(self):
        self.step(1, 5, 'Checking installation and privileges')
        self.authenticate()
        current = deploy.release_info((self.root / 'current').resolve())['version']
        target = deploy.versioning.check(self.source)
        say(f'    Current: {current} | New: {target}')
        self.step(2, 5, 'Building the new release and running tests')
        release = deploy.stage(self.root, self.source)
        self.step(3, 5, 'Activating the tested release')
        previous = (self.root / 'current').resolve()
        run_command(['bash', str(self.source / 'install.sh'), '--activate', str(release)], 'Activating release')
        self.local_agent_instructions()
        self.step(4, 5, 'Checking authenticator setup')
        self.enroll(offer=True)
        self.step(5, 5, 'Restarting and verifying the service')
        try:
            info = self.restart()
        except RuntimeError:
            if not self.follows_current() or previous == Path(release).resolve():
                raise
            say('    The new release did not start. Going back to the previous one...')
            deploy.activate(self.root, previous, rollback=True)
            self.restart()
            raise RuntimeError(f'The new release did not start. {previous.name} is running again.') from None
        self.clean_up()
        self.complete(info, release)

    def clean_up(self):
        """Remove old releases after a healthy update. A problem here never fails the update."""
        releases = self.root / 'releases'
        try:
            # The service file may still name an older release, used if the override is removed.
            named = []
            if self.unit.is_file():
                pattern = re.escape(str(releases)) + r'/([^/\s]+)'
                named = [releases / name for name in re.findall(pattern, self.unit.read_text())]
            removed = deploy.prune(self.root, named)
        except (OSError, ValueError) as error:
            say(f'    Old releases were not cleaned up: {error}')
            return
        say(f'    Removed {len(removed)} old release(s). Kept current, previous and any still needed.')

    def follow_current(self):
        self.step(1, 2, 'Writing the service override')
        self.require_install()
        home = Path.home()
        if self.root != home / '.local/share/ai-bridge' or not re.fullmatch(r'[A-Za-z0-9._/-]+', str(home)):
            raise ValueError('This needs the default install path with no spaces or quotes in it.')
        service_user = subprocess.run(['systemctl', 'show', 'ai-bridge', '--property=User', '--value'],
                                      capture_output=True, text=True, check=True, timeout=5).stdout.strip()
        if (service_user or 'root') != pwd.getpwuid(os.getuid()).pw_name:
            raise ValueError('Run this as the account the ai-bridge service uses.')
        say("    After this, code this account puts in 'current' can go live without your password.")
        with tempfile.NamedTemporaryFile('w', prefix='ai-bridge-dropin-') as stream:
            stream.write(OWNED_DROPIN + follow_current_dropin(home))
            stream.flush()
            run_command(self.sudo('install', '-D', '-o', 'root', '-g', 'root', '-m', '644',
                                  stream.name, str(self.drop_in)), 'Installing override', interactive=True)
        run_command(self.sudo('systemctl', 'daemon-reload'), 'Reloading systemd', interactive=True)
        self.step(2, 2, 'Restarting and verifying the service')
        try:
            info = self.restart(use_systemctl=True)
        except RuntimeError as error:
            raise RuntimeError(f'{error} To undo, delete {self.drop_in}, then reload systemd and restart.') from None
        self.complete(info)

    def set_sudo_password(self, *, account=None):
        self.step(1, 2, 'Saving the sudo password for approved commands')
        self.require_install()
        if os.geteuid() == 0:
            raise ValueError('A root service does not use a sudo password.')
        account = account or pwd.getpwuid(os.getuid()).pw_name
        password = getpass.getpass(f'    Sudo password for {account} (hidden): ')
        if not password or '\n' in password:
            raise ValueError('No password entered. Nothing was changed.')
        ask = ['sudo', '-k', '-S', '-p', '']
        if subprocess.run(ask + ['-v'], input=password + '\n', text=True, capture_output=True, timeout=30).returncode:
            raise ValueError('That password did not work. Nothing was changed.')

        def as_root(argv, stdin):
            subprocess.run(ask + argv, input=stdin, text=True, check=True, timeout=30)

        as_root(['python3', '-c', STORE_PASSWORD, str(PASS_FILE)], password + '\n' + password)
        say(f'    Verified and stored in {PASS_FILE} (root only).')
        if f'\n# LoadCredential=sudo_pass:{PASS_FILE}\n' in self.unit.read_text():
            as_root(['sed', '-i', 's|^# LoadCredential=sudo_pass:|LoadCredential=sudo_pass:|', str(self.unit)],
                    password + '\n')
            as_root(['systemctl', 'daemon-reload'], password + '\n')
        self.step(2, 2, 'Restarting so the service loads it')
        self.complete(self.restart())

    def setup(self):
        self.step(1, 3, 'Checking installation and privileges')
        self.authenticate()
        self.step(2, 3, 'Setting up your phone authenticator')
        self.enroll()
        self.step(3, 3, 'Restarting and verifying the service')
        self.complete(self.restart())

    def restart_only(self):
        self.step(1, 2, 'Checking installation and privileges')
        self.authenticate()
        self.step(2, 2, 'Restarting and verifying the service')
        self.complete(self.restart())

    def finish_install(self):
        self.local_agent_instructions()
        self.step(1, 2, 'Checking authenticator setup')
        if os.geteuid() == 0:
            say('    Root service: privileged approval does not apply.')
        else:
            self.enroll(offer=True)
        self.step(2, 2, 'Starting and verifying the service')
        self.complete(self.restart())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('update', 'setup-authenticator', 'restart', 'finish-install',
                                           'follow-current', 'set-sudo-password'))
    args = parser.parse_args(argv)
    if os.environ.get('AI_BRIDGE_CHILD') or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print('Run this command in a host terminal. Use --stage for unattended staging.', file=sys.stderr)
        return 2
    installer = Installer()
    try:
        {'update': installer.update, 'setup-authenticator': installer.setup,
         'restart': installer.restart_only, 'finish-install': installer.finish_install,
         'follow-current': installer.follow_current,
         'set-sudo-password': installer.set_sudo_password}[args.action]()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired, EOFError, KeyboardInterrupt) as error:
        # Avoid dumping command arguments or HTTP response bodies into terminal/logs.
        say(f'\nFAILED or cancelled during: {installer.current_step}.')
        say(f'    {str(error) or "Cancelled by user."}')
        say('    For service details: systemctl status ai-bridge --no-pager')
        say('    To retry a restart with progress: bash install.sh --restart')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
