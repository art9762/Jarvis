import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .codex import ChildProcess, TurnOutcome, TurnResult, start_process, stop_process

FILE_TOOLS = frozenset({"Read", "Write", "Edit", "Glob", "Grep"})
SAFE_TOOLS = FILE_TOOLS | {"EndConversation"}
MIN_CLI_VERSION = (2, 1, 314)
# User settings can supply a provider token that auth status reports as OAuth.
PROFILE_FLAGS = ("--safe-mode", "--setting-sources", "")
ASSISTANT_ERRORS = {
    "account_on_hold",
    "authentication_failed",
    "billing_error",
    "invalid_request",
    "max_output_tokens",
    "model_not_found",
    "oauth_org_not_allowed",
    "overloaded",
    "rate_limit",
    "server_error",
    "unknown",
}
RESULT_ERRORS = {
    "error_during_execution",
    "error_max_turns",
    "error_max_budget_usd",
    "error_max_structured_output_retries",
}
APPEND_INSTRUCTIONS = (
    "Work only in the supplied local Git worktree. Consult its AGENTS.md or README "
    "for relevant project conventions when present. Use only the supplied file tools. "
    "Leave changes uncommitted for the owner to review. Jarvis runs the configured checks. "
    "Do not publish code, send external messages, or collect or disclose credentials."
)


@dataclass
class ClaudeAttempt:
    child: ChildProcess | None = None
    session_id: str | None = None
    assistant_error: str | None = None

    def result(self, status: TurnOutcome, summary: str) -> TurnResult:
        return TurnResult(status, summary, thread_id=self.session_id)


def _settings(cwd: Path) -> str:
    worktree = re.sub(r"([\\*?\[\]])", r"\\\1", cwd.as_posix())
    settings = {
        "env": {
            "CLAUDE_CODE_USE_BEDROCK": "0",
            "CLAUDE_CODE_USE_VERTEX": "0",
            "CLAUDE_CODE_USE_FOUNDRY": "0",
        },
        "permissions": {
            "allow": [f"Edit(/{worktree}/**)"],
            "deny": [
                "Edit(.git)",
                "Edit(.git/**)",
                "Read(.env)",
                "Read(.env.*)",
                "Read(~/.ssh/**)",
                "Read(~/.claude/.credentials.json)",
                "Read(~/.claude.json)",
                "Read(~/.codex/auth.json)",
            ],
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
        },
    }
    return json.dumps(settings, separators=(",", ":"))


async def _read_cli_metadata(command: tuple[str, ...], cwd: Path) -> bytes | None:
    child = await start_process(command, cwd)
    try:
        async with asyncio.timeout(10):
            data = bytearray()
            while part := await child.stdout.read(4096):
                if len(data) + len(part) > 16_384:
                    return None
                data.extend(part)
            return bytes(data) if await child.process.wait() == 0 else None
    except TimeoutError:
        return None
    finally:
        await stop_process(child)


async def _native_login(command: tuple[str, ...], cwd: Path) -> bool:
    data = await _read_cli_metadata((*command, "auth", "status", "--json"), cwd)
    if data is None:
        return False
    try:
        account = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(account, dict)
        and account.get("loggedIn") is True
        and account.get("authMethod") == "oauth_token"
        and account.get("apiProvider") == "firstParty"
    )


async def _supported_cli(command: tuple[str, ...], cwd: Path) -> bool:
    version = await _read_cli_metadata((*command, "--version"), cwd)
    if version is None:
        return False
    match = re.match(rb"^(\d+)\.(\d+)\.(\d+)\s+\(Claude Code\)", version.strip())
    return match is not None and tuple(map(int, match.groups())) >= MIN_CLI_VERSION


def _session_id(event: dict) -> str | None:
    identifier = event.get("session_id")
    if isinstance(identifier, str):
        try:
            return str(UUID(identifier))
        except ValueError:
            pass
    return None


def _safe_session(event: dict, cwd: Path) -> bool:
    tools = event.get("tools")
    actual_cwd = event.get("cwd")
    return (
        isinstance(tools, list)
        and all(isinstance(tool, str) and tool in SAFE_TOOLS for tool in tools)
        and {"Read", "Write", "Edit"}.issubset(tools)
        and event.get("mcp_servers") == []
        and event.get("permissionMode") == "dontAsk"
        and isinstance(actual_cwd, str)
        and Path(actual_cwd) == cwd
    )


def _failure_summary(event: dict, state: ClaudeAttempt, code: int) -> str:
    details = []
    subtype = event.get("subtype")
    if isinstance(subtype, str) and subtype in RESULT_ERRORS:
        details.append(subtype)
    if state.assistant_error:
        details.append(state.assistant_error)
    if code:
        details.append(f"exit code {code}")
    suffix = f" ({', '.join(details)})" if details else ""
    return f"Claude Code reported a failed task{suffix}."


async def _read_result(child: ChildProcess, state: ClaudeAttempt, cwd: Path) -> TurnResult:
    while line := await child.stdout.readline():
        event = json.loads(line)
        if not isinstance(event, dict):
            return state.result("interrupted", "Claude Code sent an invalid event.")
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            state.session_id = _session_id(event)
            if state.session_id is None or not _safe_session(event, cwd):
                return state.result("failed", "Claude Code could not confirm the scoped session.")
        elif kind == "assistant":
            error = event.get("error")
            if isinstance(error, str) and error in ASSISTANT_ERRORS:
                state.assistant_error = error
        elif kind == "result":
            code = await child.process.wait()
            if state.session_id and state.session_id != _session_id(event):
                return state.result("interrupted", "Claude Code returned a different session ID.")
            if code or event.get("is_error") is not False or event.get("subtype") != "success":
                state.session_id = _session_id(event)
                return state.result("failed", _failure_summary(event, state, code))
            if state.session_id is None:
                return state.result(
                    "interrupted", "Claude Code did not confirm the scoped session."
                )
            if event.get("permission_denials"):
                return state.result("failed", "Claude Code reported a denied tool use.")
            summary = event.get("result")
            if not isinstance(summary, str):
                return state.result("interrupted", "Claude Code did not return a text result.")
            return state.result("completed", summary[:8000] or "Claude Code completed the task.")
    code = await child.process.wait()
    if code and state.session_id is None:
        return state.result("failed", "Claude Code could not start the task.")
    return state.result("interrupted", "Claude Code exited without a terminal result.")


async def _drive(
    command: tuple[str, ...], cwd: Path, prompt: str, state: ClaudeAttempt
) -> TurnResult:
    prefix = (*command, *PROFILE_FLAGS, "--settings", _settings(cwd))
    try:
        if not await _supported_cli(command, cwd):
            return state.result("failed", "Claude Code 2.1.314 or later is required.")
        if not await _native_login(prefix, cwd):
            return state.result("failed", "Claude Code requires the owner's native OAuth login.")
        child = await start_process(
            (
                *prefix,
                "--print",
                "--verbose",
                "--input-format",
                "text",
                "--output-format",
                "stream-json",
                "--permission-mode",
                "dontAsk",
                "--permission-prompts",
                "none",
                "--tools",
                ",".join(sorted(FILE_TOOLS)),
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--disallowed-tools",
                "mcp__*",
                "--disable-slash-commands",
                "--no-chrome",
                "--append-system-prompt",
                APPEND_INSTRUCTIONS,
            ),
            cwd,
            interactive=True,
        )
    except (OSError, ValueError):
        return state.result("failed", "Could not start the configured Claude Code CLI.")
    state.child = child
    try:
        stdin = child.process.stdin
        assert stdin is not None
        try:
            stdin.write(prompt.encode())
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stdin.close()
        return await _read_result(child, state, cwd)
    except (ValueError, RecursionError):
        return state.result("interrupted", "Claude Code sent malformed output.")
    finally:
        await stop_process(child)


async def run_claude(
    command: tuple[str, ...], cwd: Path, prompt: str, cancel: asyncio.Event, timeout: float
) -> TurnResult:
    if cancel.is_set():
        return TurnResult("cancelled", "Cancelled before starting Claude Code.")
    if not command:
        return TurnResult("failed", "Claude Code command is empty.")
    state = ClaudeAttempt()
    execution = asyncio.create_task(_drive(command, cwd.resolve(), prompt, state))
    cancellation = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait(
            (execution, cancellation), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if execution.done():
            return execution.result()
        owner_cancelled = cancellation.done()
    finally:
        for task in (execution, cancellation):
            if not task.done():
                task.cancel()
        await asyncio.gather(execution, cancellation, return_exceptions=True)
    stopped = state.child is None or state.child.process.returncode is not None
    if owner_cancelled and stopped:
        return state.result("cancelled", "Claude Code process stopped after cancellation.")
    if owner_cancelled:
        return state.result("interrupted", "Could not confirm Claude Code stopped.")
    return state.result("interrupted", "Claude Code exceeded the execution deadline.")
