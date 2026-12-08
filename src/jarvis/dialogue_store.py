import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .core import Conflict, NotFound
from .dialogue_models import (
    InputType,
    PendingTask,
    SessionState,
    SessionView,
    TurnClaim,
    TurnReply,
    TurnStatus,
    TurnView,
)

_MIGRATIONS = (
    (
        """
        CREATE TABLE dialogue_sessions (
            id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            project_id TEXT,
            created_at TEXT NOT NULL,
            thread_id TEXT,
            pending_project TEXT,
            pending_prompt TEXT
        )
        """,
        """
        CREATE TABLE dialogue_turns (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES dialogue_sessions(id),
            idempotency_key TEXT,
            request_digest BLOB NOT NULL,
            input_type TEXT NOT NULL,
            status TEXT NOT NULL,
            text TEXT,
            input_audio BLOB,
            reply TEXT,
            output_audio BLOB,
            task_id TEXT,
            cancel_target_id TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            claim_id TEXT,
            lease_until TEXT,
            UNIQUE (session_id, idempotency_key)
        )
        """,
        "CREATE INDEX dialogue_turns_session ON dialogue_turns(session_id, status)",
    ),
)


def _session_view(row: sqlite3.Row) -> SessionView:
    return SessionView(id=row["id"], project_id=row["project_id"], created_at=row["created_at"])


def _turn_view(row: sqlite3.Row) -> TurnView:
    return TurnView(
        id=row["id"],
        session_id=row["session_id"],
        status=row["status"],
        input_type=row["input_type"],
        text=row["text"],
        reply=row["reply"],
        task_id=row["task_id"],
        audio_available=bool(row["audio_available"]),
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


_TURN_COLUMNS = """
turn.id, turn.session_id, turn.status, turn.input_type, turn.text, turn.reply, turn.task_id,
turn.error, turn.created_at, turn.updated_at, turn.output_audio IS NOT NULL AS audio_available
"""


class SQLiteDialogueStore:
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
                """CREATE TABLE IF NOT EXISTS dialogue_schema (
                    id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL
                )"""
            )
            row = db.execute("SELECT version FROM dialogue_schema WHERE id = 1").fetchone()
            version = row[0] if row else 0
            if version > len(_MIGRATIONS):
                raise RuntimeError(f"Unsupported dialogue schema version: {version}")
            for number, migration in enumerate(_MIGRATIONS[version:], start=version + 1):
                for statement in migration:
                    db.execute(statement)
                db.execute(
                    """INSERT INTO dialogue_schema VALUES (1, ?)
                       ON CONFLICT(id) DO UPDATE SET version = excluded.version""",
                    (number,),
                )

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def create_session(self, device_id: str, project_id: str | None) -> SessionView:
        session = SessionView(id=str(uuid4()), project_id=project_id, created_at=datetime.now(UTC))
        with self._transaction() as db:
            db.execute(
                """INSERT INTO dialogue_sessions(id, device_id, project_id, created_at)
                   VALUES (?, ?, ?, ?)""",
                (session.id, device_id, project_id, session.created_at.isoformat()),
            )
        return session

    def create_turn(
        self, device_id: str, session_id: str, content: str | bytes, key: str | None
    ) -> TurnView:
        text = content if isinstance(content, str) else None
        audio = content if isinstance(content, bytes) else None
        kind = InputType.TEXT if text is not None else InputType.AUDIO
        payload = content.encode() if isinstance(content, str) else content
        digest = sha256(kind.encode() + b"\0" + payload).digest()
        with self._transaction() as db:
            session = db.execute(
                "SELECT 1 FROM dialogue_sessions WHERE id = ? AND device_id = ?",
                (session_id, device_id),
            ).fetchone()
            if session is None:
                raise NotFound("Dialogue session not found.")
            if key is not None:
                existing = db.execute(
                    f"""SELECT {_TURN_COLUMNS}, request_digest FROM dialogue_turns AS turn
                        WHERE session_id = ? AND idempotency_key = ?""",
                    (session_id, key),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != digest:
                        raise Conflict("Idempotency key already used with a different turn.")
                    return _turn_view(existing)
            now = datetime.now(UTC)
            turn_id = str(uuid4())
            db.execute(
                """INSERT INTO dialogue_turns (
                    id, session_id, idempotency_key, request_digest, input_type, status,
                    text, input_audio, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)""",
                (
                    turn_id,
                    session_id,
                    key,
                    digest,
                    kind,
                    text,
                    audio,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            return TurnView(
                id=turn_id,
                session_id=session_id,
                status=TurnStatus.QUEUED,
                input_type=kind,
                text=text,
                reply=None,
                task_id=None,
                audio_available=False,
                error=None,
                created_at=now,
                updated_at=now,
            )

    def get_turn(self, device_id: str, turn_id: str) -> TurnView:
        with self._transaction(write=False) as db:
            row = db.execute(
                f"""SELECT {_TURN_COLUMNS} FROM dialogue_turns AS turn
                    JOIN dialogue_sessions AS session ON turn.session_id = session.id
                    WHERE turn.id = ? AND session.device_id = ?""",
                (turn_id, device_id),
            ).fetchone()
            if row is None:
                raise NotFound("Dialogue turn not found.")
            return _turn_view(row)

    def get_audio(self, device_id: str, turn_id: str) -> bytes:
        with self._transaction(write=False) as db:
            row = db.execute(
                """SELECT turn.status, turn.output_audio FROM dialogue_turns AS turn
                   JOIN dialogue_sessions AS session ON turn.session_id = session.id
                   WHERE turn.id = ? AND session.device_id = ?""",
                (turn_id, device_id),
            ).fetchone()
            if row is None:
                raise NotFound("Dialogue turn not found.")
            if row["status"] in (TurnStatus.QUEUED, TurnStatus.PROCESSING):
                raise Conflict("Dialogue audio is not ready.")
            if row["output_audio"] is None:
                raise NotFound("Dialogue audio is unavailable.")
            return row["output_audio"]

    def claim(self, lease_seconds: float) -> TurnClaim | None:
        now = datetime.now(UTC)
        with self._transaction() as db:
            row = db.execute(
                f"""SELECT {_TURN_COLUMNS}, turn.input_audio, turn.cancel_target_id
                    FROM dialogue_turns AS turn
                    WHERE (turn.status = 'queued'
                           OR (turn.status = 'processing' AND turn.lease_until <= ?))
                      AND NOT EXISTS (
                        SELECT 1 FROM dialogue_turns AS earlier
                        WHERE earlier.session_id = turn.session_id AND earlier.rowid < turn.rowid
                          AND earlier.status IN ('queued', 'processing')
                      )
                    ORDER BY turn.rowid LIMIT 1""",
                (now.isoformat(),),
            ).fetchone()
            if row is None:
                return None
            claim_id = str(uuid4())
            lease_until = now + timedelta(seconds=lease_seconds)
            db.execute(
                """UPDATE dialogue_turns
                   SET status = 'processing', claim_id = ?, lease_until = ?, updated_at = ?
                   WHERE id = ?""",
                (claim_id, lease_until.isoformat(), now.isoformat(), row["id"]),
            )
            session = db.execute(
                "SELECT * FROM dialogue_sessions WHERE id = ?", (row["session_id"],)
            ).fetchone()
            pending = (
                PendingTask(session["pending_project"], session["pending_prompt"])
                if session["pending_prompt"] is not None
                else None
            )
            return TurnClaim(
                _turn_view(row).model_copy(
                    update={"status": TurnStatus.PROCESSING, "updated_at": now}
                ),
                SessionState(
                    _session_view(session), session["device_id"], session["thread_id"], pending
                ),
                claim_id,
                row["input_audio"],
                row["cancel_target_id"],
            )

    def save_transcript(self, claim: TurnClaim, text: str) -> bool:
        with self._transaction() as db:
            return (
                db.execute(
                    """UPDATE dialogue_turns SET text = ?, input_audio = NULL, updated_at = ?
                   WHERE id = ? AND claim_id = ?""",
                    (text, datetime.now(UTC).isoformat(), claim.turn.id, claim.claim_id),
                ).rowcount
                == 1
            )

    def save_cancel_target(self, claim: TurnClaim, task_id: str) -> bool:
        with self._transaction() as db:
            return (
                db.execute(
                    """UPDATE dialogue_turns SET cancel_target_id = ?
                   WHERE id = ? AND claim_id = ?""",
                    (task_id, claim.turn.id, claim.claim_id),
                ).rowcount
                == 1
            )

    def save_reply(self, claim: TurnClaim, reply: TurnReply) -> bool:
        with self._transaction() as db:
            written = db.execute(
                """UPDATE dialogue_turns SET reply = ?, task_id = ?, updated_at = ?
                   WHERE id = ? AND claim_id = ?""",
                (
                    reply.text,
                    reply.task_id,
                    datetime.now(UTC).isoformat(),
                    claim.turn.id,
                    claim.claim_id,
                ),
            ).rowcount
            if written != 1:
                return False
            db.execute(
                """UPDATE dialogue_sessions
                   SET thread_id = ?, pending_project = ?, pending_prompt = ?
                   WHERE id = ?""",
                (
                    reply.thread_id,
                    reply.pending.project_id if reply.pending else None,
                    reply.pending.prompt if reply.pending else None,
                    claim.session.view.id,
                ),
            )
            return True

    def finish(
        self,
        claim: TurnClaim,
        status: TurnStatus,
        *,
        audio: bytes | None = None,
        error: str | None = None,
    ) -> None:
        with self._transaction() as db:
            db.execute(
                """UPDATE dialogue_turns SET status = ?, output_audio = ?, input_audio = NULL,
                   error = ?, claim_id = NULL, lease_until = NULL, updated_at = ?
                   WHERE id = ? AND claim_id = ?""",
                (
                    status,
                    audio,
                    error,
                    datetime.now(UTC).isoformat(),
                    claim.turn.id,
                    claim.claim_id,
                ),
            )

    def release(self, claim: TurnClaim) -> None:
        with self._transaction() as db:
            db.execute(
                """UPDATE dialogue_turns SET status = 'queued', claim_id = NULL, lease_until = NULL,
                   updated_at = ? WHERE id = ? AND claim_id = ?""",
                (datetime.now(UTC).isoformat(), claim.turn.id, claim.claim_id),
            )
