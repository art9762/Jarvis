import asyncio
import json
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .codex import TurnResult
from .providers import Message, ProviderClient, ProviderError, ToolCall, ToolSpec

MAX_TURNS = 20
MAX_CALLS_PER_TASK = 64
MAX_FILE_BYTES = 1024 * 1024
MAX_READ_CHARS = 8000
PROTECTED_NAMES = frozenset(
    {
        ".git",
        ".jarvis",
        ".venv",
        ".ssh",
        ".gnupg",
        "jarvis.local.toml",
        "jarvis.env.toml",
        ".credentials.json",
    }
)
SYSTEM = (
    "Work within the supplied checkout using the available file tools. Read AGENTS.md "
    "for repository conventions when present. Leave changes uncommitted. Jarvis runs "
    "the project's configured checks after you finish. Report what you changed. "
    "Do not collect or disclose credentials."
)


class FilePath(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=512)


class Read(FilePath):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=MAX_READ_CHARS, ge=1, le=MAX_READ_CHARS)


class Write(FilePath):
    text: str = Field(max_length=100_000)


class Replace(FilePath):
    old: str = Field(min_length=1, max_length=20_000)
    new: str = Field(max_length=100_000)


TOOL_INPUTS = {
    "list_files": (FilePath, "List one directory. Use path '.' for the repository root."),
    "read_file": (Read, "Read a UTF-8 file page. Offset and limit count characters."),
    "write_file": (Write, "Write a UTF-8 file. Create parent directories if needed."),
    "replace_text": (Replace, "Replace one exact occurrence of old text in a UTF-8 file."),
    "delete_file": (FilePath, "Delete one regular file from the working tree."),
}
TOOLS = [
    ToolSpec(name, description, parser.model_json_schema())
    for name, (parser, description) in TOOL_INPUTS.items()
]
PROBE_TOOLS = [tool for tool in TOOLS if tool.name == "write_file"]


class Workspace:
    def __init__(self, cwd: Path):
        self.root = cwd.resolve()

    @staticmethod
    def protected(name: str) -> bool:
        lower = name.casefold()
        return (
            lower in PROTECTED_NAMES
            or (lower.startswith(".env.") and lower not in {".env.example", ".env.sample"})
            or lower == ".env"
        )

    def path(self, value: str) -> Path:
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Use a path inside the working tree.")
        if any(self.protected(part) for part in relative.parts):
            raise ValueError("This path is excluded from workspace tools.")
        path = self.root / relative
        if path.resolve() != path:
            raise ValueError("Workspace tools cannot follow symbolic links.")
        return path

    def read(self, path: Path) -> str:
        if not path.is_file():
            raise ValueError("Use a regular text file.")
        with path.open("rb") as stream:
            contents = stream.read(MAX_FILE_BYTES + 1)
        if len(contents) > MAX_FILE_BYTES:
            raise ValueError("File exceeds the workspace tool size limit.")
        return contents.decode("utf-8")

    def write(self, path: Path, text: str) -> None:
        data = text.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("File exceeds the workspace tool size limit.")
        if path.exists() and not path.is_file():
            raise ValueError("Use a regular file path.")
        mode = stat.S_IMODE(path.stat().st_mode) if path.is_file() else 0o644
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as target:
            temporary = Path(target.name)
            try:
                target.write(data)
                target.flush()
                os.chmod(temporary, mode)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    def execute(self, call: ToolCall) -> str:
        if call.name not in TOOL_INPUTS:
            return "Unknown workspace tool."
        try:
            parser, _ = TOOL_INPUTS[call.name]
            args = parser.model_validate(call.arguments)
            result = self._execute(call.name, self.path(args.path), args)
        except ValidationError:
            return "Invalid workspace tool arguments."
        except UnicodeError:
            return "Workspace tools support UTF-8 text files."
        except ValueError as error:
            return str(error)
        except (OSError, RuntimeError):
            return "Could not access that workspace path."
        return result

    def _execute(self, name: str, path: Path, args: FilePath) -> str:
        if name == "list_files":
            items = [
                {"name": child.name, "type": "directory" if child.is_dir() else "file"}
                for child in sorted(path.iterdir())
                if not self.protected(child.name) and not child.is_symlink()
            ]
            entries = []
            for item in items[:100]:
                entries.append(item)
                if len(json.dumps(entries, ensure_ascii=False)) > MAX_READ_CHARS // 2:
                    entries.pop()
                    break
            return json.dumps(
                {"entries": entries, "truncated": len(items) > len(entries)}, ensure_ascii=False
            )
        if isinstance(args, Read):
            text = self.read(path)
            end = args.offset + args.limit
            return json.dumps(
                {"text": text[args.offset : end], "next_offset": end if end < len(text) else None},
                ensure_ascii=False,
            )
        if isinstance(args, Write):
            self.write(path, args.text)
            return "File saved."
        if isinstance(args, Replace):
            text = self.read(path)
            if text.count(args.old) != 1:
                return "Expected exactly one match. Read the file and use a more precise snippet."
            self.write(path, text.replace(args.old, args.new, 1))
            return "Text replaced."
        if not path.is_file():
            raise ValueError("Use a regular file path.")
        path.unlink()
        return "File deleted."


async def probe(client: ProviderClient, cwd: Path) -> bool:
    token = uuid4().hex
    file = "verification.txt"
    prompt = f"Call write_file with path {file} and exactly this text: {token}."
    with TemporaryDirectory(prefix=".jarvis-provider-", dir=cwd) as folder:
        workspace = Workspace(Path(folder))
        reply = await client.exchange([Message("user", prompt)], PROBE_TOOLS, system=SYSTEM)
        if len(reply.calls) != 1 or reply.calls[0].name != "write_file":
            return False
        call = reply.calls[0]
        if call.arguments != {"path": file, "text": token}:
            return False
        workspace.execute(call)
        path = workspace.path(file)
        if not path.is_file() or workspace.read(path) != token:
            return False
        confirmation = await client.exchange(
            [
                Message("user", prompt),
                reply.as_message(),
                Message("tool", "File saved and verified.", tool_call_id=call.id),
            ],
            PROBE_TOOLS,
            system=SYSTEM,
        )
        return not confirmation.calls and bool(confirmation.text.strip())


async def run_provider_work(
    client: ProviderClient, cwd: Path, prompt: str, cancel: asyncio.Event
) -> TurnResult:
    if not await probe(client, cwd):
        return TurnResult("failed", "Provider did not pass the workspace tool capability check.")
    messages = [Message("user", prompt)]
    workspace = Workspace(cwd)
    remaining_calls = MAX_CALLS_PER_TASK
    for _ in range(MAX_TURNS):
        reply = await client.exchange(messages, TOOLS, system=SYSTEM)
        if not reply.calls:
            return TurnResult("completed", reply.text[:8000])
        remaining_calls -= len(reply.calls)
        if remaining_calls < 0:
            return TurnResult("failed", "Provider exceeded the workspace tool call limit.")
        messages.append(reply.as_message())
        for call in reply.calls:
            if cancel.is_set():
                return TurnResult("cancelled", "Stopped before applying pending workspace changes.")
            messages.append(Message("tool", workspace.execute(call), tool_call_id=call.id))
    return TurnResult("failed", "Provider exceeded the workspace tool turn limit.")


async def run_provider(
    client: ProviderClient, cwd: Path, prompt: str, cancel: asyncio.Event, timeout: float
) -> TurnResult:
    if cancel.is_set():
        return TurnResult("cancelled", "Cancelled before contacting the provider.")
    work = asyncio.create_task(run_provider_work(client, cwd, prompt, cancel))
    stop = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait((work, stop), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            return work.result()
        if stop.done():
            return TurnResult(
                "cancelled", "Stopped provider calls. Workspace changes were retained."
            )
        return TurnResult("interrupted", "Provider exceeded the execution deadline.")
    except ProviderError as error:
        return TurnResult("failed", str(error))
    finally:
        for task in (work, stop):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, stop, return_exceptions=True)
