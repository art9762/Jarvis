import asyncio
import io
import sys
import wave

import httpx
import pytest

from jarvis.speech import LocalSpeech, OpenAISpeech, SpeechError
from jarvis.speech_wav import SAMPLE_RATE, InvalidWave, encode_wav, validate_wav

WAV = encode_wav(bytes(640))


def test_wav_shape_and_duration():
    validate_wav(encode_wav(bytes(30 * SAMPLE_RATE * 2)))
    with pytest.raises(InvalidWave):
        validate_wav(encode_wav(bytes((30 * SAMPLE_RATE + 1) * 2)))
    with pytest.raises(InvalidWave):
        validate_wav(WAV[:-1])
    with pytest.raises(InvalidWave):
        validate_wav(WAV + b"garbage")
    wrong_rate = io.BytesIO()
    with wave.open(wrong_rate, "wb") as stream:
        stream.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(640))
    with pytest.raises(InvalidWave, match="16 kHz"):
        validate_wav(wrong_rate.getvalue())


def test_local_speech_argv_and_wav(tmp_path, monkeypatch):
    fixture = tmp_path / "engine.py"
    fixture.write_text(
        """
import os
import sys
import wave
from pathlib import Path

mode, *args = sys.argv[1:]
assert "JARVIS_PHONE_TOKEN" not in os.environ
if mode == "whisper":
    assert args[0] == "-m" and args[1].endswith("whisper-model")
    assert args[2:] == ["-l", "ru", "-f", "input.wav", "-otxt", "-of", "transcript"]
    with wave.open("input.wav", "rb") as clip:
        assert clip.getframerate() == 16000
    Path("transcript.txt").write_text(" статус задач ", encoding="utf-8")
elif mode == "piper":
    assert args[0] == "--model" and args[1].endswith("piper-model")
    assert args[2:] == ["--output-file", "piper.wav"]
    assert sys.stdin.buffer.read().decode() == "Готово.\\n"
    Path("piper.wav").write_text("Unconverted fixture")
elif mode == "ffmpeg":
    assert args[-7:] == ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "reply.wav"]
    assert Path("piper.wav").is_file()
    with wave.open("reply.wav", "wb") as clip:
        clip.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        clip.writeframes(bytes(640))
else:
    raise AssertionError(mode)
"""
    )
    monkeypatch.setenv("JARVIS_PHONE_TOKEN", "test-device-token")
    adapter = LocalSpeech(
        tmp_path / "whisper-model",
        tmp_path / "piper-model",
        whisper_command=(sys.executable, str(fixture), "whisper"),
        piper_command=(sys.executable, str(fixture), "piper"),
        ffmpeg_command=(sys.executable, str(fixture), "ffmpeg"),
    )

    async def verify():
        assert await adapter.transcribe(WAV) == "статус задач"
        assert await adapter.synthesize("Готово.") == WAV

    asyncio.run(verify())


def test_local_speech_failing_command(tmp_path):
    adapter = LocalSpeech(
        tmp_path / "whisper-model",
        tmp_path / "piper-model",
        whisper_command=(sys.executable, "-c", "raise SystemExit(8)"),
    )
    with pytest.raises(SpeechError, match="whisper.cpp exited with code 8"):
        asyncio.run(adapter.transcribe(WAV))


def test_opt_in_cloud_sends_only_valid_clip_and_falls_back():
    requests = []
    local_transcripts = []

    class Local:
        async def transcribe(self, wav):
            local_transcripts.append(wav)
            return "локально"

        async def synthesize(self, text):
            assert text == "Ответ"
            return WAV

    async def remote(request):
        requests.append(request)
        assert request.url == "https://speech.test/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer test-cloud-key"
        content = await request.aread()
        assert b'name="model"' in content and b"test-transcriber" in content
        assert b'name="language"' in content and b"\r\nru\r\n" in content
        assert b"audio/wav" in content and WAV in content
        if len(requests) == 1:
            return httpx.Response(200, json={"text": " облако "})
        return httpx.Response(429)

    adapter = OpenAISpeech(
        Local(),
        base_url="https://speech.test/v1",
        api_key="test-cloud-key",
        model="test-transcriber",
        transport=httpx.MockTransport(remote),
    )

    async def verify():
        with pytest.raises(InvalidWave):
            await adapter.transcribe(b"invalid")
        assert requests == []
        assert await adapter.transcribe(WAV) == "облако"
        assert local_transcripts == []
        assert await adapter.transcribe(WAV) == "локально"
        assert await adapter.synthesize("Ответ") == WAV
        assert len(requests) == 2 and local_transcripts == [WAV]
        assert "test-cloud-key" not in repr(adapter)

    asyncio.run(verify())
