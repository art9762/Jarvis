import asyncio
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx

from .config import WorkerConfig
from .core import PROTOCOL_VERSION, Assignment, Report, TaskStatus
from .runner import run_assignment

logger = logging.getLogger(__name__)


class Worker:
    """Reconcile one durable attempt before polling for new work."""

    def __init__(self, config: WorkerConfig, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        self.active: asyncio.Task[tuple[TaskStatus, Report]] | None = None
        self.cancel = asyncio.Event()
        self.attempt_id: str | None = None
        self.claim_id: str | None = None
        self.outcome: tuple[TaskStatus, Report] | None = None

        config.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(config.journal, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with closing(sqlite3.connect(config.journal)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS slot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    attempt_id TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    status TEXT,
                    report TEXT
                )"""
            )
            row = db.execute("SELECT attempt_id, claim_id, status, report FROM slot").fetchone()
        if row is not None:
            self.attempt_id, self.claim_id, status, report = row
            if status is None:
                self._record_result(
                    TaskStatus.INTERRUPTED,
                    Report(
                        summary="Worker restarted before saving a result. Inspect the worktree."
                    ),
                )
            else:
                self.outcome = TaskStatus(status), Report.model_validate_json(report)

    async def _post(self, path: str, **data: object) -> httpx.Response:
        response = await self.client.post(
            f"/worker/v1/{path}", json={"protocol_version": PROTOCOL_VERSION, **data}
        )
        response.raise_for_status()
        return response

    def _record_attempt(self, attempt_id: str) -> None:
        claim_id = str(uuid4())
        with closing(sqlite3.connect(self.config.journal)) as db, db:
            db.execute(
                "INSERT INTO slot(id, attempt_id, claim_id) VALUES (1, ?, ?)",
                (attempt_id, claim_id),
            )
        self.attempt_id = attempt_id
        self.claim_id = claim_id

    def _record_result(self, status: TaskStatus, report: Report) -> None:
        with closing(sqlite3.connect(self.config.journal)) as db, db:
            db.execute(
                "UPDATE slot SET status = ?, report = ? WHERE attempt_id = ?",
                (status.value, report.model_dump_json(), self.attempt_id),
            )
        self.outcome = status, report

    async def _publish_result(self) -> None:
        if self.outcome is None:
            return
        status, report = self.outcome
        await self._post(
            f"attempts/{self.attempt_id}/finish",
            claim_id=self.claim_id,
            status=status.value,
            report=report.model_dump(mode="json"),
        )
        with closing(sqlite3.connect(self.config.journal)) as db, db:
            db.execute("DELETE FROM slot WHERE attempt_id = ?", (self.attempt_id,))
        self.attempt_id = None
        self.claim_id = None
        self.outcome = None

    async def _collect_result(self, *, shutting_down: bool = False) -> None:
        assert self.active is not None
        try:
            status, report = await self.active
        except Exception as error:
            logger.error("Runner ended with %s", type(error).__name__)
            status = TaskStatus.INTERRUPTED
            report = Report(summary="Worker could not confirm the runner result.")
        if shutting_down and status is TaskStatus.CANCELLED:
            status = TaskStatus.INTERRUPTED
            report = report.model_copy(update={"summary": "Worker shut down during execution."})
        self._record_result(status, report)
        self.active = None

    async def step(self) -> None:
        if self.active is not None and self.active.done():
            await self._collect_result()
        await self._publish_result()

        response = await self._post("poll")
        if response.json() is None:
            return
        assignment = Assignment.model_validate_json(response.content)

        if self.active is not None:
            if assignment.attempt_id != self.attempt_id:
                raise RuntimeError("Coordinator changed the active attempt")
            if assignment.cancel_requested:
                self.cancel.set()
            return

        if self.attempt_id is None:
            if assignment.started:
                raise RuntimeError("The running attempt belongs to another worker journal")
            self._record_attempt(assignment.attempt_id)
        elif assignment.attempt_id != self.attempt_id:
            raise RuntimeError("Coordinator changed the recorded attempt")

        project = self.config.projects.get(assignment.project_id)
        if project is not None and not assignment.cancel_requested:
            response = await self._post(
                f"attempts/{assignment.attempt_id}/start", claim_id=self.claim_id
            )
            assignment = Assignment.model_validate_json(response.content)

        if assignment.cancel_requested and not assignment.project_unavailable:
            self._record_result(TaskStatus.CANCELLED, Report(summary="Cancelled before launch."))
        elif assignment.project_unavailable or project is None:
            self._record_result(
                TaskStatus.INTERRUPTED,
                Report(summary="The project is no longer configured for this worker."),
            )
        else:
            self.cancel = asyncio.Event()
            self.active = asyncio.create_task(
                run_assignment(assignment, project, self.config, self.cancel)
            )
        await self._publish_result()

    async def close(self) -> None:
        if self.active is not None:
            owner_cancelled = self.cancel.is_set()
            self.cancel.set()
            await self._collect_result(shutting_down=not owner_cancelled)
        await self._publish_result()


def worker_lock_path(journal: Path) -> Path:
    return journal.with_name(f"{journal.name}.lock")
