# Changelog

All notable changes to AI Bridge. Versions follow [Semantic Versioning](https://semver.org/);
see [releasing](docs/releasing.md) for when to bump which part.

## [Unreleased]

## [4.2.0] - 2026-12-24

### Changed
- New AI Bridge icon: one front door to several hosts.
- The gateway now sends the icon and the title "AI Bridge" to clients.

## [4.1.0] - 2026-12-24

### Added
- `install.sh --follow-current`: an opt-in service override so updates and restarts need no password,
  with automatic return to the previous release if a new one does not start.
- `--update` removes old releases after a passing health check, keeping the current and previous ones,
  any the service file names and any still in use.
- `install.sh --set-sudo-password` to save or replace the stored sudo password.

### Fixed
- Uninstall accepts the follow-current override.

## [4.0.0] - 2026-12-24

### Changed
- **Breaking, gateway only:** `manage` and `remove` replace `job` and `agent_manage`. `manage` lists
  and reads jobs and renames or unarchives chats; `remove` stops jobs, archives chats and deletes
  task workspaces. Grant names are unchanged. Refresh the connector after updating.
- Gateway `list_hosts` shows each host's optional `purpose` and only the operations it does not allow.
- Describe the gateway's `generation`, `mode`, `remote`, `confirm` and `allow_uninspectable` arguments.

### Fixed
- Gateway instructions again say to confirm high-risk destructive actions, and to call
  `list_instructions` before working on a host.

## [3.5.0] - 2026-12-23

### Added
- Optional [multi-host gateway](docs/gateway.md): one connector with eight tools, explicit `host` routing,
  per-client grants, private backends and approval on the target host.
- Opt-in compact responses for standalone connectors (`AI_BRIDGE_RESPONSE_PROFILE=compact`), and an
  optional `max_output_bytes` on `agent_send`.

### Fixed
- Keep the exact request and execution status in approval responses that exceed the output limit.

## [3.4.0] - 2026-12-06

### Added
- Support OpenCode 2.x headless turns, exact-ID continuation, local session history and model discovery.

## [3.3.2] - 2026-12-06

### Fixed
- Let short-lived legacy Cursor helpers exit after a successful turn before reporting incomplete cleanup.

## [3.3.1] - 2026-12-06

### Fixed
- Keep the native legacy Cursor worker alive without treating its presence as an interrupted turn.

## [3.3.0] - 2026-12-06

### Added
- Support Grok Build 2.x headless turns, exact-ID continuation, model discovery and local session history.
- Keep the Cursor tool parameter compatible with unified installations and retain legacy local history.

## [3.2.3] - 2026-10-26

### Fixed
- Install native-tool preferences in local Codex and Claude Code instruction files, preserving
  existing guidance with private backups and idempotent managed sections. Honor custom agent
  configuration directories and active global Codex overrides.
- Keep those preferences out of shared MCP instructions and tool descriptions so chatgpt.com
  and claude.ai continue using the bridge for host access. Clarify the execution target and
  distinguish cloud sandboxes from the host even when accounts are shared.

## [3.2.2] - 2026-10-19

### Fixed
- Present authenticator and host CLI approval together in the first approval prompt, with
  structured methods for the same pending request. Either method suffices; CLI approval does
  not also require a TOTP code. Locked/unavailable TOTP is not offered.
- Align mandatory client instructions, bundled host guidance, and privileged tool descriptions
  around authorized administration tasks, explicit root access, and server-verified approval.
  Client safety and approval controls continue to apply.

## [3.2.1] - 2026-10-19

### Fixed
- Installation and updates now show numbered phases, current test counts and pass/fail/error/skip
  totals, quiet-build heartbeats, restart state with elapsed time, and verified completion.
- `bash install.sh --update` runs the complete update in one command; `--setup-authenticator`
  and `--restart` handle setup/restart with progress. Existing enrollments are preserved.
- Authenticator code entry is visible, with explicit verification and save progress. Linux
  sudo password entry stays hidden.
- Limit graceful server request shutdown to 10 seconds so idle MCP connections do not hold
  restarts until systemd's 90-second kill timeout.

## [3.2.0] - 2026-10-19

### Added
- Optional phone authenticator approval for individual privileged calls through
  `approve_privileged_request`, with host-only enrollment, QR/manual setup, rotation and disable.
- Durable TOTP replay protection and host-wide failure limits; root-owned host decisions and
  the existing host approval CLI remain available, including during remote lockout.

### Changed
- The bridge exposes 18 tools. Authenticator codes and setup secrets are excluded from approval
  audit fields; the service-user trust boundary and code-redirection limits are documented.

## [3.1.0] - 2026-10-19

### Added
- Server info for clients: title `AI Bridge (<hostname>)`, description, author, website
  (https://zahid.dev) and icons (`ai_bridge/assets/`, sent as data URIs).

## [3.0.2] - 2026-10-19

### Fixed
- The approval command shown to users only worked from a source checkout. It is now
  `python3 -I ~/.local/share/ai-bridge/current/app/ai_bridge/approvals.py` (standard library only).

## [3.0.1] - 2026-10-19

### Fixed
- A new approval request crashed the tool call instead of returning `approval_required`
  (audit field name clash). Nothing ran; the request was still recorded.

## [3.0.0] - 2026-10-19

### Changed (breaking)
- Privileged calls need approval on the host: `sudo=true` (shell, jobs, files) and
  `ssh_run(remote_sudo=true)` return `status: approval_required` with a request ID until the user
  approves with the host approval command (sudo password every time). Approve once, or for a
  task (10 calls, 15 min). Repeating the exact call runs it. `AI_BRIDGE_SUDO_APPROVAL=0` turns it off.
  See [sudo approval](docs/sudo-approval.md).

## [2.0.0] - 2026-10-18

### Changed (breaking)
- Tools reduced from 23 to 17. System tools stay the core and also manage agent turns:

  | Removed | Use instead |
  |---|---|
  | `agent_wait`, `agent_runtime`, `job_log` | `job_status` (`log_offset` pages full output) |
  | `agent_stop` | `kill_job` |
  | `agent_models`, `tasks_list` | `agent_list(show=models/tasks)` |
  | `list_skills` | `list_instructions(kind=skills)` |

  Host `tool-descriptions/` overrides for removed tools are ignored with a warning.

### Added
- Interactive agent turns (default for Claude and Codex): normal chats the user can open in the
  terminal (`claude attach`/`--resume`, `codex resume`). `mode=exec` keeps the headless runs.
- `agent_send(remote=true)`: Remote Control for Claude (claude.ai/code link) and Codex (daemon-wide).
- `agent_send(name=...)` sets the chat's display name.
- `agent_manage`: session aliases, archive/unarchive, and task workspace cleanup (preview, then `confirm`).
- `agent_sessions(include_archived)` and `list_jobs(kind)` filters.
- `AI_BRIDGE_TRUST_TASKS=1` (opt-in): new task workspaces are trusted for Claude, Codex and Cursor,
  so agents run there without a terminal prompt. Cleanup removes the trust.
- Version reported by MCP and `system_info` (`bridge_version`, `bridge_release`).
- `release.py` to bump the version and date changelog notes; [releasing](docs/releasing.md) guide.
- Releases record `RELEASE.json` (version, commit, staging time) and include the version in their folder name.
- Activation refuses changed code without a version bump, and older versions (use `--rollback`).

### Changed
- Shorter docs and client guidance; tool reference lists each tool with an example.
- Tests consolidated; they no longer depend on umask.

## [1.0.0] - 2026-10-18

Baseline: commit `0b969e0`, release `20261017T200345Z-3d4f0e52`.
