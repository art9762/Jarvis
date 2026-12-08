from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from .dialogue_models import InputType

MAX_UTTERANCE_CHARS = 8000


def nonblank(text: str) -> str:
    if not text.strip():
        raise ValueError("Text cannot be blank")
    return text.strip()


Name = Annotated[str, Field(min_length=1, max_length=80), AfterValidator(nonblank)]
Identifier = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(nonblank)]
Utterance = Annotated[
    str, Field(min_length=1, max_length=MAX_UTTERANCE_CHARS), AfterValidator(nonblank)
]


class MeetingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participants: list[Name] = Field(min_length=1, max_length=3)


class ParticipantView(BaseModel):
    id: str
    name: str
    samples: int


class MeetingView(BaseModel):
    id: str
    participants: list[ParticipantView]
    plan_revision: int
    created_at: datetime


class SpeakerSource(StrEnum):
    MANUAL = "manual"
    MATCHED = "matched"
    UNASSIGNED = "unassigned"


class MeetingTurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Utterance
    participant_id: Identifier | None = None


class SpeakerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participant_id: Identifier


class MeetingTurnView(BaseModel):
    id: str
    participant_id: str | None
    speaker_source: SpeakerSource
    text: str
    input_type: InputType
    created_at: datetime


class ItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: Identifier
    participant_id: Identifier
    prompt: Utterance


class PlanContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(default="", max_length=4000)
    items: list[ItemInput] = Field(min_length=1, max_length=20)


class PlanInput(PlanContent):
    base_revision: int = Field(ge=0, strict=True)


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=0, strict=True)


class RevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class PlanItem(ItemInput):
    id: str
    task_id: str | None = None


class PlanView(BaseModel):
    revision: int
    summary: str
    items: list[PlanItem]
    confirmed_at: datetime | None


class GuidanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: Utterance


class GuidanceView(BaseModel):
    reply: str


class MeetingInvalid(ValueError):
    pass


class MeetingUnavailable(RuntimeError):
    pass


class MeetingInferenceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Centroid:
    participant_id: str
    vector: tuple[float, ...]


@dataclass(frozen=True)
class RecognizedTurn:
    text: str
    input_type: InputType
    participant_id: str | None
    source: SpeakerSource
    embedding: tuple[float, ...] | None = None


class MeetingStore(Protocol):
    def create(self, device_id: str, names: list[str]) -> MeetingView: ...

    def view(self, device_id: str, meeting_id: str) -> MeetingView: ...

    def turns(
        self, device_id: str, meeting_id: str, *, limit: int = 120
    ) -> list[MeetingTurnView]: ...

    def centroids(self, device_id: str, meeting_id: str) -> list[Centroid]: ...

    def replay_turn(
        self, device_id: str, meeting_id: str, key: str | None, digest: str
    ) -> MeetingTurnView | None: ...

    def save_turn(
        self, device_id: str, meeting_id: str, key: str | None, digest: str, turn: RecognizedTurn
    ) -> MeetingTurnView: ...

    def enroll(
        self,
        device_id: str,
        meeting_id: str,
        participant_id: str,
        digest: str,
        embedding: tuple[float, ...],
    ) -> ParticipantView: ...

    def assign_speaker(
        self, device_id: str, meeting_id: str, turn_id: str, participant_id: str
    ) -> MeetingTurnView: ...

    def save_plan(
        self, device_id: str, meeting_id: str, base_revision: int, content: PlanContent
    ) -> PlanView: ...

    def plan(self, device_id: str, meeting_id: str, revision: int | None) -> PlanView: ...

    def confirm(
        self, device_id: str, meeting_id: str, revision: int, projects: frozenset[str]
    ) -> PlanView: ...

    def reserve_launch(
        self,
        device_id: str,
        meeting_id: str,
        revision: int,
        item_id: str,
        projects: frozenset[str],
    ) -> PlanItem: ...

    def record_launch(self, meeting_id: str, revision: int, item_id: str, task_id: str) -> None: ...
