import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .core import (
    ACTIVE_ATTEMPT_STATUSES,
    AttemptState,
    NotificationKind,
    Report,
    Task,
    TaskNotification,
    TaskStatus,
)

_ACTIVE_STATUS_SQL = ", ".join(f"'{status.value}'" for status in ACTIVE_ATTEMPT_STATUSES)
_MIGRATIONS = (
    (
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            idempotency_key TEXT,
            project_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            status TEXT NOT NULL,
            worker_id TEXT,
            attempt_id TEXT UNIQUE,
            claim_id TEXT,
            started INTEGER NOT NULL DEFAULT 0 CHECK (
                started IN (0, 1) AND (started = 0 OR claim_id IS NOT NULL)
            ),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            report TEXT,
            UNIQUE (device_id, idempotency_key)
        )
        """,
        f"""
        CREATE UNIQUE INDEX tasks_active_worker
        ON tasks (worker_id) WHERE status IN ({_ACTIVE_STATUS_SQL})
        """,
        "CREATE INDEX tasks_queue ON tasks (status, created_at, id)",
        """
        CREATE TABLE worker_heartbeats (
            worker_id TEXT PRIMARY KEY,
            seen_at TEXT NOT NULL
        )
        """,
    ),
    (
        """
        CREATE TABLE task_notifications (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            kind TEXT NOT NULL,
            due_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_id TEXT,
            lease_until TEXT,
            delivered_at TEXT,
            last_error TEXT
        )
        """,
        """
        CREATE INDEX task_notifications_due ON task_notifications (due_at, id)
        WHERE delivered_at IS NULL
        """,
        """
        CREATE TABLE notification_delivery_pause (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            until_at TEXT NOT NULL
        )
        """,
    ),
)


@dataclass(frozen=True)
class NotificationClaim:
    event: TaskNotification
    lease_id: str
    attempts: int


def _backup_before_migration(path: Path, target_version: int) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f"{path.name}.pre-v{target_version}.", suffix=".partial", dir=path.parent
    )
    os.close(descriptor)
    backup = Path(temporary)
    try:
        # The migration's separate BEGIN IMMEDIATE connection excludes concurrent writers.
        # A read-only connection can copy the committed snapshot without waiting on itself.
        with (
            closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(backup)) as destination,
        ):
            source.backup(destination)
        backup.rename(backup.with_suffix(".sqlite3"))
    finally:
        backup.unlink(missing_ok=True)


class SQLiteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > len(_MIGRATIONS):
                raise RuntimeError(f"Unsupported Jarvis database schema version: {version}.")
            if 0 < version < len(_MIGRATIONS):
                _backup_before_migration(path, len(_MIGRATIONS))
            for number, migration in enumerate(_MIGRATIONS[version:], start=version + 1):
                for statement in migration:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {number}")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator["SQLiteTransaction"]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield SQLiteTransaction(connection)


def _task(row: sqlite3.Row) -> Task:
    report = row["report"]
    return Task(
        id=row["id"],
        project_id=row["project_id"],
        prompt=row["prompt"],
        status=TaskStatus(row["status"]),
        worker_id=row["worker_id"],
        attempt_id=row["attempt_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        report=Report.model_validate_json(report) if report is not None else None,
    )


def _attempt(row: sqlite3.Row | None) -> AttemptState | None:
    if row is None:
        return None
    return AttemptState(task=_task(row), started=bool(row["started"]), claim_id=row["claim_id"])


class SQLiteTransaction:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def get_task(self, task_id: str) -> Task | None:
        row = self.connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task(row) if row is not None else None

    def list_tasks(self, projects: frozenset[str]) -> list[Task]:
        if not projects:
            return []
        placeholders = ", ".join("?" for _ in projects)
        rows = self.connection.execute(
            f"SELECT * FROM tasks WHERE project_id IN ({placeholders}) ORDER BY created_at, id",
            tuple(projects),
        )
        return [_task(row) for row in rows]

    def get_by_key(self, device_id: str, key: str) -> Task | None:
        row = self.connection.execute(
            "SELECT * FROM tasks WHERE device_id = ? AND idempotency_key = ?", (device_id, key)
        ).fetchone()
        return _task(row) if row is not None else None

    def insert_task(self, task: Task, device_id: str, key: str | None) -> None:
        self.connection.execute(
            """
            INSERT INTO tasks (
                id, device_id, idempotency_key, project_id, prompt, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                device_id,
                key,
                task.project_id,
                task.prompt,
                task.status.value,
                task.created_at.isoformat(),
                task.updated_at.isoformat(),
            ),
        )

    def update_task(self, task: Task, *, claim_id: str | None = None) -> None:
        self.connection.execute(
            """
            UPDATE tasks
            SET status = ?, worker_id = ?, attempt_id = ?, updated_at = ?, report = ?,
                claim_id = COALESCE(claim_id, ?)
            WHERE id = ?
            """,
            (
                task.status.value,
                task.worker_id,
                task.attempt_id,
                task.updated_at.isoformat(),
                task.report.model_dump_json() if task.report is not None else None,
                claim_id,
                task.id,
            ),
        )

    def queued_tasks(self) -> Iterator[Task]:
        rows = self.connection.execute(
            "SELECT * FROM tasks WHERE status = ? ORDER BY created_at, id",
            (TaskStatus.QUEUED.value,),
        )
        return (_task(row) for row in rows.fetchall())

    def record_heartbeat(self, worker_id: str, at: datetime) -> None:
        self.connection.execute(
            """
            INSERT INTO worker_heartbeats (worker_id, seen_at) VALUES (?, ?)
            ON CONFLICT (worker_id) DO UPDATE SET seen_at = excluded.seen_at
            """,
            (worker_id, at.isoformat()),
        )

    def free_workers(self, since: datetime, at: datetime) -> Iterator[str]:
        rows = self.connection.execute(
            f"""
            SELECT worker_id FROM worker_heartbeats AS heartbeat
            WHERE seen_at BETWEEN ? AND ?
              AND NOT EXISTS (
                  SELECT 1 FROM tasks
                  WHERE worker_id = heartbeat.worker_id AND status IN ({_ACTIVE_STATUS_SQL})
              )
            """,
            (since.isoformat(), at.isoformat()),
        )
        return (row["worker_id"] for row in rows)

    def current_attempt(self, worker_id: str) -> AttemptState | None:
        row = self.connection.execute(
            f"SELECT * FROM tasks WHERE worker_id = ? AND status IN ({_ACTIVE_STATUS_SQL})",
            (worker_id,),
        ).fetchone()
        return _attempt(row)

    def get_attempt(self, attempt_id: str) -> AttemptState | None:
        row = self.connection.execute(
            "SELECT * FROM tasks WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        return _attempt(row)

    def record_start(self, task: Task, claim_id: str) -> None:
        self.connection.execute(
            """
            UPDATE tasks SET status = ?, started = 1, claim_id = ?, updated_at = ? WHERE id = ?
            """,
            (task.status.value, claim_id, task.updated_at.isoformat(), task.id),
        )

    def enqueue_notification(self, event: TaskNotification, at: datetime) -> None:
        self.connection.execute(
            """
            INSERT INTO task_notifications (id, task_id, kind, due_at)
            VALUES (?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
            """,
            (event.id, event.task_id, event.kind.value, at.isoformat()),
        )

    def claim_notification(self, at: datetime, lease_for: timedelta) -> NotificationClaim | None:
        now = at.isoformat()
        row = self.connection.execute(
            """
            SELECT id, task_id, kind, attempts FROM task_notifications
            WHERE delivered_at IS NULL AND due_at <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM notification_delivery_pause WHERE until_at > ?
              )
              AND NOT EXISTS (
                  SELECT 1 FROM task_notifications WHERE delivered_at IS NULL AND lease_until > ?
              )
            ORDER BY due_at, id LIMIT 1
            """,
            (now, now, now),
        ).fetchone()
        if row is None:
            return None
        lease_id = str(uuid4())
        self.connection.execute(
            """
            UPDATE task_notifications
            SET lease_id = ?, lease_until = ?, attempts = attempts + 1
            WHERE id = ?
            """,
            (lease_id, (at + lease_for).isoformat(), row["id"]),
        )
        event = TaskNotification(row["id"], row["task_id"], NotificationKind(row["kind"]))
        return NotificationClaim(event, lease_id, row["attempts"] + 1)

    def finish_notification(
        self,
        claim: NotificationClaim,
        *,
        delivered_at: datetime | None = None,
        retry_at: datetime | None = None,
        last_error: str | None = None,
        pause_until: datetime | None = None,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE task_notifications
            SET lease_id = NULL, lease_until = NULL, delivered_at = ?, last_error = ?,
                due_at = COALESCE(?, due_at)
            WHERE id = ? AND lease_id = ?
            """,
            (
                delivered_at.isoformat() if delivered_at else None,
                last_error,
                retry_at.isoformat() if retry_at else None,
                claim.event.id,
                claim.lease_id,
            ),
        )
        if cursor.rowcount and pause_until is not None:
            self.connection.execute(
                """
                INSERT INTO notification_delivery_pause (singleton, until_at) VALUES (1, ?)
                ON CONFLICT(singleton) DO UPDATE SET until_at = MAX(until_at, excluded.until_at)
                """,
                (pause_until.isoformat(),),
            )
