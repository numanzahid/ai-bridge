# Multi-host gateway

The gateway puts several AI Bridge hosts behind one MCP endpoint. Your client sees
eight tools instead of 18 per host, and every call names its target with `host`.

```text
MCP client -> HTTPS + gateway token -> gateway -> server-a  bridge (same machine)
                                               -> server-b  bridge (private network)
                                               -> server-c  bridge (private network)
```

All hosts are equal: there is no default or main machine. Each one still runs its
own bridge, which does the actual work. Jobs, chats, files, credentials and sudo
approvals stay on that host. The gateway only routes calls.

For a single machine, register the standalone bridge directly ([setup](setup.md)).

- [Tools](#tools)
- [Set up](#set-up)
- [Private backends](#private-backends)
- [Publish the gateway](#publish-the-gateway)
- [Replace an existing endpoint](#replace-an-existing-endpoint)
- [Grants](#grants)
- [Operate](#operate)

## Tools

| Tool | Purpose | Main arguments |
|---|---|---|
| `list_hosts` | List hosts and what each is for, or show one host's system facts | `host` (optional) |
| `run_command` | Run a shell command, now or as a background job | `command`, `cwd`, `sudo`, `background` |
| `manage` | List, check and read logs from jobs; rename or unarchive a chat | `action`, `job_id` |
| `remove` | Stop a job, archive a chat, or delete a task workspace | `action` |
| `agent_read` | List agents, models, task workspaces or chats; read one chat | `view`, `agent`, `session_id` |
| `agent_send` | Start an agent turn or resume an exact chat | `agent`, `prompt`, `session_id` |
| `list_instructions` | List host instruction documents or skills | `kind` |
| `approve_privileged_request` | Submit an authenticator code for a pending request | `request_id`, `code` |

Every tool except `list_hosts` requires `host`.

`manage` never stops or deletes anything, so you can let your client run it without
asking. Keep approval on for `remove`, `run_command` and `agent_send`.

```json
{"host": "server-b", "command": "docker ps"}
```

```json
{"host": "server-b", "command": "apt-get update", "sudo": true, "background": true}
```

```json
{"host": "server-b", "action": "logs", "job_id": "<job id>", "log_offset": 0}
```

The standalone file and SSH tools aren't exposed; read and edit files with
`run_command`. The gateway also doesn't forward a host's MCP resources, prompt
templates or custom server instructions.

### Output limits

- Foreground commands return 4 KiB of combined output and say when it was cut.
  `max_output_bytes` raises the limit (up to 65536), within the host's own limit.
- Use `background=true` for long commands or output you want to page through.
  Foreground commands stop at 120 seconds.
- `manage(action="status")` returns no output tail. Read output with `action="logs"`,
  following `next_offset_bytes` and `generation`.
- Chat history defaults to 10 messages of 400 characters, without tool events.

## Set up

Pick one host to run the gateway. It needs an AI Bridge 4.0.0 or later install and
a network path to every other bridge. Run these as the service account.

### 1. Create the credentials

```bash
mkdir -m 700 ~/.config/ai-bridge-gateway
cd ~/.config/ai-bridge-gateway
umask 077

# Token your MCP client will use
python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > client.token

# Each backend's own token, copied without printing it
sed -n 's/^AI_BRIDGE_TOKEN=//p' /etc/ai-bridge/ai-bridge.env > server-a.token
ssh server-b "sed -n 's/^AI_BRIDGE_TOKEN=//p' /etc/ai-bridge/ai-bridge.env" > server-b.token
```

The client token must differ from every backend token. Keep tokens out of command
arguments, logs, source control and chat.

### 2. Write `gateway.json`

```json
{
  "backends": {
    "server-a": {
      "url": "http://127.0.0.1:8765/mcp",
      "token_file": "server-a.token",
      "purpose": "Main development machine"
    },
    "server-b": {
      "url": "http://100.64.0.2:8771/mcp",
      "token_file": "server-b.token",
      "host_header": "127.0.0.1:8765"
    }
  },
  "clients": [{
    "token_file": "client.token",
    "grants": {
      "server-a": ["list_hosts.inspect", "run_command", "job.list", "job.status", "job.logs", "job.stop"],
      "server-b": ["list_hosts.inspect", "agent_read.agents", "agent_read.sessions", "agent_read.history"]
    }
  }]
}
```

- The backend key is the `host` alias: lowercase letters, digits and hyphens.
- `url` ends in `/mcp`. Use HTTPS for DNS names. Plain HTTP is accepted only for
  loopback and Tailscale IPv4 addresses.
- `purpose` is optional: up to 200 characters that `list_hosts` shows, so the
  assistant can pick the right machine.
- `host_header` satisfies the backend's host check when connecting by IP. Use
  `127.0.0.1:<backend port>`.
- Token paths are relative to the config folder. The config and token files must
  be private (mode 0600).
- `grants` lists what this client may do on each host ([grants](#grants)).

### 3. Run it as a user service

Save this as `~/.config/systemd/user/ai-bridge-gateway.service`, with your public
hostname in place of `bridge.example.com`:

```ini
[Unit]
Description=AI Bridge gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/.local/share/ai-bridge/current/app
Environment=PYTHONUNBUFFERED=1
ExecStart=%h/.local/share/ai-bridge/current/venv/bin/python -m ai_bridge.gateway \
  --config %h/.config/ai-bridge-gateway/gateway.json \
  --host 127.0.0.1 --port 8766 \
  --allow-host bridge.example.com \
  --allow-origin https://claude.ai \
  --allow-origin https://claude.com \
  --allow-origin https://chatgpt.com
Restart=on-failure
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=default.target
```

```bash
sudo loginctl enable-linger "$USER"     # keep it running after logout and reboot
systemctl --user daemon-reload
systemctl --user enable --now ai-bridge-gateway
curl --fail http://127.0.0.1:8766/healthz
```

Repeat `--allow-host` for every authority your proxy forwards, such as
`bridge.example.com:8443` for a non-default port.

## Private backends

Backends don't need a public address. Keep `AI_BRIDGE_HOST=127.0.0.1`, which the
installer's health check expects, and expose the port to your private network only.

With Tailscale Serve, run this on the backend, add the tailnet hostname to
`AI_BRIDGE_ALLOWED_HOSTS`, and restart the bridge:

```bash
sudo tailscale serve --bg 8765
```

The gateway URL is then `https://server-b.<tailnet>.ts.net/mcp`, with no
`host_header`.

Or forward a port on the Tailscale IP with a systemd socket (the `server-b`
example above):

```ini
# /etc/systemd/system/ai-bridge-tailnet.socket
[Socket]
ListenStream=100.64.0.2:8771
FreeBind=yes

[Install]
WantedBy=sockets.target
```

```ini
# /etc/systemd/system/ai-bridge-tailnet.service
[Unit]
Requires=ai-bridge-tailnet.socket

[Service]
User=<service user>
NoNewPrivileges=yes
ExecStart=/lib/systemd/systemd-socket-proxyd 127.0.0.1:8765
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ai-bridge-tailnet.socket
```

The path to `systemd-socket-proxyd` is `/usr/lib/systemd/` on some distributions.
Use your tailnet's access rules to limit who can reach the port.

Once the gateway reaches a backend privately, remove any tunnel or proxy route
that published it, and check that the old public URL no longer answers.

## Publish the gateway

The gateway listens on localhost. Point an HTTPS tunnel or reverse proxy you
control at `http://127.0.0.1:8766`, the same way as for a standalone bridge. With
Tailscale Funnel:

```bash
sudo tailscale funnel --bg 8766
```

Connect the client with either form:

| Auth form | Connector setting |
|---|---|
| Bearer header (preferred) | URL `https://bridge.example.com/mcp` + header `Authorization: Bearer <TOKEN>` |
| Token in path | `https://bridge.example.com/<TOKEN>/mcp` |

The client should list eight tools. Check a harmless command on every host, then
a background job, and confirm that `sudo=true` asks for approval.

## Replace an existing endpoint

To move a published standalone bridge behind the gateway without changing the
client's URL or token:

1. Set up the gateway as above, but leave the public route where it is.
2. Back up `/etc/ai-bridge/ai-bridge.env` somewhere private.
3. Make the current bridge token the gateway's client token:
   `(umask 077; sed -n 's/^AI_BRIDGE_TOKEN=//p' /etc/ai-bridge/ai-bridge.env > ~/.config/ai-bridge-gateway/client.token)`
4. Give the local bridge a new token with `sudoedit /etc/ai-bridge/ai-bridge.env`,
   then `sudo systemctl restart ai-bridge`.
5. Copy the new token into the local backend's token file, as in step 1 of set up,
   and run `systemctl --user restart ai-bridge-gateway`.
6. Point the public route at port 8766 instead of the bridge port.
7. Refresh or reconnect the connector so the client loads the eight tools. Remove
   connectors for the other hosts.

The connector is unavailable between steps 4 and 6. Do this from a host terminal,
not through the bridge. To go back, restore the backup, point the route at the
bridge port again and restart `ai-bridge`.

That token now reaches every host it has grants for. After this change, the token
in `ai-bridge.env` is internal: don't give it to clients.

## Grants

| Tool | Grants |
|---|---|
| `list_hosts` | Lists only granted hosts, with `not_allowed` for any that have less than full access. System facts need `list_hosts.inspect` |
| `run_command` | `run_command`; add `run_command.sudo` for `sudo=true` |
| `manage` | `job.list`, `job.status`, `job.logs`, `agent_manage.alias`, `agent_manage.unarchive` |
| `remove` | `job.stop`, `agent_manage.archive`, `agent_manage.cleanup_task` |
| `agent_read` | `agent_read.agents`, `agent_read.models`, `agent_read.tasks`, `agent_read.sessions`, `agent_read.history` |
| `agent_send` | `agent_send` |
| `list_instructions` | `list_instructions` |
| `approve_privileged_request` | `approve_privileged_request`, which requires `run_command.sudo` on that host |

Shell and agent access can do anything the backend's service account can,
including reading its saved jobs and chats, so narrower grants don't limit a
client that has either one. Use separate accounts and backends for users who
don't trust each other. Only one client may hold `run_command.sudo` per backend.

### Privileged approval

Approval happens on the backend, exactly as for a standalone bridge
([sudo approval](sudo-approval.md)). Run the approval command on that host, or give
your authenticator code to the assistant, then it repeats the exact call.
Confirm that a backend requires approval before you grant `run_command.sudo`.

The gateway remembers pending requests for 10 minutes and forwards a code only for
a request made through it. After a gateway restart, repeat the original call.

## Operate

**Update.** `bash install.sh --update` restarts the bridge, not the gateway. On the
gateway host, follow it with:

```bash
systemctl --user restart ai-bridge-gateway
```

**Add a host.** Add its token file, backend and grants, then restart the gateway.
The client's connector stays the same.

**Rotate tokens.** For the client token, replace `client.token`, restart the
gateway and update the connector. For a backend token, change it on that host,
restart its bridge, update the token file here and restart the gateway.

| Symptom | Check |
|---|---|
| Gateway won't start | File modes are 0600, tokens are 32+ characters, grant names are spelled right |
| 404 | Client token and `/mcp` path |
| 421 or 403 | `--allow-host` and `--allow-origin` |
| `Could not connect to backend` | The backend's service, URL and private network route |
| `Backend result was unavailable` | The call may have run. Inspect the host before retrying |
| `Host or operation is unavailable` | The client's grants for that host |
| `Gateway is busy` | 12 calls are already in progress; the call wasn't sent |

Calls are never retried or sent to a different host. Logs:
`journalctl --user -u ai-bridge-gateway`.

## Compact responses without the gateway

Set `AI_BRIDGE_RESPONSE_PROFILE=compact` on a standalone bridge to get small
replies over a direct connection: 4 KiB responses, 20-row pages, no log tail in
`job_status` unless asked, and 10-message history without tool events. The default
profile is unchanged.
