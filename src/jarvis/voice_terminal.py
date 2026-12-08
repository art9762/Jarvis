import argparse
import asyncio
import logging
import os
import shlex
import signal
import sys
from array import array
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from uuid import uuid4

from .client import ClientConnectionError, ClientError, JarvisClient, Record, client_options
from .codex import ChildProcess, drain_output, signal_group, start_process
from .config import read_token
from .speech_wav import (
    MAX_INPUT_SECONDS,
    MAX_OUTPUT_SECONDS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    encode_wav,
)

logger = logging.getLogger(__name__)
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * SAMPLE_WIDTH
MIN_SPEECH_FRAMES = 3
MEETING_PENDING_UTTERANCES = 3


class WakeDetector(Protocol):
    def accept(self, frame: bytes) -> bool: ...

    def reset(self) -> None: ...


class SherpaWakeDetector:
    def __init__(
        self,
        *,
        tokens: Path,
        encoder: Path,
        decoder: Path,
        joiner: Path,
        keywords_file: Path,
        keyword: str,
        threads: int = 2,
        score: float = 1,
        threshold: float = 0.25,
        beam: int = 4,
    ):
        try:
            import numpy as np
            import sherpa_onnx
        except ImportError:
            raise ValueError("Wake mode requires the sherpa-onnx and numpy packages") from None
        models = {
            "tokens": tokens,
            "encoder": encoder,
            "decoder": decoder,
            "joiner": joiner,
            "keywords_file": keywords_file,
        }
        for name, path in models.items():
            if not path.is_file():
                raise ValueError(f"Sherpa {name} file does not exist")
        if threads < 1 or not keyword or beam < 1:
            raise ValueError("Sherpa needs a positive thread count and beam, and a wake label")
        if not 0 < threshold <= 1 or not 0 < score <= 10:
            raise ValueError("Invalid Sherpa keyword threshold or score")
        self.np = np
        self.spotter = sherpa_onnx.KeywordSpotter(
            **{name: str(path) for name, path in models.items()},
            num_threads=threads,
            max_active_paths=beam,
            keywords_score=score,
            keywords_threshold=threshold,
            provider="cpu",
        )
        self.stream = self.spotter.create_stream()
        self.keyword = keyword

    def accept(self, frame: bytes) -> bool:
        values = self.np.frombuffer(frame, dtype="<i2").astype(self.np.float32) / 32768
        self.stream.accept_waveform(SAMPLE_RATE, values)
        while self.spotter.is_ready(self.stream):
            self.spotter.decode_stream(self.stream)
            result = self.spotter.get_result(self.stream)
            if result:
                self.reset()
                if result == self.keyword:
                    return True
        return False

    def reset(self) -> None:
        self.spotter.reset_stream(self.stream)


async def stop_audio(child: ChildProcess) -> None:
    try:
        try:
            signal_group(child.process, signal.SIGKILL)
        except PermissionError:
            # macOS can report EPERM for a process group whose leader has exited.
            pass
        await asyncio.wait_for(child.process.wait(), timeout=2)
    finally:
        child.stdout_transport.close()


async def capture_frames(command: tuple[str, ...]) -> AsyncIterator[bytes]:
    child = await start_process(command, Path.cwd())
    try:
        while frame := await child.stdout.read(FRAME_BYTES):
            if len(frame) < FRAME_BYTES:
                try:
                    frame += await child.stdout.readexactly(FRAME_BYTES - len(frame))
                except asyncio.IncompleteReadError:
                    break
            yield frame
        try:
            code = await asyncio.wait_for(child.process.wait(), timeout=1)
        except TimeoutError:
            raise RuntimeError("Audio capture process closed stdout before exiting") from None
        if code:
            raise RuntimeError(f"Audio capture process exited with code {code}")
    finally:
        await stop_audio(child)


class CommandPlayback:
    def __init__(self, command: tuple[str, ...]):
        if not command or "{wav}" not in command:
            raise ValueError("Playback command must include a separate {wav} argument")
        self.command = command

    async def __call__(self, wav: bytes) -> None:
        with TemporaryDirectory(prefix="jarvis-playback-") as directory:
            reply = Path(directory) / "reply.wav"
            reply.write_bytes(wav)
            command = tuple(
                str(reply) if argument == "{wav}" else argument for argument in self.command
            )
            child = await start_process(command, Path.cwd())
            output = asyncio.create_task(drain_output(child.stdout))
            try:
                code = await asyncio.wait_for(child.process.wait(), timeout=MAX_OUTPUT_SECONDS + 5)
                if code:
                    raise RuntimeError(f"Audio playback process exited with code {code}")
            finally:
                try:
                    await stop_audio(child)
                finally:
                    output.cancel()
                    await asyncio.gather(output, return_exceptions=True)


def is_speech(frame: bytes, threshold: int) -> bool:
    if len(frame) != FRAME_BYTES:
        raise ValueError("Expected 20 ms frames of 16 kHz mono signed PCM")
    values = array("h", frame)
    if sys.byteorder != "little":
        values.byteswap()
    return sum(sample * sample for sample in values) >= len(values) * threshold * threshold


@dataclass(frozen=True)
class VoiceSettings:
    speech_rms: int = 450
    silence_ms: int = 650
    max_seconds: int = MAX_INPUT_SECONDS
    preroll_ms: int = 320

    def __post_init__(self) -> None:
        if not 1 <= self.speech_rms < 32768 or not 100 <= self.silence_ms <= 5000:
            raise ValueError("Invalid voice activity threshold or end-of-utterance timeout")
        if not 1 <= self.max_seconds <= MAX_INPUT_SECONDS or not 60 <= self.preroll_ms <= 500:
            raise ValueError("Invalid maximum capture duration or pre-roll")


@dataclass
class Utterance:
    captured: list[bytes]
    speech_frames: int = 0
    quiet_frames: int = 0
    frames_after_trigger: int = 0

    def append(self, frame: bytes, voiced: bool) -> None:
        self.captured.append(frame)
        self.speech_frames += int(voiced)
        self.quiet_frames = 0 if voiced else self.quiet_frames + 1
        self.frames_after_trigger += 1

    def finished(self, settings: VoiceSettings) -> bool:
        return (
            len(self.captured) * FRAME_MS >= settings.max_seconds * 1000
            or (
                self.speech_frames >= MIN_SPEECH_FRAMES
                and self.quiet_frames * FRAME_MS >= settings.silence_ms
            )
            or (
                self.speech_frames < MIN_SPEECH_FRAMES
                and self.frames_after_trigger * FRAME_MS >= 4000
            )
        )

    def wav(self) -> bytes | None:
        if self.speech_frames < MIN_SPEECH_FRAMES:
            return None
        return encode_wav(b"".join(self.captured))


@dataclass
class VoiceTerminal:
    submit: Callable[[bytes], Awaitable[bytes | None]]
    play: Callable[[bytes], Awaitable[None]]
    settings: VoiceSettings = field(default_factory=VoiceSettings)
    wake: WakeDetector | None = None

    async def _reply(self, wav: bytes) -> bytes | None:
        try:
            return await self.submit(wav)
        except (ClientError, ValueError) as error:
            logger.warning("Voice turn failed: %s", error)
            return None

    async def _play(self, wav: bytes) -> None:
        try:
            await self.play(wav)
        except (OSError, RuntimeError, TimeoutError) as error:
            logger.warning("Playback failed: %s", error)

    async def run(self, frames: AsyncIterable[bytes], trigger: asyncio.Event) -> None:
        pre_roll: deque[bytes] = deque(maxlen=self.settings.preroll_ms // FRAME_MS)
        utterance: Utterance | None = None
        reply: asyncio.Task[bytes | None] | None = None
        playback: asyncio.Task[None] | None = None
        stopping: asyncio.Task[None] | None = None
        speech_during_playback = 0
        try:
            async for frame in frames:
                if stopping is not None and stopping.done():
                    await asyncio.gather(stopping, return_exceptions=True)
                    stopping = None
                if reply is not None and reply.done():
                    wav = reply.result()
                    reply = None
                    if wav is not None:
                        if stopping is not None:
                            await asyncio.gather(stopping, return_exceptions=True)
                            stopping = None
                        playback = asyncio.create_task(self._play(wav))
                if playback is not None and playback.done():
                    playback.result()
                    playback = None
                    speech_during_playback = 0

                voiced = is_speech(frame, self.settings.speech_rms)
                pre_roll.append(frame)
                if utterance is not None:
                    utterance.append(frame, voiced)
                    if utterance.finished(self.settings):
                        wav = utterance.wav()
                        if wav is not None:
                            reply = asyncio.create_task(self._reply(wav))
                        utterance = None
                        pre_roll.clear()
                        if self.wake is not None:
                            self.wake.reset()
                    continue
                if reply is not None:
                    pre_roll.clear()
                    continue

                manual = trigger.is_set()
                if manual:
                    trigger.clear()
                if playback is not None:
                    speech_during_playback = speech_during_playback + 1 if voiced else 0
                    if manual or speech_during_playback >= MIN_SPEECH_FRAMES:
                        playback.cancel()
                        stopping, playback = playback, None
                        speech_frames = min(speech_during_playback, MIN_SPEECH_FRAMES)
                        preceding = list(pre_roll)[-(speech_frames or 1) :]
                        utterance = Utterance(preceding, speech_frames=speech_frames)
                        speech_during_playback = 0
                elif manual or (self.wake is not None and self.wake.accept(frame)):
                    utterance = Utterance(list(pre_roll))

            if utterance is not None and (wav := utterance.wav()) is not None:
                reply = asyncio.create_task(self._reply(wav))
            if reply is not None and (wav := await reply) is not None:
                await self._play(wav)
            if playback is not None:
                await playback
        finally:
            pending = [task for task in (reply, playback, stopping) if task is not None]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def meeting_utterances(
    frames: AsyncIterable[bytes],
    trigger: asyncio.Event,
    settings: VoiceSettings,
    *,
    manual: bool,
) -> AsyncIterator[bytes]:
    pre_roll: deque[bytes] = deque(maxlen=settings.preroll_ms // FRAME_MS)
    utterance: Utterance | None = None
    voiced_streak = 0
    async for frame in frames:
        voiced = is_speech(frame, settings.speech_rms)
        pre_roll.append(frame)
        pressed = trigger.is_set()
        if pressed:
            trigger.clear()
        if utterance is None:
            voiced_streak = voiced_streak + 1 if voiced else 0
            if pressed or (not manual and voiced_streak >= MIN_SPEECH_FRAMES):
                utterance = Utterance(
                    list(pre_roll), speech_frames=min(voiced_streak, MIN_SPEECH_FRAMES)
                )
            continue
        utterance.append(frame, voiced)
        if utterance.finished(settings):
            if (wav := utterance.wav()) is not None:
                yield wav
            utterance = None
            pre_roll.clear()
            voiced_streak = 0
    if utterance is not None and (wav := utterance.wav()) is not None:
        yield wav


async def run_meeting_capture(
    frames: AsyncIterable[bytes],
    trigger: asyncio.Event,
    settings: VoiceSettings,
    submit: Callable[[bytes], Awaitable[None]],
    *,
    manual: bool,
) -> None:
    pending: asyncio.Queue[bytes | None] = asyncio.Queue(MEETING_PENDING_UTTERANCES)

    async def deliver() -> None:
        while (audio := await pending.get()) is not None:
            try:
                await submit(audio)
            except (ClientError, ValueError) as error:
                logger.warning("Meeting turn failed: %s", error)

    async with asyncio.TaskGroup() as group:
        group.create_task(deliver())
        async for wav in meeting_utterances(frames, trigger, settings, manual=manual):
            try:
                pending.put_nowait(wav)
            except asyncio.QueueFull:
                logger.warning("Meeting upload queue is full; repeat the last utterance")
        await pending.put(None)


def describe_meeting_turn(
    result: Record,
    people: dict[str, str],
    *,
    show_text: bool,
) -> str:
    turn_id = result["id"]
    participant = result.get("participant_id")
    name = people.get(participant) if isinstance(participant, str) else None
    if name is None:
        choices = ", ".join(f"{label} ({identifier})" for identifier, label in people.items())
        line = f"Уточните, кто говорил. Реплика {turn_id}. Участники {choices}."
    else:
        line = f"{name} · {turn_id}"
    if show_text and (text := result.get("text")):
        return f"{line}\n{text}"
    return line


async def run_meeting(
    client: JarvisClient, args: argparse.Namespace, settings: VoiceSettings, trigger: asyncio.Event
) -> None:
    meeting = await client.get_meeting(args.meeting_id)
    people = {participant["id"]: participant["name"] for participant in meeting["participants"]}
    print(f"Запись встречи {meeting['id']}", flush=True)

    async def submit(wav: bytes) -> None:
        turn = await client.send_meeting_wav(meeting["id"], wav)
        print(describe_meeting_turn(turn, people, show_text=args.show_replies), flush=True)

    async with aclosing(capture_frames(args.capture)) as frames:
        await run_meeting_capture(frames, trigger, settings, submit, manual=args.manual)


def command_value(value: str) -> tuple[str, ...]:
    try:
        command = tuple(shlex.split(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    if not command:
        raise argparse.ArgumentTypeError("Expected an executable and optional arguments")
    return command


def parser() -> argparse.ArgumentParser:
    args = argparse.ArgumentParser(prog="jarvis-voice")
    client_options(args)
    args.add_argument("--project")
    mode = args.add_mutually_exclusive_group()
    mode.add_argument("--session-id")
    mode.add_argument("--meeting-id", help="Capture separated utterances for an existing meeting")
    args.add_argument("--show-replies", action="store_true")
    args.add_argument(
        "--capture",
        type=command_value,
        default="pw-record --rate 16000 --channels 1 --format s16 --raw -",
        help="Command that writes raw PCM s16le mono at 16 kHz to stdout",
    )
    args.add_argument("--play", type=command_value, default="pw-play {wav}")
    args.add_argument("--manual", action="store_true", help="Start a turn on Enter or SIGUSR1")
    args.add_argument("--tokens", type=Path)
    args.add_argument("--encoder", type=Path)
    args.add_argument("--decoder", type=Path)
    args.add_argument("--joiner", type=Path)
    args.add_argument("--keywords-file", type=Path)
    args.add_argument("--keyword", default="Джарвис")
    args.add_argument("--sherpa-score", type=float, default=1)
    args.add_argument("--sherpa-threshold", type=float, default=0.25)
    args.add_argument("--sherpa-beam", type=int, default=4)
    args.add_argument("--speech-rms", type=int, default=450)
    args.add_argument("--silence-ms", type=int, default=650)
    args.add_argument("--preroll-ms", type=int, default=320)
    args.add_argument("--max-seconds", type=int, default=MAX_INPUT_SECONDS)
    return args


def wake_detector(args: argparse.Namespace) -> WakeDetector | None:
    if args.manual:
        return None
    models = {
        name: getattr(args, name)
        for name in ("tokens", "encoder", "decoder", "joiner", "keywords_file")
    }
    if not all(models.values()):
        raise ValueError("Set the five Sherpa model/file arguments or select --manual")
    return SherpaWakeDetector(
        **models,
        keyword=args.keyword,
        score=args.sherpa_score,
        threshold=args.sherpa_threshold,
        beam=args.sherpa_beam,
    )


async def run_cli(args: argparse.Namespace) -> None:
    settings = VoiceSettings(
        speech_rms=args.speech_rms,
        silence_ms=args.silence_ms,
        preroll_ms=args.preroll_ms,
        max_seconds=args.max_seconds,
    )
    if args.meeting_id and args.project:
        raise ValueError("Choose the project when preparing the meeting plan")
    loop = asyncio.get_running_loop()
    trigger = asyncio.Event()
    loop.add_signal_handler(signal.SIGUSR1, trigger.set)
    controller = asyncio.current_task()
    assert controller is not None
    loop.add_signal_handler(signal.SIGTERM, controller.cancel)
    terminal_fd = sys.stdin.fileno() if sys.stdin.isatty() else None
    try:
        if terminal_fd is not None:

            def on_enter() -> None:
                if os.read(terminal_fd, 4096):
                    trigger.set()
                else:
                    loop.remove_reader(terminal_fd)

            loop.add_reader(terminal_fd, on_enter)
        async with JarvisClient(
            args.url, read_token(args.token_env), ca_cert=args.ca_cert
        ) as client:
            if args.meeting_id:
                await run_meeting(client, args, settings, trigger)
                return
            wake = wake_detector(args)
            play = CommandPlayback(args.play)
            session_id = args.session_id or (await client.create_session(args.project))["id"]

            async def submit(wav: bytes) -> bytes | None:
                key = str(uuid4())
                try:
                    turn = await client.send_wav(session_id, wav, key=key)
                except ClientConnectionError:
                    turn = await client.send_wav(session_id, wav, key=key)
                result = await client.wait_turn(turn["id"])
                if result["status"] == "failed":
                    raise ClientError("Coordinator marked the voice turn as failed")
                if args.show_replies and (text := result.get("reply")):
                    print(text, flush=True)
                return (
                    await client.get_audio(result["id"]) if result.get("audio_available") else None
                )

            terminal = VoiceTerminal(submit, play, settings=settings, wake=wake)
            async with aclosing(capture_frames(args.capture)) as frames:
                await terminal.run(frames, trigger)
    except asyncio.CancelledError:
        return
    finally:
        if terminal_fd is not None:
            loop.remove_reader(terminal_fd)
        loop.remove_signal_handler(signal.SIGUSR1)
        loop.remove_signal_handler(signal.SIGTERM)


def main(argv: Sequence[str] | None = None) -> None:
    arguments = parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        asyncio.run(run_cli(arguments))
    except KeyboardInterrupt:
        return
    except (ClientError, OSError, RuntimeError, ValueError) as error:
        print(f"jarvis-voice: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
