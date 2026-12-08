from __future__ import annotations

import asyncio
import json
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

TurnOutcome = Literal["completed", "failed", "cancelled", "interrupted"]
TURN_ERROR_KINDS = {
    "badRequest",
    "contextWindowExceeded",
    "cyberPolicy",
    "internalServerError",
    "other",
    "sandboxError",
    "serverOverloaded",
    "threadRollbackFailed",
    "unauthorized",
    "usageLimitExceeded",
}
TURN_CONNECTION_ERRORS = (
    "httpConnectionFailed",
    "responseStreamConnectionFailed",
    "responseStreamDisconnected",
    "responseTooManyFailedAttempts",
)


@dataclass
class TurnResult:
    status: TurnOutcome
    summary: str
    thread_id: str | None = None
    turn_id: str | None = None


class AppServerError(RuntimeError):
    pass


class RequestRejected(AppServerError):
    pass


def execution_environment() -> dict[str, str]:
    names = {
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "SHELL",
        "LANG",
        "TMPDIR",
        "TMP",
        "TEMP",
        "CODEX_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SYSTEMROOT",
    }
    return {
        key: value for key, value in os.environ.items() if key in names or key.startswith("LC_")
    } | {"GIT_TERMINAL_PROMPT": "0"}


@dataclass
class ChildProcess:
    process: asyncio.subprocess.Process
    stdout: asyncio.StreamReader
    stdout_transport: asyncio.ReadTransport


async def start_process(
    command: tuple[str, ...],
    cwd: Path,
    *,
    interactive: bool = False,
    include_stderr: bool = False,
) -> ChildProcess:
    # Keep the output pipe separate from Process.wait(): a detached child can retain stdout.
    stdout = asyncio.StreamReader(limit=4 * 1024 * 1024)
    read_fd, write_fd = os.pipe()
    read_pipe = os.fdopen(read_fd, "rb", buffering=0)
    transport = None
    try:
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stdout),
            read_pipe,
        )
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=execution_environment(),
            stdin=asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL,
            stdout=write_fd,
            stderr=asyncio.subprocess.STDOUT if include_stderr else asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except BaseException:
        if transport is None:
            read_pipe.close()
        else:
            transport.close()
        raise
    finally:
        os.close(write_fd)
    return ChildProcess(process, stdout, transport)


def signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process.returncode is None:
            raise


async def drain_output(stream: asyncio.StreamReader) -> None:
    while await stream.read(8192):
        pass


async def stop_process(child: ChildProcess) -> None:
    process = child.process
    drain = asyncio.create_task(drain_output(child.stdout))
    try:
        if process.stdin is not None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except TimeoutError:
                pass
            else:
                return
        signal_group(process, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            signal_group(process, signal.SIGKILL)
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except TimeoutError:
                pass
    finally:
        signal_group(process, signal.SIGKILL)
        child.stdout_transport.close()
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


def turn_failure_reason(turn: dict[str, Any]) -> str:
    error = turn.get("error") or {}
    info = error.get("codexErrorInfo")
    if isinstance(info, str) and info in TURN_ERROR_KINDS:
        return info
    if isinstance(info, dict):
        for kind in TURN_CONNECTION_ERRORS:
            if isinstance(details := info.get(kind), dict):
                code = details.get("httpStatusCode")
                return (
                    f"{kind}, HTTP {code}" if isinstance(code, int) and 100 <= code <= 599 else kind
                )
    return ""


class AppServer:
    def __init__(self, child: ChildProcess, *, read_only: bool = False) -> None:
        self.child = child
        self.read_only = read_only
        self.next_request_id = 0
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.turn_started = False
        self.messages: dict[str, str] = {}
        self.completed_turns: dict[str, tuple[str, str]] = {}

    async def send(self, message: dict[str, Any]) -> None:
        stdin = self.child.process.stdin
        assert stdin is not None
        try:
            stdin.write(json.dumps(message).encode() + b"\n")
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            raise AppServerError("The Codex App Server stopped accepting requests.") from error

    async def read(self) -> dict[str, Any]:
        line = await self.child.stdout.readline()
        if not line:
            raise AppServerError("The Codex App Server closed before reporting the turn result.")
        try:
            message = json.loads(line)
        except (UnicodeError, ValueError) as error:
            raise AppServerError("The Codex App Server sent malformed JSON.") from error
        if not isinstance(message, dict):
            raise AppServerError("The Codex App Server sent an invalid message.")
        return message

    async def handle_event(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method and "id" in message:
            await self.send(
                {
                    "id": message["id"],
                    "error": {"code": -32601, "message": "Interactive requests are unavailable."},
                }
            )
            return
        params = message.get("params", {})
        if not isinstance(params, dict) or self.thread_id is None:
            return
        if params.get("threadId") != self.thread_id:
            return
        if method == "item/completed":
            item = params["item"]
            if item.get("type") == "agentMessage" and item.get("phase") != "commentary":
                self.messages[params["turnId"]] = item["text"][:8000]
        elif method == "turn/completed":
            turn = params["turn"]
            self.completed_turns[turn["id"]] = turn["status"], turn_failure_reason(turn)
            if turn["id"] not in self.messages:
                for item in reversed(turn.get("items", [])):
                    if item.get("type") == "agentMessage" and item.get("phase") != "commentary":
                        self.messages[turn["id"]] = item["text"][:8000]
                        break

    async def start_request(self, method: str, params: dict[str, Any]) -> int:
        self.next_request_id += 1
        await self.send({"id": self.next_request_id, "method": method, "params": params})
        return self.next_request_id

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = await self.start_request(method, params)
        while True:
            message = await self.read()
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    code = message["error"].get("code")
                    detail = f" (code {code})" if isinstance(code, int) else ""
                    raise RequestRejected(f"Codex rejected {method}{detail}.")
                return message["result"]
            await self.handle_event(message)

    async def wait_for_turn(self) -> tuple[str, str]:
        while self.turn_id not in self.completed_turns:
            await self.handle_event(await self.read())
        return self.completed_turns[self.turn_id]

    def result(self, status: TurnOutcome, summary: str) -> TurnResult:
        return TurnResult(status, summary, self.thread_id, self.turn_id)

    async def run(
        self,
        cwd: Path,
        prompt: str,
        cancel: asyncio.Event,
        timeout: float,
        *,
        thread_id: str | None = None,
    ) -> TurnResult:
        try:
            async with asyncio.timeout(min(timeout, 30)):
                await self.request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "jarvis",
                            "title": "Jarvis",
                            "version": "0.1.0-alpha.1",
                        },
                    },
                )
                await self.send({"method": "initialized", "params": {}})
                if cancel.is_set():
                    return self.result("cancelled", "Cancelled before starting the Codex turn.")
                method = "thread/resume" if thread_id else "thread/start"
                options: dict[str, Any] = {
                    "cwd": str(cwd),
                    "approvalPolicy": "never",
                    "sandbox": "read-only" if self.read_only else "workspace-write",
                    "developerInstructions": (
                        "Reply conversationally in the owner's language without running commands. "
                        "Jarvis handles task scheduling and cancellation. Do not send external "
                        "messages or collect or disclose credentials."
                        if self.read_only
                        else "Work in the supplied local Git worktree. Leave changes local for the "
                        "owner to review. Do not publish code or send external messages. "
                        "Do not collect or disclose credentials."
                    ),
                }
                if thread_id:
                    options.update(threadId=thread_id, excludeTurns=True)
                thread = await self.request(method, options)
                self.thread_id = thread["thread"]["id"]
                if cancel.is_set():
                    return self.result("cancelled", "Cancelled before starting the Codex turn.")
                self.turn_started = True
                turn = await self.request(
                    "turn/start",
                    {
                        "threadId": self.thread_id,
                        "input": [{"type": "text", "text": prompt}],
                        "approvalPolicy": "never",
                        "sandboxPolicy": {
                            "type": "readOnly" if self.read_only else "workspaceWrite",
                            "networkAccess": False,
                        },
                    },
                )
                self.turn_id = turn["turn"]["id"]
            return await self.finish_turn(cancel, timeout)
        except TimeoutError:
            status = "interrupted" if self.turn_started else "failed"
            return self.result(status, "Timed out waiting for the Codex App Server.")
        except RequestRejected as error:
            return self.result("failed", str(error))
        except AppServerError as error:
            status = "interrupted" if self.turn_started else "failed"
            return self.result(status, str(error))
        except (KeyError, TypeError, ValueError, AttributeError):
            status = "interrupted" if self.turn_started else "failed"
            return self.result(status, "The Codex App Server sent an unexpected response.")

    async def finish_turn(self, cancel: asyncio.Event, timeout: float) -> TurnResult:
        completion = asyncio.create_task(self.wait_for_turn())
        cancellation = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait(
                (completion, cancellation),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            stopping = not completion.done()
            cancelled_by_owner = stopping and cancellation.done()
            if stopping:
                try:
                    async with asyncio.timeout(min(timeout, 30)):
                        await self.start_request(
                            "turn/interrupt",
                            {
                                "threadId": self.thread_id,
                                "turnId": self.turn_id,
                            },
                        )
                        await completion
                except (AppServerError, TimeoutError):
                    return self.result(
                        "interrupted", "Codex did not confirm the result after interruption."
                    )
            status, failure = completion.result()
        finally:
            for task in (completion, cancellation):
                if not task.done():
                    task.cancel()
            await asyncio.gather(completion, cancellation, return_exceptions=True)
        if status == "completed":
            return self.result(
                "completed", self.messages.get(self.turn_id, "Codex completed the turn.")
            )
        if status == "interrupted" and cancelled_by_owner:
            return self.result("cancelled", "Codex confirmed cancellation of the turn.")
        if status == "interrupted":
            return self.result("interrupted", "Codex reported an interrupted turn.")
        if status == "failed":
            detail = f" ({failure})" if failure else ""
            return self.result(
                "failed",
                f"Codex reported a failed turn{detail}. See the local session for details.",
            )
        return self.result("interrupted", "Codex reported an unexpected final turn status.")


async def run_codex(
    command: tuple[str, ...],
    cwd: Path,
    prompt: str,
    cancel: asyncio.Event,
    timeout: float,
    *,
    read_only: bool = False,
    thread_id: str | None = None,
) -> TurnResult:
    try:
        child = await start_process(
            (*command, "app-server", "--listen", "stdio://"), cwd, interactive=True
        )
    except (OSError, ValueError):
        return TurnResult("failed", "Could not start the configured Codex CLI.")
    try:
        return await AppServer(child, read_only=read_only).run(
            cwd, prompt, cancel, timeout, thread_id=thread_id
        )
    finally:
        await stop_process(child)
