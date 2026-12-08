import asyncio
import io
import json
import struct
import wave
from uuid import uuid4

import httpx
import pytest

from jarvis.client import JarvisClient, execute, parser
from jarvis.speech_wav import encode_wav, validate_wav
from jarvis.voice_terminal import (
    FRAME_BYTES,
    VoiceSettings,
    describe_meeting_turn,
    run_meeting_capture,
)

QUIET = bytes(FRAME_BYTES)
VOICE_FIRST = struct.pack("<h", 1800) * (FRAME_BYTES // 2)
VOICE_SECOND = struct.pack("<h", -1600) * (FRAME_BYTES // 2)
WAV = encode_wav(VOICE_FIRST)


def test_meeting_cli_routes_and_identical_upload_retry(tmp_path):
    meeting_id, speaker_id, turn_id = (str(uuid4()) for _ in range(3))
    root = f"/api/v1/meetings/{meeting_id}"
    speaker = {"id": speaker_id, "name": "Алиса", "samples": 0}
    meeting = {"id": meeting_id, "participants": [speaker]}
    assigned_turn = {"id": turn_id, "participant_id": speaker_id, "speaker_source": "manual"}
    wav_path = tmp_path / "turn.wav"
    wav_path.write_bytes(WAV)
    attempts = []

    async def request_handler(request):
        assert request.url.scheme == "https"
        assert request.headers["authorization"] == "Bearer fixture-token"
        method, path = request.method, request.url.path
        if method == "POST" and path == "/api/v1/meetings":
            assert json.loads(request.content) == {"participants": ["Алиса"]}
            return httpx.Response(201, json=meeting)
        if method == "GET" and path == root:
            return httpx.Response(200, json=meeting)
        if path == f"{root}/turns":
            if method == "GET":
                assert request.url.params["limit"] == "5"
                return httpx.Response(200, json=[assigned_turn])
            assert request.headers["X-Participant-Id"] == speaker_id
            assert request.headers["Content-Type"] == "audio/wav"
            assert request.extensions["timeout"]["read"] >= 120
            attempts.append((request.headers["Idempotency-Key"], request.content))
            if len(attempts) == 1:
                raise httpx.ReadError("Lost result after commit", request=request)
            return httpx.Response(201, json=assigned_turn)
        if method == "POST" and path == f"{root}/turns/{turn_id}/assign":
            assert json.loads(request.content) == {"participant_id": speaker_id}
            return httpx.Response(200, json=assigned_turn)
        if method == "POST" and path == f"{root}/participants/{speaker_id}/samples":
            assert request.headers["content-type"] == "audio/wav" and request.content == WAV
            return httpx.Response(201, json={**speaker, "samples": 1})
        raise AssertionError(path)

    async def verify():
        async with JarvisClient(
            "https://jarvis.test", "fixture-token", transport=httpx.MockTransport(request_handler)
        ) as client:
            args = parser()

            async def run(*command):
                return await execute(client, args.parse_args(command))

            assert await run("meeting-create", "Алиса") == meeting
            assert await run("meeting-open", meeting_id) == meeting
            assert await run("meeting-turns", meeting_id, "--limit", "5") == [assigned_turn]
            turn = await run(
                "meeting-wav", meeting_id, str(wav_path), "--key", "sample", "--speaker", speaker_id
            )
            assert turn == assigned_turn and attempts == [("sample", WAV), ("sample", WAV)]
            assert await run("meeting-assign", meeting_id, turn_id, speaker_id) == assigned_turn
            assert (await run("meeting-enroll", meeting_id, speaker_id, str(wav_path)))[
                "samples"
            ] == 1

    asyncio.run(verify())


@pytest.mark.parametrize("manual", [False, True])
def test_shared_microphone_captures_next_speaker_while_previous_is_uploading(manual):
    settings = VoiceSettings(silence_ms=100, max_seconds=1)
    uploads = []

    async def verify():
        trigger, first_upload, release_upload = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def submit(wav):
            validate_wav(wav, max_seconds=settings.max_seconds)
            with wave.open(io.BytesIO(wav), "rb") as source:
                samples = source.readframes(source.getnframes())
            uploads.append(samples)
            if len(uploads) == 1:
                first_upload.set()
                await release_upload.wait()

        async def frames():
            for frame in [QUIET] * 12:
                yield frame
            assert not uploads
            if manual:
                trigger.set()
            for frame in [VOICE_FIRST] * 6 + [QUIET] * 7:
                yield frame
                await asyncio.sleep(0)
            await asyncio.wait_for(first_upload.wait(), timeout=1)
            if manual:
                trigger.set()
            for frame in [VOICE_SECOND] * 6 + [QUIET] * 7:
                yield frame
                await asyncio.sleep(0)
            assert len(uploads) == 1
            release_upload.set()

        await run_meeting_capture(frames(), trigger, settings, submit, manual=manual)

    asyncio.run(verify())
    first, second = uploads
    assert VOICE_FIRST in first and VOICE_SECOND not in first
    assert VOICE_SECOND in second and VOICE_FIRST not in second


def test_show_speaker_or_ask_with_turn_id_and_keep_transcript_opt_in():
    speakers = {"known-id": "Алиса"}
    matched = {"id": "turn-id", "participant_id": "known-id", "text": "Личная реплика"}
    ambiguous = {**matched, "participant_id": None}
    assert describe_meeting_turn(matched, speakers, show_text=False) == "Алиса · turn-id"
    clarification = describe_meeting_turn(ambiguous, speakers, show_text=False)
    assert "Уточните" in clarification and "turn-id" in clarification
    assert "Алиса (known-id)" in clarification and "Личная реплика" not in clarification
    assert describe_meeting_turn(matched, speakers, show_text=True).endswith("Личная реплика")
