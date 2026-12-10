import asyncio
import json
import os
import struct
import sys
from contextlib import aclosing
from uuid import uuid4

import httpx
import pytest

from jarvis.client import ClientError, JarvisClient, coordinator_url
from jarvis.speech_wav import InvalidWave, encode_wav, validate_wav
from jarvis.voice_terminal import (
    FRAME_BYTES,
    CommandPlayback,
    VoiceSettings,
    VoiceTerminal,
    capture_frames,
)

WAV = encode_wav(bytes(FRAME_BYTES))
QUIET = bytes(FRAME_BYTES)
SPEECH = struct.pack("<h", 1800) * (FRAME_BYTES // 2)
WAKE = struct.pack("<h", 2800) * (FRAME_BYTES // 2)


def test_https_reference_client_covers_task_and_turn_routes():
    task_id, session_id, turn_id = (str(uuid4()) for _ in range(3))
    seen = []

    async def dispatch(request):
        method, path = request.method, request.url.path
        seen.append((method, path))
        assert request.url.scheme == "https"
        assert request.headers["authorization"] == "Bearer test-device-token"
        if path == "/api/v1/tasks" and method == "POST":
            assert request.headers["idempotency-key"] == "project-task"
            assert json.loads(request.content) == {"project_id": "demo", "prompt": "Запуск"}
            return httpx.Response(202, json={"id": task_id})
        if path == "/api/v1/tasks" and method == "GET":
            return httpx.Response(200, json=[{"id": task_id}])
        if path == f"/api/v1/tasks/{task_id}/cancel":
            return httpx.Response(200, json={"id": task_id, "status": "cancelled"})
        if path == f"/api/v1/tasks/{task_id}":
            return httpx.Response(200, json={"id": task_id, "status": "queued"})
        if path == "/api/v1/sessions":
            assert json.loads(request.content) == {"project_id": "demo"}
            return httpx.Response(201, json={"id": session_id})
        if path == f"/api/v1/sessions/{session_id}/turns":
            if request.headers["content-type"] == "audio/wav":
                assert request.content == WAV and request.headers["idempotency-key"] == "audio"
            else:
                assert json.loads(request.content) == {"text": "Привет"}
                assert request.headers["idempotency-key"] == "text"
            return httpx.Response(202, json={"id": turn_id, "status": "queued"})
        if path == f"/api/v1/turns/{turn_id}":
            poll = seen.count((method, path))
            if poll == 1:
                raise httpx.ReadError("Connection dropped during polling", request=request)
            status = "processing" if poll == 2 else "completed"
            return httpx.Response(200, json={"id": turn_id, "status": status})
        if path == f"/api/v1/turns/{turn_id}/audio":
            return httpx.Response(200, headers={"content-type": "audio/wav"}, content=WAV)
        raise AssertionError(path)

    async def verify():
        async with JarvisClient(
            "https://jarvis.test:8765", "test-device-token", transport=httpx.MockTransport(dispatch)
        ) as client:
            assert (await client.create_task("demo", "Запуск", "project-task"))["id"] == task_id
            assert await client.list_tasks() == [{"id": task_id}]
            assert (await client.get_task(task_id))["status"] == "queued"
            assert (await client.cancel_task(task_id))["status"] == "cancelled"
            assert (await client.create_session("demo"))["id"] == session_id
            assert (await client.send_text(session_id, "Привет", "text"))["id"] == turn_id
            with pytest.raises(InvalidWave):
                await client.send_wav(session_id, b"not audio")
            assert (await client.send_wav(session_id, WAV, "audio"))["id"] == turn_id
            assert (await client.wait_turn(turn_id))["status"] == "completed"
            assert await client.get_audio(turn_id) == WAV
        assert seen.count(("GET", f"/api/v1/turns/{turn_id}")) == 3
        assert len(seen) == 11

    asyncio.run(verify())


def test_client_accepts_local_plaintext_only_and_handles_unauthorized():
    assert coordinator_url("http://127.0.0.1:8765").host == "127.0.0.1"
    with pytest.raises(ValueError, match="HTTPS"):
        coordinator_url("http://192.0.2.1:8765")
    with pytest.raises(ValueError, match="origin"):
        coordinator_url("https://user:pw@jarvis.test/")

    async def verify():
        async with JarvisClient(
            "https://jarvis.test",
            "old-device-token",
            transport=httpx.MockTransport(lambda _: httpx.Response(401)),
        ) as client:
            with pytest.raises(ClientError, match="HTTP 401"):
                await client.list_tasks()

    asyncio.run(verify())


@pytest.mark.parametrize("status", [401, 404])
def test_wait_turn_surfaces_http_failure_without_polling_again(status):
    turn_id = str(uuid4())
    seen = []

    def dispatch(request):
        seen.append(request.url.path)
        return httpx.Response(status)

    async def verify():
        async with JarvisClient(
            "https://jarvis.test", "test-device-token", transport=httpx.MockTransport(dispatch)
        ) as client:
            with pytest.raises(ClientError, match=f"HTTP {status}"):
                await client.wait_turn(turn_id, timeout=2)

    asyncio.run(verify())
    assert seen == [f"/api/v1/turns/{turn_id}"]


def test_wait_turn_keeps_its_deadline_when_the_coordinator_stays_unreachable():
    def dispatch(request):
        raise httpx.ConnectError("Coordinator is unreachable", request=request)

    async def verify():
        async with JarvisClient(
            "https://jarvis.test", "test-device-token", transport=httpx.MockTransport(dispatch)
        ) as client:
            with pytest.raises(ClientError, match="Turn did not finish before the timeout"):
                await client.wait_turn(str(uuid4()), timeout=0.05)

    asyncio.run(verify())


@pytest.mark.parametrize("manual_interrupt", [False, True])
def test_wake_local_then_barge_in_replaces_playback(manual_interrupt):
    async def verify():
        active = asyncio.Event()
        interrupted = asyncio.Event()
        trigger = asyncio.Event()
        uploads = []

        class LocalWake:
            wakes = 0

            def accept(self, frame):
                if frame == WAKE:
                    self.wakes += 1
                    return True
                return False

            def reset(self):
                pass

        detector = LocalWake()

        async def submit(wav):
            validate_wav(wav)
            uploads.append(wav)
            return WAV if len(uploads) == 1 else None

        async def play(wav):
            assert wav == WAV
            active.set()
            try:
                await asyncio.Future()
            finally:
                interrupted.set()

        async def frames():
            for frame in [QUIET] * 24:
                yield frame
            assert uploads == []
            for frame in [WAKE] + [SPEECH] * 6 + [QUIET] * 9:
                yield frame
                await asyncio.sleep(0)
            assert active.is_set()
            if manual_interrupt:
                trigger.set()
            for frame in [SPEECH] * 7 + [QUIET] * 8:
                yield frame
                await asyncio.sleep(0)

        terminal = VoiceTerminal(
            submit,
            play,
            settings=VoiceSettings(silence_ms=100, max_seconds=1),
            wake=detector,
        )
        await terminal.run(frames(), trigger)
        assert detector.wakes == 1
        assert interrupted.is_set() and len(uploads) == 2

    asyncio.run(verify())


def test_capture_command_retains_frame_alignment():
    command = (
        sys.executable,
        "-c",
        f"import sys; sys.stdout.buffer.write(bytes({FRAME_BYTES * 2 + 1}))",
    )

    async def verify():
        async with aclosing(capture_frames(command)) as audio:
            frames = [frame async for frame in audio]
        assert frames == [QUIET, QUIET]

    asyncio.run(verify())


def test_playback_interrupt_reaps_subprocess(tmp_path):
    marker = tmp_path / "player.pid"
    program = (
        "import os, sys, time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
    )
    playback = CommandPlayback((sys.executable, "-c", program, str(marker), "{wav}"))

    async def verify():
        task = asyncio.create_task(playback(WAV))
        try:
            async with asyncio.timeout(5):
                while not marker.exists() or not marker.read_text():
                    await asyncio.sleep(0.01)
            pid = int(marker.read_text())
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(verify())
