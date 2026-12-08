from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from .claude import run_claude
from .codex import ChildProcess, TurnResult, run_codex, start_process, stop_process
from .config import ProjectConfig, WorkerConfig, read_token
from .core import Assignment, CheckResult, Report, TaskStatus
from .provider_runner import run_provider
from .providers import ProviderClient, ProviderError


@dataclass
class CommandResult:
    exit_code: int | None
    output: str
    cancelled: bool = False


async def collect_output(child: ChildProcess, output: bytearray) -> int:
    while chunk := await child.stdout.read(8192):
        output.extend(chunk[: max(0, 8193 - len(output))])
    return await child.process.wait()


def report_output(output: bytearray) -> str:
    text = output[:8192].decode(errors="replace")
    return text + "\n[output truncated]" if len(output) > 8192 else text


async def execute(
    command: tuple[str, ...],
    cwd: Path,
    cancel: asyncio.Event,
    timeout: float,
    *,
    include_stderr: bool = False,
) -> CommandResult:
    if cancel.is_set():
        return CommandResult(None, "Cancelled before starting the command.", cancelled=True)
    try:
        child = await start_process(command, cwd, include_stderr=include_stderr)
    except (OSError, ValueError):
        return CommandResult(None, "Could not start the configured command.")
    output = bytearray()
    completion = asyncio.create_task(collect_output(child, output))
    cancellation = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait(
            (completion, cancellation),
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if completion.done():
            return CommandResult(completion.result(), report_output(output))
        if cancellation.done():
            return CommandResult(
                None, report_output(output) + "\n[command cancelled]", cancelled=True
            )
        return CommandResult(None, report_output(output) + "\n[command timed out]")
    finally:
        for task in (completion, cancellation):
            if not task.done():
                task.cancel()
        await asyncio.gather(completion, cancellation, return_exceptions=True)
        await stop_process(child)


async def git(
    cwd: Path,
    cancel: asyncio.Event,
    timeout: float,
    *args: str,
) -> CommandResult:
    return await execute(("git", "-c", "core.hooksPath=/dev/null", *args), cwd, cancel, timeout)


async def run_engine(
    worker: WorkerConfig, cwd: Path, prompt: str, cancel: asyncio.Event
) -> TurnResult:
    if worker.engine == "claude":
        return await run_claude(worker.claude_command, cwd, prompt, cancel, worker.timeout_seconds)
    if worker.engine == "provider":
        settings = worker.provider
        assert settings is not None
        try:
            client = ProviderClient(
                dialect=settings.dialect,
                base_url=settings.base_url,
                model=settings.model,
                api_key=read_token(settings.token_env),
                timeout=settings.timeout,
            )
        except (ValueError, ProviderError):
            return TurnResult("failed", "Provider settings or API credential are unavailable.")
        return await run_provider(client, cwd, prompt, cancel, worker.timeout_seconds)
    return await run_codex(worker.codex_command, cwd, prompt, cancel, worker.timeout_seconds)


async def run_assignment(
    assignment: Assignment,
    project: ProjectConfig,
    worker: WorkerConfig,
    cancel: asyncio.Event,
) -> tuple[TaskStatus, Report]:
    if cancel.is_set():
        return TaskStatus.CANCELLED, Report(summary="Cancelled before preparing the worktree.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", assignment.attempt_id):
        return TaskStatus.FAILED, Report(summary="The assignment has an invalid attempt ID.")

    timeout = worker.timeout_seconds
    branch = f"codex/jarvis-{assignment.attempt_id}"
    worktree = worker.worktrees / assignment.attempt_id
    base = await git(
        project.path,
        cancel,
        timeout,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{project.base_ref}^{{commit}}",
    )
    if base.cancelled:
        return TaskStatus.CANCELLED, Report(summary="Cancelled before preparing the worktree.")
    if base.exit_code != 0:
        return TaskStatus.FAILED, Report(summary="Could not resolve the configured Git base ref.")
    try:
        worker.worktrees.mkdir(parents=True, exist_ok=True)
    except OSError:
        return TaskStatus.FAILED, Report(
            summary="Could not create the configured worktrees directory."
        )
    prepared = await git(
        project.path,
        cancel,
        timeout,
        "worktree",
        "add",
        "-b",
        branch,
        "--",
        str(worktree),
        base.output.strip(),
    )
    if prepared.exit_code != 0:
        existing_branch = await git(
            project.path,
            asyncio.Event(),
            timeout,
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/heads/{branch}",
        )
        report = Report(
            summary="Cancelled while preparing the worktree."
            if prepared.cancelled
            else "Could not create the local Git worktree.",
            worktree=str(worktree) if (worktree / ".git").exists() else None,
            branch=branch if existing_branch.exit_code == 0 else None,
        )
        return (TaskStatus.CANCELLED if prepared.cancelled else TaskStatus.FAILED), report

    report = Report(summary="", branch=branch, worktree=str(worktree), engine=worker.engine)
    if cancel.is_set():
        status = TaskStatus.CANCELLED
        report.summary = "Cancelled before starting Codex."
    else:
        result = await run_engine(worker, worktree, assignment.prompt, cancel)
        report.summary = result.summary
        report.agent_session_id = result.thread_id
        if worker.engine == "codex":
            report.codex_thread_id = result.thread_id
            report.codex_turn_id = result.turn_id
        status = {
            "completed": TaskStatus.SUCCEEDED,
            "failed": TaskStatus.FAILED,
            "cancelled": TaskStatus.CANCELLED,
            "interrupted": TaskStatus.INTERRUPTED,
        }[result.status]
        if status == TaskStatus.SUCCEEDED and project.checks:
            status = await run_checks(project.checks, worktree, cancel, timeout, report)
    working_tree = await git(
        worktree, asyncio.Event(), timeout, "status", "--short", "--untracked-files=normal"
    )
    if working_tree.exit_code == 0:
        report.git_status = working_tree.output
    elif status == TaskStatus.SUCCEEDED:
        status = TaskStatus.FAILED
        report.summary = (
            "Codex completed, but Git could not confirm the final worktree status. "
            + report.summary
        )
    return status, report


async def run_checks(
    commands: tuple[tuple[str, ...], ...],
    cwd: Path,
    cancel: asyncio.Event,
    timeout: float,
    report: Report,
) -> TaskStatus:
    status = TaskStatus.SUCCEEDED
    for command in commands:
        result = await execute(command, cwd, cancel, timeout, include_stderr=True)
        report.checks.append(
            CheckResult(command=list(command), exit_code=result.exit_code, output=result.output)
        )
        if result.cancelled:
            report.summary = "Cancelled during project checks. " + report.summary
            return TaskStatus.CANCELLED
        if result.exit_code != 0:
            status = TaskStatus.FAILED
    if status == TaskStatus.FAILED:
        report.summary = "One or more project checks failed. " + report.summary
    return status
