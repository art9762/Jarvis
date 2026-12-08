import asyncio
import io
import math
import sys
import threading
import wave
from array import array
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from .meeting_models import Centroid, MeetingInferenceError, MeetingUnavailable
from .speech_wav import SAMPLE_RATE, validate_wav


class SpeakerEmbedder(Protocol):
    async def embed(self, wav: bytes) -> Sequence[float]: ...


def unit_vector(vector: Sequence[float]) -> tuple[float, ...]:
    if not 1 <= len(vector) <= 2048:
        raise MeetingInferenceError("Speaker embedding has an unsupported dimension.")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm <= 0:
        raise MeetingInferenceError("Speaker embedding is invalid.")
    return tuple(float(value) / norm for value in vector)


def choose_speaker(
    vector: tuple[float, ...],
    centroids: list[Centroid],
    *,
    participant_count: int,
    min_similarity: float,
    min_margin: float,
) -> str | None:
    # Do not assign every voice to the first participant who enrolls.
    if len(centroids) != participant_count or any(
        len(centroid.vector) != len(vector) for centroid in centroids
    ):
        return None
    try:
        ranked = sorted(
            (
                (
                    sum(a * b for a, b in zip(vector, unit_vector(c.vector), strict=True)),
                    c.participant_id,
                )
                for c in centroids
            ),
            reverse=True,
        )
    except MeetingInferenceError:
        return None
    if not ranked or ranked[0][0] < min_similarity:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < min_margin:
        return None
    return ranked[0][1]


class SherpaSpeakerEmbedder:
    """Load a local speaker embedding model on first use."""

    def __init__(self, model_path: Path, num_threads: int = 1) -> None:
        self.model_path = model_path
        self.num_threads = num_threads
        self._extractor = None
        self._lock = threading.Lock()

    async def embed(self, wav: bytes) -> Sequence[float]:
        return await asyncio.to_thread(self._embed, wav)

    def _embed(self, wav: bytes) -> Sequence[float]:
        validate_wav(wav)
        try:
            import sherpa_onnx
        except ImportError as error:
            raise MeetingUnavailable(
                "Local speaker recognition packages are unavailable."
            ) from error

        with wave.open(io.BytesIO(wav), "rb") as audio:
            raw = audio.readframes(audio.getnframes())
        pcm = array("h")
        pcm.frombytes(raw)
        if sys.byteorder != "little":
            pcm.byteswap()
        samples = array("f", (sample / 32768.0 for sample in pcm))

        with self._lock:
            if self._extractor is None:
                if not self.model_path.is_file():
                    raise MeetingUnavailable("Local speaker embedding model is unavailable.")
                config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(self.model_path),
                    num_threads=self.num_threads,
                    debug=False,
                    provider="cpu",
                )
                if not config.validate():
                    raise MeetingUnavailable(
                        "Local speaker embedding model could not be configured."
                    )
                self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            stream = self._extractor.create_stream()
            stream.accept_waveform(sample_rate=SAMPLE_RATE, waveform=samples)
            stream.input_finished()
            if not self._extractor.is_ready(stream):
                raise MeetingInferenceError("A longer sample from one speaker is needed.")
            return self._extractor.compute(stream)
