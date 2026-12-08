from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool

from .dialogue import MAX_TEXT_LENGTH, DialogueService
from .dialogue_models import SessionView, TurnView
from .speech_wav import MAX_INPUT_SECONDS, InvalidWave, max_wav_bytes, validate_wav


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str | None = Field(default=None, min_length=1, max_length=128)


class TurnTextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)

    @field_validator("text")
    @classmethod
    def reject_blank_text(cls, text: str) -> str:
        if not text.strip():
            raise ValueError("Turn text is blank")
        return text


async def _read_limited(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Turn payload exceeds the allowed size")
        data.extend(chunk)
    return bytes(data)


async def _turn_content(request: Request, *, audio_enabled: bool) -> str | bytes:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/json":
        raw = await _read_limited(request, MAX_TEXT_LENGTH * 12 + 1024)
        try:
            return TurnTextInput.model_validate_json(raw).text
        except ValidationError as error:
            raise HTTPException(422, "Expected a JSON object with non-empty text") from error
    if media_type == "audio/wav":
        if not audio_enabled:
            raise HTTPException(503, "Speech recognition is unavailable")
        raw = await _read_limited(request, max_wav_bytes(MAX_INPUT_SECONDS))
        try:
            validate_wav(raw)
        except InvalidWave as error:
            raise HTTPException(422, str(error)) from error
        return raw
    raise HTTPException(415, "Use application/json or audio/wav")


def dialogue_router(service: DialogueService, device_identity: Callable[..., str]) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["dialogue"])

    @router.post("/sessions", status_code=201)
    def create_session(
        device_id: Annotated[str, Depends(device_identity)], data: SessionInput | None = None
    ) -> SessionView:
        return service.create_session(device_id, data.project_id if data is not None else None)

    @router.post(
        "/sessions/{session_id}/turns",
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": TurnTextInput.model_json_schema()},
                    "audio/wav": {
                        "schema": {
                            "type": "string",
                            "format": "binary",
                            "description": "Mono PCM WAV, 16 kHz, 16 bit, up to 30 seconds",
                        }
                    },
                },
            }
        },
    )
    async def submit_turn(
        session_id: str,
        request: Request,
        device_id: Annotated[str, Depends(device_identity)],
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=256)] = None,
    ) -> TurnView:
        content = await _turn_content(request, audio_enabled=service.speech is not None)
        return await run_in_threadpool(
            service.submit_turn, device_id, session_id, content, idempotency_key
        )

    @router.get("/turns/{turn_id}")
    def get_turn(turn_id: str, device_id: Annotated[str, Depends(device_identity)]) -> TurnView:
        return service.get_turn(device_id, turn_id)

    @router.get(
        "/turns/{turn_id}/audio",
        response_class=Response,
        responses={
            200: {"content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}}},
            409: {"description": "The turn is still queued or processing"},
            404: {"description": "The turn or audio response is unavailable"},
        },
    )
    def get_audio(turn_id: str, device_id: Annotated[str, Depends(device_identity)]) -> Response:
        return Response(
            service.get_audio(device_id, turn_id),
            media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    return router
