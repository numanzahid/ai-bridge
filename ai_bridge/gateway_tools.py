"""Host-aware tool catalog and dispatch for the AI Bridge gateway.

The gateway runtime provides synchronous ``gateway.hosts()`` and
``await gateway.call(host, operation, backend_tool, args)``. Each call routes to
exactly one host and one backend tool; no operation is retried or re-routed on
an upstream error.

Approval contract: the runtime binds pending request IDs to the exact host and
original privileged operation/arguments before forwarding an approval code.
``approve_privileged_request`` only routes the user-supplied code to the named
host; it never executes the original operation. All approval responses keep the
gateway host alias and control IDs intact.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Optional

from mcp.types import ToolAnnotations
from pydantic import Field, WithJsonSchema

from .responses import clip_ends

__all__ = ["OPERATIONS", "TOOL_NAMES", "GATEWAY_TOOL_NAMES", "register_tools"]

TOOL_NAMES = (
    "list_hosts",
    "run_command",
    "manage",
    "remove",
    "agent_read",
    "agent_send",
    "list_instructions",
    "approve_privileged_request",
)
GATEWAY_TOOL_NAMES = TOOL_NAMES

OPERATIONS = frozenset({
    "list_hosts.inspect",
    "run_command",
    "run_command.sudo",
    "job.list",
    "job.status",
    "job.logs",
    "job.stop",
    "agent_read.agents",
    "agent_read.models",
    "agent_read.tasks",
    "agent_read.sessions",
    "agent_read.history",
    "agent_send",
    "agent_manage.alias",
    "agent_manage.archive",
    "agent_manage.unarchive",
    "agent_manage.cleanup_task",
    "list_instructions",
    "approve_privileged_request",
})

AgentName = Literal["claude", "codex", "cursor", "grok", "opencode"]
Permission = Literal["full", "edit", "readonly"]
AgentMode = Literal["interactive", "exec"]

Host = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]
NonEmpty = Annotated[str, Field(min_length=1)]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]
WaitSeconds = Annotated[int, Field(ge=0, le=110)]
TailLines = Annotated[int, Field(ge=0, le=400)]
LogBytes = Annotated[int, Field(ge=1, le=65536)]
LastN = Annotated[int, Field(ge=1, le=300)]
MaxChars = Annotated[int, Field(ge=100, le=10000)]
OutputBytes = Annotated[int, Field(ge=512, le=65536)]
ForegroundTimeout = Annotated[int, Field(ge=1, le=120)]
AgentTimeout = Annotated[int, Field(ge=1, le=604800)]
TotpCode = Annotated[Any, WithJsonSchema({"type": "string", "description": "Six ASCII digits as a string; never echoed."})]
Generation = Annotated[Optional[NonEmpty], Field(description=(
    "Log snapshot ID returned by action=logs. Pass it back for the next page; "
    "if the log changed, restart at log_offset=0."))]
Mode = Annotated[Optional[AgentMode], Field(description=(
    "interactive is a normal native chat and the default where the agent supports it; "
    "exec is a one-shot headless run."))]
Remote = Annotated[bool, Field(description=(
    "Turn on remote control so the user can take over the run from the agent's own app. "
    "Needs mode=interactive."))]
Confirm = Annotated[bool, Field(description="cleanup_task only: false previews, true deletes.")]
AllowUninspectable = Annotated[bool, Field(description=(
    "cleanup_task only, high risk: delete even when some processes cannot be inspected and may "
    "still use the workspace. Deleting then also needs confirm=true."))]

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
RW = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
SAFE_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)

TOOL_OPTIONS = {"structured_output": False}
MAX_FOREGROUND_TIMEOUT = 120
DEFAULT_OUTPUT_BYTES = 4096


def _error(message: str, host: str | None = None, **ids) -> dict:
    payload = {"error": message, "outcome": "unavailable", "automatic_retry": False}
    if host is not None:
        payload["host"] = host
    payload.update({key: value for key, value in ids.items() if value is not None})
    return payload


def _merge(result, host: str, **ids) -> dict:
    if not isinstance(result, dict):
        return _error("The host returned an unexpected response.", host, **ids)
    output = dict(result)
    output.setdefault("host", host)
    for key, value in ids.items():
        if value is not None and key not in output:
            output[key] = value
    return output


def _cap_command_output(result: dict, limit: int) -> dict:
    """Cap combined stdout/stderr bytes in a foreground command result."""
    if not isinstance(result, dict):
        return result
    if "stdout" not in result and "stderr" not in result:
        return result
    output = dict(result)
    stdout = output.get("stdout") if isinstance(output.get("stdout"), str) else ""
    stderr = output.get("stderr") if isinstance(output.get("stderr"), str) else ""
    stdout_size = len(stdout.encode("utf-8", "replace"))
    stderr_size = len(stderr.encode("utf-8", "replace"))
    if stdout_size + stderr_size <= limit:
        output["output_truncated"] = any(output.get(key) for key in (
            "output_truncated", "stdout_truncated", "stderr_truncated"))
        return output
    if stdout_size and stderr_size:
        stderr_budget = min(stderr_size, max(1, limit // 2))
        stdout_budget = limit - stderr_budget
        if stdout_size < stdout_budget:
            stdout_budget = stdout_size
            stderr_budget = limit - stdout_budget
    elif stdout_size:
        stdout_budget, stderr_budget = limit, 0
    else:
        stdout_budget, stderr_budget = 0, limit
    clipped_stdout, _ = clip_ends(stdout, stdout_budget) if stdout else ("", False)
    clipped_stderr, _ = clip_ends(stderr, stderr_budget) if stderr else ("", False)
    if "stdout" in output:
        output["stdout"] = clipped_stdout
    if "stderr" in output:
        output["stderr"] = clipped_stderr
    if "stdout_truncated" in output and clipped_stdout != stdout:
        output["stdout_truncated"] = True
    if "stderr_truncated" in output and clipped_stderr != stderr:
        output["stderr_truncated"] = True
    output["output_truncated"] = True
    output["output_truncation"] = {
        "limit_bytes": limit,
        "stdout_bytes": result.get("stdout_bytes", stdout_size),
        "stderr_bytes": result.get("stderr_bytes", stderr_size),
        "next": "Use background=true and manage action=logs for saved output.",
    }
    return output


def _trim_bulky(result: dict, job_id: str | None = None) -> dict:
    """Trim bulky leaf text only; keep host, IDs, status and session continuity intact."""
    if not isinstance(result, dict):
        return result
    output = dict(result)
    changed = []

    def clip(field: str, limit: int, *, keep_tail: bool = False) -> None:
        value = output.get(field)
        if not isinstance(value, str) or len(value) <= limit:
            return
        marker = " ... [truncated]" if not keep_tail else "[truncated] ... "
        room = max(0, limit - len(marker))
        text = value[-room:] if keep_tail else value[:room]
        output[field] = (marker + text) if keep_tail else (text + marker)
        changed.append(field)

    clip("result", 2000)
    clip("errors_or_raw_output", 800, keep_tail=True)
    tail = output.get("output_tail")
    if isinstance(tail, str) and len(tail.encode("utf-8", "replace")) > DEFAULT_OUTPUT_BYTES:
        output["output_tail"], _ = clip_ends(tail, DEFAULT_OUTPUT_BYTES)
        changed.append("output_tail")
    activity = output.get("recent_activity")
    if isinstance(activity, list):
        trimmed = [str(item)[:200] for item in activity[:5]]
        if trimmed != activity:
            output["recent_activity"] = trimmed
            changed.append("recent_activity")
    if changed:
        info = output.get("truncation")
        info = dict(info) if isinstance(info, dict) else {}
        fields = set(info.get("fields") or [])
        fields.update(changed)
        info.update({"truncated": True, "fields": sorted(fields)})
        if job_id:
            info["next"] = f'Use manage action=logs with job_id="{job_id}" for saved output.'
        output["truncation"] = info
    return output


def register_tools(mcp, gateway):
    """Register the eight gateway MCP tools."""

    @mcp.tool(annotations=RO, **TOOL_OPTIONS)
    async def list_hosts(host: Optional[Host] = None) -> dict:
        """List available hosts, or inspect one host's system facts when host is given."""
        if host is None:
            hosts = gateway.hosts()
            if isinstance(hosts, dict):
                return dict(hosts)
            return {"hosts": list(hosts)}
        result = await gateway.call(host, "list_hosts.inspect", "system_info", {})
        return _merge(result, host)

    @mcp.tool(annotations=RW, **TOOL_OPTIONS)
    async def run_command(host: Host, command: NonEmpty, cwd: Optional[NonEmpty] = None,
                          timeout: ForegroundTimeout = 120, sudo: bool = False,
                          background: bool = False, max_output_bytes: OutputBytes = DEFAULT_OUTPUT_BYTES) -> dict:
        """Run a command on one host, or start a background job with background=true.

        Foreground output is capped at max_output_bytes. Foreground timeout is capped at 120 seconds;
        use background=true and poll with manage for longer work. After sudo approval, repeat the exact call.
        """
        operation = "run_command.sudo" if sudo else "run_command"
        if background:
            result = await gateway.call(host, operation, "start_job",
                                        {"command": command, "cwd": cwd, "sudo": sudo})
            return _merge(result, host)
        timeout = max(1, min(timeout, MAX_FOREGROUND_TIMEOUT))
        result = await gateway.call(host, operation, "run_command", {
            "command": command, "cwd": cwd, "timeout": timeout, "sudo": sudo,
        })
        limit = max(512, min(max_output_bytes, 65536))
        return _cap_command_output(_merge(result, host), limit)

    @mcp.tool(annotations=SAFE_WRITE, **TOOL_OPTIONS)
    async def manage(host: Host, action: Literal["list", "status", "logs", "alias", "unarchive"],
                     job_id: Optional[NonEmpty] = None, limit: Limit = 20,
                     kind: Optional[Literal["command", "agent"]] = None,
                     wait_seconds: WaitSeconds = 0, tail_lines: TailLines = 0,
                     log_offset: Optional[Offset] = None, log_bytes: LogBytes = DEFAULT_OUTPUT_BYTES,
                     generation: Generation = None,
                     agent: Optional[AgentName] = None, session_id: Optional[NonEmpty] = None,
                     alias: Optional[NonEmpty] = None) -> dict:
        """Check jobs and tidy chats on one host. Never stops or deletes anything.

        list, status and logs are for background jobs; alias renames a chat; unarchive restores one.
        status and logs need job_id; alias and unarchive need agent and session_id.
        status defaults to tail_lines=0; logs page from log_offset=0 with default 4096 bytes.
        """
        if action not in ("list", "status", "logs", "alias", "unarchive"):
            return _error("action must be list, status, logs, alias, or unarchive.", host)
        if action in ("status", "logs") and not job_id:
            return _error(f"job_id is required for action={action}.", host)
        if action in ("alias", "unarchive"):
            if not agent or not session_id:
                return _error(f"agent and session_id are required for action={action}.", host)
            result = await gateway.call(host, f"agent_manage.{action}", "agent_manage", {
                "action": action, "agent": agent, "session_id": session_id, "alias": alias,
            })
            return _merge(result, host, session_id=session_id)
        if action == "list":
            result = await gateway.call(host, "job.list", "list_jobs", {"limit": limit, "kind": kind})
            return _merge(result, host)
        if action == "logs":
            offset = 0 if log_offset is None else log_offset
            result = await gateway.call(host, "job.logs", "job_status", {
                "job_id": job_id, "log_offset": offset, "log_bytes": log_bytes, "generation": generation,
            })
            return _merge(result, host, job_id=job_id)
        result = await gateway.call(host, "job.status", "job_status", {
            "job_id": job_id, "wait_seconds": wait_seconds, "tail_lines": tail_lines,
        })
        return _trim_bulky(_merge(result, host, job_id=job_id), job_id)

    @mcp.tool(annotations=RW, **TOOL_OPTIONS)
    async def remove(host: Host, action: Literal["stop", "archive", "cleanup_task"],
                     job_id: Optional[NonEmpty] = None, agent: Optional[AgentName] = None,
                     session_id: Optional[NonEmpty] = None, task_id: Optional[NonEmpty] = None,
                     confirm: Confirm = False, allow_uninspectable: AllowUninspectable = False) -> dict:
        """Stop a job, archive a chat, or delete a task workspace on one host. Confirm with the user first.

        stop needs job_id; archive needs agent and session_id; cleanup_task needs task_id and
        previews unless confirm=true.
        """
        if action not in ("stop", "archive", "cleanup_task"):
            return _error("action must be stop, archive, or cleanup_task.", host)
        if action == "stop":
            if not job_id:
                return _error("job_id is required for action=stop.", host)
            result = await gateway.call(host, "job.stop", "kill_job", {"job_id": job_id})
            return _merge(result, host, job_id=job_id)
        if action == "cleanup_task":
            if not task_id:
                return _error("task_id is required for action=cleanup_task.", host)
        elif not agent or not session_id:
            return _error("agent and session_id are required for action=archive.", host)
        result = await gateway.call(host, f"agent_manage.{action}", "agent_manage", {
            "action": action, "agent": agent, "session_id": session_id,
            "task_id": task_id, "confirm": confirm, "allow_uninspectable": allow_uninspectable,
        })
        return _merge(result, host, session_id=session_id, task_id=task_id)

    @mcp.tool(annotations=RO, **TOOL_OPTIONS)
    async def agent_read(host: Host,
                         view: Literal["agents", "models", "tasks", "sessions", "history"],
                         agent: Optional[AgentName] = None,
                         limit: Optional[Limit] = None, offset: Offset = 0,
                         cwd: Optional[NonEmpty] = None, include_archived: bool = False,
                         session_id: Optional[NonEmpty] = None, last_n: LastN = 10,
                         include_tools: bool = False,
                         max_chars_per_message: MaxChars = 400) -> dict:
        """Read coding-agent information on one host.

        view=agents|models|tasks|sessions|history. History defaults to 10 messages, no tool events,
        and 400 characters per message. models/sessions/history need agent; history needs session_id.
        """
        if view not in ("agents", "models", "tasks", "sessions", "history"):
            return _error("view must be agents, models, tasks, sessions, or history.", host)
        if view in ("models", "sessions", "history") and not agent:
            return _error(f"agent is required for view={view}.", host)
        if view == "history" and not session_id:
            return _error("session_id is required for view=history.", host)
        if view == "agents":
            result = await gateway.call(host, "agent_read.agents", "agent_list", {"show": "agents"})
            return _merge(result, host)
        if view in ("models", "tasks"):
            page_limit = 20 if limit is None else limit
            result = await gateway.call(host, f"agent_read.{view}", "agent_list", {
                "show": view, "agent": agent if view == "models" else None,
                "limit": page_limit, "offset": offset,
            })
            return _merge(result, host)
        if view == "sessions":
            page_limit = 15 if limit is None else limit
            result = await gateway.call(host, "agent_read.sessions", "agent_sessions", {
                "agent": agent, "cwd": cwd, "limit": page_limit, "offset": offset,
                "include_archived": include_archived,
            })
            return _merge(result, host)
        result = await gateway.call(host, "agent_read.history", "agent_history", {
            "agent": agent, "session_id": session_id, "last_n": last_n,
            "include_tools": include_tools, "max_chars_per_message": max_chars_per_message,
            "offset": offset,
        })
        return _merge(result, host, session_id=session_id)

    @mcp.tool(annotations=RW, **TOOL_OPTIONS)
    async def agent_send(host: Host, agent: AgentName, prompt: NonEmpty,
                         cwd: Optional[NonEmpty] = None, session_id: Optional[NonEmpty] = None,
                         permission: Optional[Permission] = None, model: Optional[NonEmpty] = None,
                         wait_seconds: WaitSeconds = 30, task_id: Optional[NonEmpty] = None,
                         timeout: Optional[AgentTimeout] = None, mode: Mode = None,
                         remote: Remote = False, name: Optional[NonEmpty] = None) -> dict:
        """Send a prompt to a coding agent on one host and start a turn.

        Returns job_id and session_id when available. Poll with manage(action=status); stop with remove(action=stop).
        """
        result = await gateway.call(host, "agent_send", "agent_send", {
            "agent": agent, "prompt": prompt, "cwd": cwd, "session_id": session_id,
            "permission": permission, "model": model, "wait_seconds": wait_seconds,
            "task_id": task_id, "timeout": timeout, "mode": mode, "remote": remote, "name": name,
        })
        merged = _merge(result, host, session_id=session_id, task_id=task_id)
        return _trim_bulky(merged, merged.get("job_id"))

    @mcp.tool(annotations=RO, **TOOL_OPTIONS)
    async def list_instructions(host: Host, kind: Literal["instructions", "skills"] = "instructions",
                                limit: Limit = 20, offset: Offset = 0) -> dict:
        """List one bounded page of host instruction docs or local skills on one host."""
        result = await gateway.call(host, "list_instructions", "list_instructions", {
            "kind": kind, "limit": limit, "offset": offset,
        })
        return _merge(result, host)

    @mcp.tool(annotations=RW, **TOOL_OPTIONS)
    async def approve_privileged_request(host: Host, request_id: NonEmpty, code: TotpCode) -> dict:
        """Verify a user-supplied authenticator code for one pending request on this host.

        Executes nothing; the runtime binds the request to the original host and call. Never echo codes.
        """
        if (not isinstance(code, str) or len(code) != 6
                or any(character not in "0123456789" for character in code)):
            return _error("code must be exactly 6 ASCII digits.", host, request_id=request_id)
        result = await gateway.call(host, "approve_privileged_request", "approve_privileged_request", {
            "request_id": request_id, "code": code,
        })
        return _merge(result, host, request_id=request_id)
