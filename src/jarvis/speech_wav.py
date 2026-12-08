import io
import struct
import wave

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
MAX_INPUT_SECONDS = 30
MAX_OUTPUT_SECONDS = 120


class InvalidWave(ValueError):
    """The payload is outside the voice API's PCM WAV format."""


def max_wav_bytes(seconds: int) -> int:
    return seconds * SAMPLE_RATE * SAMPLE_WIDTH + 4096


def validate_wav(content: bytes, *, max_seconds: int = MAX_INPUT_SECONDS) -> None:
    if not 44 <= len(content) <= max_wav_bytes(max_seconds):
        raise InvalidWave("WAV file size is outside the allowed range")
    if content[:4] != b"RIFF" or struct.unpack_from("<I", content, 4)[0] != len(content) - 8:
        raise InvalidWave("The WAV container is truncated or malformed")
    try:
        with wave.open(io.BytesIO(content), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (
                1,
                SAMPLE_WIDTH,
                SAMPLE_RATE,
            ):
                raise InvalidWave("Expected mono PCM WAV at 16 kHz and 16 bits")
            frames = audio.getnframes()
            if not 1 <= frames <= max_seconds * SAMPLE_RATE:
                raise InvalidWave(f"Expected audio longer than 0 and at most {max_seconds} seconds")
            if len(audio.readframes(frames + 1)) != frames * SAMPLE_WIDTH:
                raise InvalidWave("WAV data has incomplete samples")
    except (EOFError, wave.Error) as error:
        raise InvalidWave("Expected an uncompressed PCM WAV file") from error


def encode_wav(samples: bytes) -> bytes:
    if not samples or len(samples) % SAMPLE_WIDTH:
        raise InvalidWave("Expected complete PCM samples")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, SAMPLE_WIDTH, SAMPLE_RATE, 0, "NONE", "not compressed"))
        audio.writeframes(samples)
    return buffer.getvalue()
