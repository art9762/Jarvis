import asyncio
import logging
from dataclasses import KW_ONLY, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

import httpx

from .codex import drain_output, start_process, stop_process
from .speech_wav import MAX_OUTPUT_SECONDS, SAMPLE_RATE, max_wav_bytes, validate_wav

logger = logging.getLogger(__name__)
MAX_TRANSCRIPT_CHARS = 32000


class Speech(Protocol):
    async def transcribe(self, wav: bytes) -> str: ...

    async def synthesize(self, text: str) -> bytes: ...


class SpeechError(RuntimeError):
    """A speech engine could not produce a usable result."""


async def run_audio_engine(
    command: tuple[str, ...],
    directory: Path,
    name: str,
    timeout: float,
    *,
    input_data: bytes | None = None,
) -> None:
    try:
        child = await start_process(command, directory, interactive=input_data is not None)
    except (OSError, ValueError):
        raise SpeechError(f"Could not start {name}") from None
    output = asyncio.create_task(drain_output(child.stdout))
    try:
        async with asyncio.timeout(timeout):
            stdin = child.process.stdin
            if input_data is not None and stdin is not None:
                stdin.write(input_data)
                await stdin.drain()
                stdin.close()
            code = await child.process.wait()
    except TimeoutError:
        raise SpeechError(f"{name} timed out") from None
    except (BrokenPipeError, ConnectionError):
        raise SpeechError(f"{name} stopped before receiving its input") from None
    finally:
        output.cancel()
        await asyncio.gather(output, return_exceptions=True)
        await stop_process(child)
    if code != 0:
        raise SpeechError(f"{name} exited with code {code}")


def transcript_text(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= MAX_TRANSCRIPT_CHARS:
        raise SpeechError("Speech recognizer returned an empty or oversized transcript")
    return value.strip()


@dataclass(frozen=True)
class LocalSpeech:
    whisper_model: Path
    piper_model: Path
    _: KW_ONLY
    whisper_command: tuple[str, ...] = ("whisper-cli",)
    piper_command: tuple[str, ...] = ("piper",)
    ffmpeg_command: tuple[str, ...] = ("ffmpeg",)
    language: str = "ru"
    timeout: float = 90

    async def transcribe(self, wav: bytes) -> str:
        validate_wav(wav)
        with TemporaryDirectory(prefix="jarvis-speech-") as temporary:
            directory = Path(temporary)
            (directory / "input.wav").write_bytes(wav)
            await run_audio_engine(
                (
                    *self.whisper_command,
                    "-m",
                    str(self.whisper_model.expanduser().resolve()),
                    "-l",
                    self.language,
                    "-f",
                    "input.wav",
                    "-otxt",
                    "-of",
                    "transcript",
                ),
                directory,
                "whisper.cpp",
                self.timeout,
            )
            try:
                with (directory / "transcript.txt").open(encoding="utf-8") as stream:
                    raw = stream.read(MAX_TRANSCRIPT_CHARS + 1)
                if len(raw) > MAX_TRANSCRIPT_CHARS:
                    raise SpeechError("Whisper transcript exceeded the size limit")
                return transcript_text(raw)
            except (OSError, UnicodeError):
                raise SpeechError("Could not read the whisper.cpp transcript") from None

    async def synthesize(self, text: str) -> bytes:
        if not text.strip() or len(text) > MAX_TRANSCRIPT_CHARS:
            raise SpeechError("Expected non-empty text within the speech synthesis limit")
        with TemporaryDirectory(prefix="jarvis-speech-") as temporary:
            directory = Path(temporary)
            await run_audio_engine(
                (
                    *self.piper_command,
                    "--model",
                    str(self.piper_model.expanduser().resolve()),
                    "--output-file",
                    "piper.wav",
                ),
                directory,
                "Piper",
                self.timeout,
                input_data=(text + "\n").encode(),
            )
            await run_audio_engine(
                (
                    *self.ffmpeg_command,
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-i",
                    "piper.wav",
                    "-t",
                    str(MAX_OUTPUT_SECONDS + 1),
                    "-ac",
                    "1",
                    "-ar",
                    str(SAMPLE_RATE),
                    "-c:a",
                    "pcm_s16le",
                    "reply.wav",
                ),
                directory,
                "FFmpeg",
                self.timeout,
            )
            try:
                with (directory / "reply.wav").open("rb") as stream:
                    audio = stream.read(max_wav_bytes(MAX_OUTPUT_SECONDS) + 1)
                validate_wav(audio, max_seconds=MAX_OUTPUT_SECONDS)
            except (OSError, ValueError):
                raise SpeechError("Piper produced an invalid PCM WAV response") from None
            return audio


@dataclass(frozen=True)
class OpenAISpeech:
    local: Speech
    _: KW_ONLY
    base_url: str
    api_key: str = field(repr=False)
    model: str = "gpt-4o-mini-transcribe"
    language: str = "ru"
    timeout: float = 20
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        url = httpx.URL(self.base_url)
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError("The cloud speech endpoint requires an HTTPS base URL")
        if not self.api_key:
            raise ValueError("The cloud speech endpoint requires an API key")

    async def transcribe(self, wav: bytes) -> str:
        validate_wav(wav)
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self.transport,
                trust_env=False,
            ) as client:
                response = await client.post(
                    f"{self.base_url.rstrip('/')}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    files={"file": ("turn.wav", wav, "audio/wav")},
                    data={"model": self.model, "language": self.language},
                )
                response.raise_for_status()
                body = response.json()
                return transcript_text(body.get("text") if isinstance(body, dict) else None)
        except (httpx.HTTPError, ValueError, SpeechError):
            logger.warning("Cloud transcription failed; trying the local recognizer")
            return await self.local.transcribe(wav)

    async def synthesize(self, text: str) -> bytes:
        return await self.local.synthesize(text)
