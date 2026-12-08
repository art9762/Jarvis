from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError

from .core import Task
from .meeting import MeetingService
from .meeting_models import (
    MAX_UTTERANCE_CHARS,
    DraftInput,
    GuidanceInput,
    GuidanceView,
    MeetingInferenceError,
    MeetingInput,
    MeetingInvalid,
    MeetingTurnInput,
    MeetingTurnView,
    MeetingUnavailable,
    MeetingView,
    ParticipantView,
    PlanInput,
    PlanView,
    RevisionInput,
    SpeakerInput,
)
from .speech_wav import MAX_INPUT_SECONDS, max_wav_bytes

_WAV_BODY = {
    "schema": {
        "type": "string",
        "format": "binary",
        "description": "One utterance in mono PCM WAV, 16 kHz, 16 bit, up to 30 seconds",
    }
}


class MeetingRoute(APIRoute):
    def get_route_handler(self) -> Callable:
        handle = super().get_route_handler()

        async def dispatch(request: Request) -> Response:
            try:
                return await handle(request)
            except MeetingInvalid as error:
                raise HTTPException(422, str(error)) from error
            except MeetingUnavailable as error:
                raise HTTPException(503, str(error)) from error
            except MeetingInferenceError as error:
                raise HTTPException(502, str(error)) from error

        return dispatch


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


async def _read_limited(request: Request, limit: int) -> bytes:
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > limit:
            raise HTTPException(413, "Meeting payload exceeds the allowed size.")
        content.extend(chunk)
    return bytes(content)


def meeting_router(service: MeetingService, device_identity: Callable[..., str]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/meetings", tags=["meetings"], route_class=MeetingRoute)
    device = Annotated[str, Depends(device_identity)]

    @router.post("", status_code=201)
    def create(body: MeetingInput, device_id: device) -> MeetingView:
        return service.create(device_id, body)

    @router.get("/{meeting_id}")
    def view(meeting_id: str, device_id: device) -> MeetingView:
        return service.view(device_id, meeting_id)

    @router.get("/{meeting_id}/turns")
    def turns(
        meeting_id: str, device_id: device, limit: Annotated[int, Query(ge=1, le=500)] = 120
    ) -> list[MeetingTurnView]:
        return service.turns(device_id, meeting_id, limit=limit)

    @router.post(
        "/{meeting_id}/turns",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": MeetingTurnInput.model_json_schema()},
                    "audio/wav": _WAV_BODY,
                },
            }
        },
    )
    async def submit_turn(
        meeting_id: str,
        request: Request,
        device_id: device,
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=256)] = None,
        x_participant_id: Annotated[str | None, Header(min_length=1, max_length=128)] = None,
    ) -> MeetingTurnView:
        media = _content_type(request)
        if media == "audio/wav":
            content = await _read_limited(request, max_wav_bytes(MAX_INPUT_SECONDS))
            return await service.submit_turn(
                device_id, meeting_id, content, x_participant_id, idempotency_key
            )
        if media == "application/json":
            raw = await _read_limited(request, MAX_UTTERANCE_CHARS * 12 + 1024)
            try:
                data = MeetingTurnInput.model_validate_json(raw)
            except ValidationError:
                raise HTTPException(422, "Expected a non-empty meeting utterance.") from None
            if x_participant_id and data.participant_id and x_participant_id != data.participant_id:
                raise HTTPException(422, "The participant ID is inconsistent.")
            return await service.submit_turn(
                device_id,
                meeting_id,
                data.text,
                data.participant_id or x_participant_id,
                idempotency_key,
            )
        raise HTTPException(415, "Use application/json or audio/wav.")

    @router.post(
        "/{meeting_id}/participants/{participant_id}/samples",
        status_code=201,
        openapi_extra={"requestBody": {"required": True, "content": {"audio/wav": _WAV_BODY}}},
    )
    async def enroll(
        meeting_id: str, participant_id: str, request: Request, device_id: device
    ) -> ParticipantView:
        if _content_type(request) != "audio/wav":
            raise HTTPException(415, "Use audio/wav.")
        content = await _read_limited(request, max_wav_bytes(MAX_INPUT_SECONDS))
        return await service.enroll(device_id, meeting_id, participant_id, content)

    @router.post("/{meeting_id}/turns/{turn_id}/assign")
    def assign(
        meeting_id: str, turn_id: str, body: SpeakerInput, device_id: device
    ) -> MeetingTurnView:
        return service.assign_speaker(device_id, meeting_id, turn_id, body.participant_id)

    @router.get("/{meeting_id}/plan")
    def plan(
        meeting_id: str, device_id: device, revision: Annotated[int | None, Query(ge=1)] = None
    ) -> PlanView:
        return service.plan(device_id, meeting_id, revision)

    @router.put("/{meeting_id}/plan")
    def edit(meeting_id: str, body: PlanInput, device_id: device) -> PlanView:
        return service.edit_plan(device_id, meeting_id, body.base_revision, body)

    @router.post("/{meeting_id}/plan/draft", status_code=201)
    async def draft(meeting_id: str, body: DraftInput, device_id: device) -> PlanView:
        return await service.draft(device_id, meeting_id, body.base_revision)

    @router.post("/{meeting_id}/guidance")
    async def guide(meeting_id: str, body: GuidanceInput, device_id: device) -> GuidanceView:
        return await service.guide(device_id, meeting_id, body.question)

    @router.post("/{meeting_id}/plan/confirm")
    def confirm(meeting_id: str, body: RevisionInput, device_id: device) -> PlanView:
        return service.confirm(device_id, meeting_id, body.revision)

    @router.post("/{meeting_id}/plan/items/{item_id}/launch", status_code=202)
    def launch(meeting_id: str, item_id: str, body: RevisionInput, device_id: device) -> Task:
        return service.launch(device_id, meeting_id, body.revision, item_id)

    return router
