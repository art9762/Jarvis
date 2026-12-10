import argparse
import asyncio
import ipaddress
import json
import ssl
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx

from .config import read_token
from .speech_wav import MAX_INPUT_SECONDS, MAX_OUTPUT_SECONDS, max_wav_bytes, validate_wav

DEFAULT_URL = "http://127.0.0.1:8765"
TERMINAL_TURN_STATES = {"completed", "failed"}
# A meeting request transcribes and matches the voice before committing the turn.
MEETING_AUDIO_TIMEOUT = httpx.Timeout(135, connect=10, write=20, pool=10)
Record = dict[str, Any]


class ClientError(RuntimeError):
    """The coordinator could not complete a client request."""


class ClientConnectionError(ClientError):
    """No HTTP result was received from the coordinator."""


def local_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def coordinator_url(value: str) -> httpx.URL:
    url = httpx.URL(value)
    if not url.host or url.userinfo or url.path != "/" or url.query or url.fragment:
        raise ValueError("Use the coordinator origin as --url")
    if url.scheme != "https" and not (url.scheme == "http" and local_host(url.host)):
        raise ValueError("The coordinator URL requires HTTPS outside loopback")
    return url


def canonical_id(record_id: str) -> str:
    try:
        return str(UUID(record_id))
    except (TypeError, ValueError, AttributeError):
        raise ClientError("Coordinator record IDs must be UUIDs") from None


def record_path(collection: str, record_id: str) -> str:
    return f"/api/v1/{collection}/{canonical_id(record_id)}"


def retry_header(key: str | None) -> dict[str, str]:
    return {"Idempotency-Key": key} if key is not None else {}


class JarvisClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        ca_cert: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        verify = ssl.create_default_context(cafile=str(ca_cert)) if ca_cert else True
        self.http = httpx.AsyncClient(
            base_url=coordinator_url(url),
            verify=verify,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            trust_env=False,
            timeout=10,
        )

    async def __aenter__(self) -> "JarvisClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.aclose()

    async def _json(self, method: str, path: str, **kwargs: Any) -> Record | list[Record]:
        try:
            response = await self.http.request(method, path, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise ClientError(
                f"Coordinator rejected the request (HTTP {error.response.status_code})"
            ) from None
        except httpx.RequestError:
            raise ClientConnectionError("Could not reach the coordinator") from None
        try:
            data = response.json()
        except ValueError:
            raise ClientError("Coordinator response was not valid JSON") from None
        if isinstance(data, dict) or (
            isinstance(data, list) and all(isinstance(item, dict) for item in data)
        ):
            return data
        raise ClientError("Unexpected coordinator response")

    async def create_task(self, project_id: str, prompt: str, key: str | None = None) -> Record:
        return await self._record(
            "POST",
            "/api/v1/tasks",
            json={"project_id": project_id, "prompt": prompt},
            headers=retry_header(key),
        )

    async def list_tasks(self) -> list[Record]:
        payload = await self._json("GET", "/api/v1/tasks")
        if not isinstance(payload, list):
            raise ClientError("Coordinator did not return a task list")
        return payload

    async def get_task(self, task_id: str) -> Record:
        return await self._record("GET", record_path("tasks", task_id))

    async def cancel_task(self, task_id: str) -> Record:
        return await self._record("POST", f"{record_path('tasks', task_id)}/cancel")

    async def create_session(self, project_id: str | None = None) -> Record:
        payload = {} if project_id is None else {"project_id": project_id}
        return await self._record("POST", "/api/v1/sessions", json=payload)

    async def send_text(self, session_id: str, text: str, key: str | None = None) -> Record:
        return await self._record(
            "POST",
            f"{record_path('sessions', session_id)}/turns",
            json={"text": text},
            headers=retry_header(key),
        )

    async def send_wav(self, session_id: str, wav: bytes, key: str | None = None) -> Record:
        validate_wav(wav)
        return await self._record(
            "POST",
            f"{record_path('sessions', session_id)}/turns",
            content=wav,
            headers={**retry_header(key), "Content-Type": "audio/wav"},
        )

    async def create_meeting(self, participants: list[str]) -> Record:
        return await self._record("POST", "/api/v1/meetings", json={"participants": participants})

    async def get_meeting(self, meeting_id: str) -> Record:
        return await self._record("GET", record_path("meetings", meeting_id))

    async def list_meeting_turns(self, meeting_id: str, limit: int = 120) -> list[Record]:
        payload = await self._json(
            "GET", f"{record_path('meetings', meeting_id)}/turns", params={"limit": limit}
        )
        if not isinstance(payload, list):
            raise ClientError("Coordinator did not return the meeting turn list")
        return payload

    async def send_meeting_wav(
        self,
        meeting_id: str,
        wav: bytes,
        *,
        key: str | None = None,
        participant_id: str | None = None,
    ) -> Record:
        headers = {"Idempotency-Key": key if key is not None else str(uuid4())}
        if participant_id is not None:
            headers["X-Participant-Id"] = canonical_id(participant_id)
        return await self._meeting_audio(
            f"{record_path('meetings', meeting_id)}/turns", wav, headers=headers
        )

    async def enroll_meeting_speaker(
        self, meeting_id: str, participant_id: str, wav: bytes
    ) -> Record:
        parent = record_path("meetings", meeting_id)
        participant = f"{parent}/participants/{canonical_id(participant_id)}"
        return await self._meeting_audio(f"{participant}/samples", wav)

    async def assign_meeting_speaker(
        self, meeting_id: str, turn_id: str, participant_id: str
    ) -> Record:
        path = f"{record_path('meetings', meeting_id)}/turns/{canonical_id(turn_id)}/assign"
        return await self._record(
            "POST", path, json={"participant_id": canonical_id(participant_id)}
        )

    async def _meeting_audio(
        self, path: str, wav: bytes, *, headers: dict[str, str] | None = None
    ) -> Record:
        validate_wav(wav)
        headers = {**(headers or {}), "Content-Type": "audio/wav"}
        try:
            return await self._record(
                "POST", path, content=wav, headers=headers, timeout=MEETING_AUDIO_TIMEOUT
            )
        except ClientConnectionError:
            return await self._record(
                "POST", path, content=wav, headers=headers, timeout=MEETING_AUDIO_TIMEOUT
            )

    async def get_turn(self, turn_id: str) -> Record:
        return await self._record("GET", record_path("turns", turn_id))

    async def wait_turn(self, turn_id: str, timeout: float = 120) -> Record:
        try:
            async with asyncio.timeout(timeout):
                while True:
                    with suppress(ClientConnectionError):
                        turn = await self.get_turn(turn_id)
                        state = turn.get("status")
                        if state in TERMINAL_TURN_STATES:
                            return turn
                        if state not in {"queued", "processing"}:
                            raise ClientError("Coordinator returned an unknown turn state")
                    await asyncio.sleep(0.25)
        except TimeoutError:
            raise ClientError("Turn did not finish before the timeout") from None

    async def get_audio(self, turn_id: str) -> bytes:
        try:
            async with self.http.stream("GET", f"{record_path('turns', turn_id)}/audio") as reply:
                reply.raise_for_status()
                media_type = reply.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if media_type != "audio/wav":
                    raise ClientError("Coordinator did not return audio/wav")
                result = bytearray()
                async for chunk in reply.aiter_bytes(chunk_size=65536):
                    if len(result) + len(chunk) > max_wav_bytes(MAX_OUTPUT_SECONDS):
                        raise ClientError("Coordinator WAV response exceeded the size limit")
                    result.extend(chunk)
        except httpx.HTTPStatusError as error:
            raise ClientError(
                f"Coordinator rejected the audio request (HTTP {error.response.status_code})"
            ) from None
        except httpx.RequestError:
            raise ClientConnectionError("Could not fetch the coordinator WAV response") from None
        audio = bytes(result)
        validate_wav(audio, max_seconds=MAX_OUTPUT_SECONDS)
        return audio

    async def _record(self, method: str, path: str, **kwargs: Any) -> Record:
        payload = await self._json(method, path, **kwargs)
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise ClientError("Coordinator did not return a record ID")
        return payload


def read_wav(path: Path) -> bytes:
    with path.open("rb") as file:
        return file.read(max_wav_bytes(MAX_INPUT_SECONDS) + 1)


def client_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--token-env", default="JARVIS_PHONE_TOKEN")
    parser.add_argument("--ca-cert", type=Path)


def parser() -> argparse.ArgumentParser:
    args = argparse.ArgumentParser(prog="jarvis-client")
    client_options(args)
    commands = args.add_subparsers(dest="command", required=True)

    create = commands.add_parser("task-create")
    create.add_argument("project_id")
    create.add_argument("prompt")
    create.add_argument("--key")
    commands.add_parser("task-list")
    commands.add_parser("task-get").add_argument("id")
    commands.add_parser("task-cancel").add_argument("id")
    commands.add_parser("session-create").add_argument("--project")
    for name, arg_name, arg_type in (
        ("turn-text", "text", str),
        ("turn-wav", "file", Path),
    ):
        turn = commands.add_parser(name)
        turn.add_argument("session_id")
        turn.add_argument(arg_name, type=arg_type)
        turn.add_argument("--key")
        turn.add_argument("--wait", action="store_true")
        turn.add_argument("--audio-out", type=Path)
    commands.add_parser("turn-get").add_argument("id")
    download = commands.add_parser("turn-audio")
    download.add_argument("id")
    download.add_argument("output", type=Path)

    commands.add_parser("meeting-create").add_argument("participants", nargs="+")
    commands.add_parser("meeting-open").add_argument("meeting_id")
    turns = commands.add_parser("meeting-turns")
    turns.add_argument("meeting_id")
    turns.add_argument("--limit", type=int, default=120)
    voice = commands.add_parser("meeting-wav")
    voice.add_argument("meeting_id")
    voice.add_argument("file", type=Path)
    voice.add_argument("--key")
    voice.add_argument("--speaker")
    assign = commands.add_parser("meeting-assign")
    assign.add_argument("meeting_id")
    assign.add_argument("turn_id")
    assign.add_argument("participant_id")
    enroll = commands.add_parser("meeting-enroll")
    enroll.add_argument("meeting_id")
    enroll.add_argument("participant_id")
    enroll.add_argument("file", type=Path)
    return args


async def execute(client: JarvisClient, args: argparse.Namespace) -> Record | list[Record] | None:
    match args.command:
        case "task-create":
            return await client.create_task(args.project_id, args.prompt, args.key)
        case "task-list":
            return await client.list_tasks()
        case "task-get":
            return await client.get_task(args.id)
        case "task-cancel":
            return await client.cancel_task(args.id)
        case "session-create":
            return await client.create_session(args.project)
        case "turn-text" | "turn-wav":
            if args.command == "turn-text":
                turn = await client.send_text(args.session_id, args.text, args.key)
            else:
                turn = await client.send_wav(args.session_id, read_wav(args.file), args.key)
            if args.wait or args.audio_out:
                turn = await client.wait_turn(turn["id"])
            if args.audio_out:
                args.audio_out.write_bytes(await client.get_audio(turn["id"]))
            return turn
        case "turn-get":
            return await client.get_turn(args.id)
        case "turn-audio":
            args.output.write_bytes(await client.get_audio(args.id))
        case "meeting-create":
            return await client.create_meeting(args.participants)
        case "meeting-open":
            return await client.get_meeting(args.meeting_id)
        case "meeting-turns":
            return await client.list_meeting_turns(args.meeting_id, args.limit)
        case "meeting-wav":
            return await client.send_meeting_wav(
                args.meeting_id, read_wav(args.file), key=args.key, participant_id=args.speaker
            )
        case "meeting-assign":
            return await client.assign_meeting_speaker(
                args.meeting_id, args.turn_id, args.participant_id
            )
        case "meeting-enroll":
            return await client.enroll_meeting_speaker(
                args.meeting_id, args.participant_id, read_wav(args.file)
            )
    return None


async def run_cli(args: argparse.Namespace) -> Record | list[Record] | None:
    async with JarvisClient(args.url, read_token(args.token_env), ca_cert=args.ca_cert) as client:
        return await execute(client, args)


def main() -> None:
    args = parser().parse_args()
    try:
        result = asyncio.run(run_cli(args))
    except (ClientError, OSError, ValueError) as error:
        print(f"jarvis-client: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    if result is not None:
        print(json.dumps(result, ensure_ascii=False))
        if (
            isinstance(result, dict)
            and args.command.startswith("turn-")
            and result.get("status") == "failed"
        ):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
