from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel


class TurnStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class InputType(StrEnum):
    TEXT = "text"
    AUDIO = "audio"


class SessionView(BaseModel):
    id: str
    project_id: str | None
    created_at: datetime


class TurnView(BaseModel):
    id: str
    session_id: str
    status: TurnStatus
    input_type: InputType
    text: str | None
    reply: str | None
    task_id: str | None
    audio_available: bool
    error: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class DialogueReply:
    text: str
    thread_id: str | None = None


class DialogueBackend(Protocol):
    async def reply(self, text: str, thread_id: str | None) -> DialogueReply: ...


class Speech(Protocol):
    async def transcribe(self, wav: bytes) -> str: ...

    async def synthesize(self, text: str) -> bytes: ...


@dataclass(frozen=True)
class PendingTask:
    project_id: str | None
    prompt: str


@dataclass(frozen=True)
class SessionState:
    view: SessionView
    device_id: str
    thread_id: str | None
    pending: PendingTask | None


@dataclass(frozen=True)
class TurnClaim:
    turn: TurnView
    session: SessionState
    claim_id: str
    input_audio: bytes | None
    cancel_target_id: str | None


@dataclass(frozen=True)
class TurnReply:
    text: str
    thread_id: str | None
    pending: PendingTask | None
    task_id: str | None = None


class DialogueStore(Protocol):
    def create_session(self, device_id: str, project_id: str | None) -> SessionView: ...

    def create_turn(
        self, device_id: str, session_id: str, content: str | bytes, key: str | None
    ) -> TurnView: ...

    def get_turn(self, device_id: str, turn_id: str) -> TurnView: ...

    def get_audio(self, device_id: str, turn_id: str) -> bytes: ...

    def claim(self, lease_seconds: float) -> TurnClaim | None: ...

    def save_transcript(self, claim: TurnClaim, text: str) -> bool: ...

    def save_cancel_target(self, claim: TurnClaim, task_id: str) -> bool: ...

    def save_reply(self, claim: TurnClaim, reply: TurnReply) -> bool: ...

    def finish(
        self,
        claim: TurnClaim,
        status: TurnStatus,
        *,
        audio: bytes | None = None,
        error: str | None = None,
    ) -> None: ...

    def release(self, claim: TurnClaim) -> None: ...
