import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .core import Conflict, NotFound
from .meeting_models import (
    Centroid,
    MeetingInvalid,
    MeetingTurnView,
    MeetingView,
    ParticipantView,
    PlanContent,
    PlanItem,
    PlanView,
    RecognizedTurn,
    SpeakerSource,
)

_MIGRATIONS = (
    (
        """
        CREATE TABLE meetings (
            id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            plan_revision INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE meeting_participants (
            id TEXT PRIMARY KEY,
            meeting_id TEXT NOT NULL REFERENCES meetings(id),
            name TEXT NOT NULL,
            position INTEGER NOT NULL,
            samples INTEGER NOT NULL DEFAULT 0,
            centroid TEXT,
            UNIQUE (meeting_id, position)
        )
        """,
        """
        CREATE TABLE meeting_enrollments (
            participant_id TEXT NOT NULL REFERENCES meeting_participants(id),
            digest TEXT NOT NULL,
            PRIMARY KEY (participant_id, digest)
        )
        """,
        """
        CREATE TABLE meeting_turns (
            id TEXT PRIMARY KEY,
            meeting_id TEXT NOT NULL REFERENCES meetings(id),
            idempotency_key TEXT,
            digest TEXT NOT NULL,
            participant_id TEXT REFERENCES meeting_participants(id),
            speaker_source TEXT NOT NULL,
            input_type TEXT NOT NULL,
            text TEXT NOT NULL,
            embedding TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (meeting_id, idempotency_key)
        )
        """,
        "CREATE INDEX meeting_turns_meeting ON meeting_turns(meeting_id)",
        """
        CREATE TABLE meeting_plans (
            meeting_id TEXT NOT NULL REFERENCES meetings(id),
            revision INTEGER NOT NULL,
            summary TEXT NOT NULL,
            items TEXT NOT NULL,
            confirmed_at TEXT,
            PRIMARY KEY (meeting_id, revision)
        )
        """,
        """
        CREATE TABLE meeting_launches (
            meeting_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            item_id TEXT NOT NULL,
            task_id TEXT,
            PRIMARY KEY (meeting_id, revision, item_id),
            FOREIGN KEY (meeting_id, revision) REFERENCES meeting_plans(meeting_id, revision)
        )
        """,
    ),
)


def _owned(db: sqlite3.Connection, device_id: str, meeting_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM meetings WHERE id = ? AND device_id = ?", (meeting_id, device_id)
    ).fetchone()
    if row is None:
        raise NotFound("Meeting not found.")
    return row


def _participant(db: sqlite3.Connection, meeting_id: str, participant_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM meeting_participants WHERE meeting_id = ? AND id = ?",
        (meeting_id, participant_id),
    ).fetchone()
    if row is None:
        raise NotFound("Meeting participant not found.")
    return row


def _participant_view(row: sqlite3.Row) -> ParticipantView:
    return ParticipantView(id=row["id"], name=row["name"], samples=row["samples"])


def _turn_view(row: sqlite3.Row) -> MeetingTurnView:
    return MeetingTurnView(
        id=row["id"],
        participant_id=row["participant_id"],
        speaker_source=row["speaker_source"],
        input_type=row["input_type"],
        text=row["text"],
        created_at=row["created_at"],
    )


def _replay(db: sqlite3.Connection, meeting_id: str, key: str | None, digest: str):
    if key is None:
        return None
    row = db.execute(
        "SELECT * FROM meeting_turns WHERE meeting_id = ? AND idempotency_key = ?",
        (meeting_id, key),
    ).fetchone()
    if row is None:
        return None
    if row["digest"] != digest:
        raise Conflict("Idempotency key has already been used for another meeting turn.")
    return _turn_view(row)


def _learn(db: sqlite3.Connection, participant: sqlite3.Row, embedding: tuple[float, ...]) -> None:
    count = participant["samples"]
    if participant["centroid"] is None:
        mean = embedding
    else:
        old = json.loads(participant["centroid"])
        if len(old) != len(embedding):
            raise MeetingInvalid(
                "Speaker sample is incompatible with this meeting's embedding model."
            )
        mean = tuple(
            prior + (sample - prior) / (count + 1)
            for prior, sample in zip(old, embedding, strict=True)
        )
    db.execute(
        "UPDATE meeting_participants SET samples = ?, centroid = ? WHERE id = ?",
        (count + 1, json.dumps(mean, allow_nan=False), participant["id"]),
    )


def _plan_view(db: sqlite3.Connection, meeting_id: str, revision: int) -> PlanView:
    row = db.execute(
        "SELECT * FROM meeting_plans WHERE meeting_id = ? AND revision = ?", (meeting_id, revision)
    ).fetchone()
    if row is None:
        raise NotFound("Meeting plan not found.")
    tasks = dict(
        db.execute(
            "SELECT item_id, task_id FROM meeting_launches WHERE meeting_id = ? AND revision = ?",
            (meeting_id, revision),
        ).fetchall()
    )
    items = [PlanItem.model_validate(item) for item in json.loads(row["items"])]
    for item in items:
        item.task_id = tasks.get(item.id)
    return PlanView(
        revision=revision, summary=row["summary"], items=items, confirmed_at=row["confirmed_at"]
    )


class SQLiteMeetingStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with self._transaction() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS meeting_schema (
                    id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL
                )"""
            )
            row = db.execute("SELECT version FROM meeting_schema WHERE id = 1").fetchone()
            version = row[0] if row is not None else 0
            if version > len(_MIGRATIONS):
                raise RuntimeError(f"Unsupported meeting schema version: {version}")
            for number, migration in enumerate(_MIGRATIONS[version:], start=version + 1):
                for statement in migration:
                    db.execute(statement)
                db.execute(
                    """INSERT INTO meeting_schema VALUES (1, ?)
                       ON CONFLICT(id) DO UPDATE SET version = excluded.version""",
                    (number,),
                )

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def create(self, device_id: str, names: list[str]) -> MeetingView:
        meeting_id = str(uuid4())
        created = datetime.now(UTC)
        participants = [ParticipantView(id=str(uuid4()), name=name, samples=0) for name in names]
        with self._transaction() as db:
            db.execute(
                "INSERT INTO meetings(id, device_id, created_at) VALUES (?, ?, ?)",
                (meeting_id, device_id, created.isoformat()),
            )
            db.executemany(
                """INSERT INTO meeting_participants(id, meeting_id, name, position)
                   VALUES (?, ?, ?, ?)""",
                ((p.id, meeting_id, p.name, position) for position, p in enumerate(participants)),
            )
        return MeetingView(
            id=meeting_id, participants=participants, plan_revision=0, created_at=created
        )

    def view(self, device_id: str, meeting_id: str) -> MeetingView:
        with self._transaction(write=False) as db:
            meeting = _owned(db, device_id, meeting_id)
            rows = db.execute(
                "SELECT * FROM meeting_participants WHERE meeting_id = ? ORDER BY position",
                (meeting_id,),
            ).fetchall()
            return MeetingView(
                id=meeting_id,
                participants=[_participant_view(row) for row in rows],
                plan_revision=meeting["plan_revision"],
                created_at=meeting["created_at"],
            )

    def turns(self, device_id: str, meeting_id: str, *, limit: int = 120) -> list[MeetingTurnView]:
        with self._transaction(write=False) as db:
            _owned(db, device_id, meeting_id)
            rows = db.execute(
                """SELECT * FROM meeting_turns WHERE meeting_id = ?
                   ORDER BY rowid DESC LIMIT ?""",
                (meeting_id, limit),
            ).fetchall()
            return [_turn_view(row) for row in reversed(rows)]

    def centroids(self, device_id: str, meeting_id: str) -> list[Centroid]:
        with self._transaction(write=False) as db:
            _owned(db, device_id, meeting_id)
            rows = db.execute(
                """SELECT id, centroid FROM meeting_participants
                   WHERE meeting_id = ? AND centroid IS NOT NULL""",
                (meeting_id,),
            ).fetchall()
            return [Centroid(row["id"], tuple(json.loads(row["centroid"]))) for row in rows]

    def replay_turn(
        self, device_id: str, meeting_id: str, key: str | None, digest: str
    ) -> MeetingTurnView | None:
        with self._transaction(write=False) as db:
            _owned(db, device_id, meeting_id)
            return _replay(db, meeting_id, key, digest)

    def save_turn(
        self, device_id: str, meeting_id: str, key: str | None, digest: str, turn: RecognizedTurn
    ) -> MeetingTurnView:
        with self._transaction() as db:
            _owned(db, device_id, meeting_id)
            replay = _replay(db, meeting_id, key, digest)
            if replay is not None:
                return replay
            if turn.participant_id is not None:
                participant = _participant(db, meeting_id, turn.participant_id)
                if turn.embedding and turn.source == SpeakerSource.MANUAL:
                    _learn(db, participant, turn.embedding)
            turn_id = str(uuid4())
            created = datetime.now(UTC)
            db.execute(
                """INSERT INTO meeting_turns (
                    id, meeting_id, idempotency_key, digest, participant_id, speaker_source,
                    input_type, text, embedding, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    turn_id,
                    meeting_id,
                    key,
                    digest,
                    turn.participant_id,
                    turn.source,
                    turn.input_type,
                    turn.text,
                    json.dumps(turn.embedding)
                    if turn.embedding and turn.source != SpeakerSource.MANUAL
                    else None,
                    created.isoformat(),
                ),
            )
            return MeetingTurnView(
                id=turn_id,
                participant_id=turn.participant_id,
                speaker_source=turn.source,
                input_type=turn.input_type,
                text=turn.text,
                created_at=created,
            )

    def enroll(
        self,
        device_id: str,
        meeting_id: str,
        participant_id: str,
        digest: str,
        embedding: tuple[float, ...],
    ) -> ParticipantView:
        with self._transaction() as db:
            _owned(db, device_id, meeting_id)
            participant = _participant(db, meeting_id, participant_id)
            inserted = db.execute(
                "INSERT OR IGNORE INTO meeting_enrollments VALUES (?, ?)",
                (participant_id, digest),
            ).rowcount
            if inserted:
                _learn(db, participant, embedding)
                participant = _participant(db, meeting_id, participant_id)
            return _participant_view(participant)

    def assign_speaker(
        self, device_id: str, meeting_id: str, turn_id: str, participant_id: str
    ) -> MeetingTurnView:
        with self._transaction() as db:
            _owned(db, device_id, meeting_id)
            participant = _participant(db, meeting_id, participant_id)
            turn = db.execute(
                "SELECT * FROM meeting_turns WHERE meeting_id = ? AND id = ?",
                (meeting_id, turn_id),
            ).fetchone()
            if turn is None:
                raise NotFound("Meeting turn not found.")
            if turn["speaker_source"] == SpeakerSource.MANUAL:
                if turn["participant_id"] != participant_id:
                    raise Conflict("Speaker was already assigned manually.")
                return _turn_view(turn)
            if turn["embedding"] is not None:
                _learn(db, participant, tuple(json.loads(turn["embedding"])))
            db.execute(
                """UPDATE meeting_turns SET participant_id = ?, speaker_source = ?, embedding = NULL
                   WHERE id = ?""",
                (participant_id, SpeakerSource.MANUAL, turn_id),
            )
            return _turn_view(turn).model_copy(
                update={"participant_id": participant_id, "speaker_source": SpeakerSource.MANUAL}
            )

    def save_plan(
        self, device_id: str, meeting_id: str, base_revision: int, content: PlanContent
    ) -> PlanView:
        with self._transaction() as db:
            meeting = _owned(db, device_id, meeting_id)
            if meeting["plan_revision"] != base_revision:
                raise Conflict("Meeting plan changed. Load its latest revision first.")
            revision = base_revision + 1
            items = [PlanItem(id=str(uuid4()), **item.model_dump()) for item in content.items]
            payload = json.dumps([item.model_dump(exclude={"task_id"}) for item in items])
            db.execute(
                """INSERT INTO meeting_plans(meeting_id, revision, summary, items)
                   VALUES (?, ?, ?, ?)""",
                (meeting_id, revision, content.summary, payload),
            )
            db.execute("UPDATE meetings SET plan_revision = ? WHERE id = ?", (revision, meeting_id))
            return PlanView(
                revision=revision, summary=content.summary, items=items, confirmed_at=None
            )

    def plan(self, device_id: str, meeting_id: str, revision: int | None) -> PlanView:
        with self._transaction(write=False) as db:
            row = _owned(db, device_id, meeting_id)
            return _plan_view(
                db, meeting_id, revision if revision is not None else row["plan_revision"]
            )

    def confirm(
        self, device_id: str, meeting_id: str, revision: int, projects: frozenset[str]
    ) -> PlanView:
        with self._transaction() as db:
            meeting = _owned(db, device_id, meeting_id)
            if meeting["plan_revision"] != revision:
                raise Conflict("Only the latest plan revision can be confirmed.")
            plan = _plan_view(db, meeting_id, revision)
            if any(item.project_id not in projects for item in plan.items):
                raise NotFound("A plan project is no longer accessible.")
            if plan.confirmed_at is None:
                pending = db.execute(
                    """SELECT 1 FROM meeting_turns
                       WHERE meeting_id = ? AND participant_id IS NULL LIMIT 1""",
                    (meeting_id,),
                ).fetchone()
                if pending is not None:
                    raise Conflict("Assign unresolved speakers before confirming the meeting plan.")
                now = datetime.now(UTC)
                db.execute(
                    """UPDATE meeting_plans SET confirmed_at = ?
                       WHERE meeting_id = ? AND revision = ?""",
                    (now.isoformat(), meeting_id, revision),
                )
                return plan.model_copy(update={"confirmed_at": now})
            return plan

    def reserve_launch(
        self,
        device_id: str,
        meeting_id: str,
        revision: int,
        item_id: str,
        projects: frozenset[str],
    ) -> PlanItem:
        with self._transaction() as db:
            meeting = _owned(db, device_id, meeting_id)
            plan = _plan_view(db, meeting_id, revision)
            item = next((item for item in plan.items if item.id == item_id), None)
            if item is None or item.project_id not in projects:
                raise NotFound("Meeting plan item not found.")
            existing = db.execute(
                """SELECT 1 FROM meeting_launches
                   WHERE meeting_id = ? AND revision = ? AND item_id = ?""",
                (meeting_id, revision, item_id),
            ).fetchone()
            if existing is None:
                if meeting["plan_revision"] != revision or plan.confirmed_at is None:
                    raise Conflict("Confirm the latest meeting plan before launching an item.")
                db.execute(
                    "INSERT INTO meeting_launches(meeting_id, revision, item_id) VALUES (?, ?, ?)",
                    (meeting_id, revision, item_id),
                )
            return item

    def record_launch(self, meeting_id: str, revision: int, item_id: str, task_id: str) -> None:
        with self._transaction() as db:
            updated = db.execute(
                """UPDATE meeting_launches SET task_id = ?
                   WHERE meeting_id = ? AND revision = ? AND item_id = ?
                     AND (task_id IS NULL OR task_id = ?)""",
                (task_id, meeting_id, revision, item_id, task_id),
            ).rowcount
            if updated != 1:
                raise Conflict("Meeting launch did not match its reserved task.")
