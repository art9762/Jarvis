from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

PROTOCOL_VERSION = 1


class TaskStatus(StrEnum):
    QUEUED = "queued"
    ASSIGNED = "assigned"
    RUNNING = "running"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATUSES = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED}
)
ACTIVE_ATTEMPT_STATUSES = (
    TaskStatus.ASSIGNED,
    TaskStatus.RUNNING,
    TaskStatus.CANCEL_REQUESTED,
)


class NotificationKind(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    DECISION_REQUIRED = "decision_required"


@dataclass(frozen=True)
class TaskNotification:
    id: str
    task_id: str
    kind: NotificationKind


class CheckResult(BaseModel):
    command: list[str]
    exit_code: int | None
    output: str


class Report(BaseModel):
    summary: str
    branch: str | None = None
    worktree: str | None = None
    codex_thread_id: str | None = None
    codex_turn_id: str | None = None
    git_status: str | None = None
    engine: str | None = None
    agent_session_id: str | None = None
    checks: list[CheckResult] = Field(default_factory=list)


class Assignment(BaseModel):
    attempt_id: str
    task_id: str
    project_id: str
    prompt: str
    cancel_requested: bool
    started: bool
    project_unavailable: bool = False


class Task(BaseModel):
    id: str
    project_id: str
    prompt: str
    status: TaskStatus
    worker_id: str | None = None
    attempt_id: str | None = None
    created_at: datetime
    updated_at: datetime
    report: Report | None = None


@dataclass(frozen=True)
class WorkerSpec:
    projects: frozenset[str]
    rating: int


@dataclass(frozen=True)
class AttemptState:
    task: Task
    started: bool
    claim_id: str | None


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class TaskTransaction(Protocol):
    def get_task(self, task_id: str) -> Task | None: ...
    def list_tasks(self, projects: frozenset[str]) -> list[Task]: ...
    def get_by_key(self, device_id: str, key: str) -> Task | None: ...
    def insert_task(self, task: Task, device_id: str, key: str | None) -> None: ...
    def update_task(self, task: Task, *, claim_id: str | None = None) -> None: ...
    def queued_tasks(self) -> Iterable[Task]: ...
    def record_heartbeat(self, worker_id: str, at: datetime) -> None: ...
    def free_workers(self, since: datetime, at: datetime) -> Iterable[str]: ...
    def current_attempt(self, worker_id: str) -> AttemptState | None: ...
    def get_attempt(self, attempt_id: str) -> AttemptState | None: ...
    def record_start(self, task: Task, claim_id: str) -> None: ...
    def enqueue_notification(self, event: TaskNotification, at: datetime) -> None: ...


class TaskStore(Protocol):
    def transaction(self, *, write: bool = True) -> AbstractContextManager[TaskTransaction]: ...


def _assignment(task: Task, started: bool, projects: frozenset[str]) -> Assignment:
    assert task.attempt_id is not None
    cancel_requested = task.status == TaskStatus.CANCEL_REQUESTED
    project_removed = not started and task.project_id not in projects
    # Protocol v1 workers also honor cancel_requested when they lack the reason field.
    return Assignment(
        attempt_id=task.attempt_id,
        task_id=task.id,
        project_id=task.project_id,
        prompt="" if project_removed else task.prompt,
        cancel_requested=cancel_requested or project_removed,
        started=started,
        project_unavailable=project_removed and not cancel_requested,
    )


def _require_task(transaction: TaskTransaction, task_id: str, projects: frozenset[str]) -> Task:
    task = transaction.get_task(task_id)
    if task is None or task.project_id not in projects:
        raise NotFound("Task not found.")
    return task


def _require_attempt(
    transaction: TaskTransaction, worker_id: str, attempt_id: str, claim_id: str
) -> AttemptState:
    attempt = transaction.get_attempt(attempt_id)
    if attempt is None or attempt.task.worker_id != worker_id:
        raise NotFound("Attempt not found.")
    if attempt.claim_id is not None and attempt.claim_id != claim_id:
        raise Conflict("Attempt is claimed by a different worker process.")
    return attempt


def _removed_worker_outcome(started: bool) -> tuple[TaskStatus, Report]:
    # These reports also identify coordinator-closed attempts in existing databases.
    if started:
        return TaskStatus.INTERRUPTED, Report(
            summary="The worker was removed before confirming a result."
        )
    return TaskStatus.CANCELLED, Report(summary="The worker was removed before starting the task.")


class Queue:
    def __init__(
        self,
        store: TaskStore,
        workers: dict[str, WorkerSpec],
        *,
        heartbeat_ttl: float = 10.0,
        enqueue_notifications: bool = False,
    ) -> None:
        self.store = store
        self.workers = workers.copy()
        self.heartbeat_ttl = timedelta(seconds=heartbeat_ttl)
        self.enqueue_notifications = enqueue_notifications

    def create_task(
        self, device_id: str, project_id: str, prompt: str, idempotency_key: str | None
    ) -> Task:
        with self.store.transaction() as transaction:
            if idempotency_key is not None:
                existing = transaction.get_by_key(device_id, idempotency_key)
                if existing is not None:
                    if (existing.project_id, existing.prompt) != (project_id, prompt):
                        raise Conflict("Idempotency key already used with a different request.")
                    return existing
            now = datetime.now(UTC)
            task = Task(
                id=str(uuid4()),
                project_id=project_id,
                prompt=prompt,
                status=TaskStatus.QUEUED,
                created_at=now,
                updated_at=now,
            )
            transaction.insert_task(task, device_id, idempotency_key)
            return task

    def list_tasks(self, projects: frozenset[str]) -> list[Task]:
        with self.store.transaction(write=False) as transaction:
            return transaction.list_tasks(projects)

    def get_task(self, task_id: str, projects: frozenset[str]) -> Task:
        with self.store.transaction(write=False) as transaction:
            return _require_task(transaction, task_id, projects)

    def cancel_task(self, task_id: str, projects: frozenset[str]) -> Task:
        with self.store.transaction() as transaction:
            task = _require_task(transaction, task_id, projects)
            if task.status in TERMINAL_STATUSES:
                return task

            attempt = None
            if task.attempt_id is not None and task.worker_id not in self.workers:
                attempt = transaction.get_attempt(task.attempt_id)

            if attempt is not None:
                task.status, task.report = _removed_worker_outcome(attempt.started)
            elif task.status == TaskStatus.QUEUED:
                task.status = TaskStatus.CANCELLED
            elif task.status == TaskStatus.CANCEL_REQUESTED:
                return task
            else:
                task.status = TaskStatus.CANCEL_REQUESTED

            task.updated_at = datetime.now(UTC)
            transaction.update_task(task)
            if task.status in TERMINAL_STATUSES:
                self._notify_terminal(transaction, task)
            return task

    def request_decision(self, task_id: str, decision_id: str) -> None:
        """Record a decision request from a trusted caller, using its stable UUID."""
        if not self.enqueue_notifications:
            return
        decision = UUID(decision_id)
        with self.store.transaction() as transaction:
            if transaction.get_task(task_id) is None:
                raise NotFound("Task not found.")
            event = TaskNotification(
                id=f"task:{task_id}:decision:{decision}",
                task_id=task_id,
                kind=NotificationKind.DECISION_REQUIRED,
            )
            transaction.enqueue_notification(event, datetime.now(UTC))

    def _notify_terminal(self, transaction: TaskTransaction, task: Task) -> None:
        if self.enqueue_notifications:
            event = TaskNotification(
                id=f"task:{task.id}:terminal",
                task_id=task.id,
                kind=NotificationKind(task.status),
            )
            transaction.enqueue_notification(event, task.updated_at)

    def poll_worker(self, worker_id: str) -> Assignment | None:
        worker = self.workers.get(worker_id)
        if worker is None:
            raise NotFound("Worker not found.")
        with self.store.transaction() as transaction:
            now = datetime.now(UTC)
            transaction.record_heartbeat(worker_id, now)
            current = transaction.current_attempt(worker_id)
            if current is not None:
                return _assignment(current.task, current.started, worker.projects)

            available = sorted(
                (
                    candidate_id
                    for candidate_id in transaction.free_workers(now - self.heartbeat_ttl, now)
                    if candidate_id in self.workers
                ),
                key=lambda candidate_id: (-self.workers[candidate_id].rating, candidate_id),
            )
            for task in transaction.queued_tasks():
                candidate_id = next(
                    (
                        candidate
                        for candidate in available
                        if task.project_id in self.workers[candidate].projects
                    ),
                    None,
                )
                if candidate_id is None:
                    continue
                task.status = TaskStatus.ASSIGNED
                task.worker_id = candidate_id
                task.attempt_id = str(uuid4())
                task.updated_at = now
                transaction.update_task(task)
                available.remove(candidate_id)
                if candidate_id == worker_id:
                    return _assignment(task, False, worker.projects)
                if not available:
                    break
            return None

    def start_attempt(self, worker_id: str, attempt_id: str, claim_id: str) -> Assignment:
        with self.store.transaction() as transaction:
            attempt = _require_attempt(transaction, worker_id, attempt_id, claim_id)
            task = attempt.task
            if task.status in TERMINAL_STATUSES:
                raise Conflict("Attempt already finished.")
            assignment = _assignment(task, attempt.started, self.workers[worker_id].projects)
            if task.status == TaskStatus.ASSIGNED and not assignment.cancel_requested:
                task.status = TaskStatus.RUNNING
                task.updated_at = datetime.now(UTC)
                transaction.record_start(task, claim_id)
                assignment.started = True
            return assignment

    def finish_attempt(
        self, worker_id: str, attempt_id: str, claim_id: str, status: TaskStatus, report: Report
    ) -> Task:
        if status not in TERMINAL_STATUSES:
            raise Conflict("Worker result must have a terminal status.")
        with self.store.transaction() as transaction:
            attempt = _require_attempt(transaction, worker_id, attempt_id, claim_id)
            task = attempt.task
            if task.status in TERMINAL_STATUSES:
                stored = (task.status, task.report)
                if stored == (status, report) or stored == _removed_worker_outcome(attempt.started):
                    return task
                raise Conflict("Attempt already finished with a different result.")
            if not attempt.started and status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED):
                raise Conflict("Attempt has not started.")
            task.status = status
            task.report = report
            task.updated_at = datetime.now(UTC)
            transaction.update_task(task, claim_id=claim_id)
            self._notify_terminal(transaction, task)
            return task
