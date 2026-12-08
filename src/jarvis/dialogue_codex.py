import asyncio
from pathlib import Path

from .codex import run_codex
from .dialogue import DialogueReply


class CodexDialogue:
    def __init__(self, cwd: Path, command: tuple[str, ...], timeout: float):
        self.cwd = cwd
        self.command = command
        self.timeout = timeout

    async def reply(self, text: str, thread_id: str | None) -> DialogueReply:
        result = await run_codex(
            self.command,
            self.cwd,
            text,
            asyncio.Event(),
            self.timeout,
            read_only=True,
            thread_id=thread_id,
        )
        if result.status != "completed":
            raise RuntimeError(result.summary)
        return DialogueReply(result.summary, result.thread_id)
