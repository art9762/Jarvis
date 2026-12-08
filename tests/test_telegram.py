import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from jarvis import storage
from jarvis.core import NotificationKind, Queue, Report, TaskStatus, WorkerSpec
from jarvis.storage import SQLiteStore
from jarvis.telegram import MAX_REPLY_BYTES, TelegramNotifier

PROJECTS = frozenset({"demo"})
TOKEN = "1234:fake-token-for-mock"
CHAT_ID = 54321


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC) + timedelta(seconds=1)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


def queue(store: SQLiteStore, *, enabled: bool = True) -> Queue:
    return Queue(store, {"mac": WorkerSpec(PROJECTS, 1)}, enqueue_notifications=enabled)


def notifications(database: Path) -> list[dict]:
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM task_notifications ORDER BY due_at")]


def cancelled(queue: Queue):
    task = queue.create_task("phone", "demo", "Private task prompt", None)
    return queue.cancel_task(task.id, PROJECTS)


def success() -> httpx.Response:
    return httpx.Response(
        200,
        json={"ok": True, "result": {"message_id": 1, "chat": {"id": CHAT_ID, "type": "private"}}},
    )


def test_terminal_outbox_is_opt_in_and_idempotent(tmp_path):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    cancelled(queue(store, enabled=False))
    assert notifications(store.path) == []

    service = queue(store)
    first = cancelled(service)
    assert first.status == TaskStatus.CANCELLED
    service.cancel_task(first.id, PROJECTS)

    second = service.create_task("phone", "demo", "Another private prompt", None)
    assignment = service.poll_worker("mac")
    assert assignment is not None
    claim_id = str(uuid4())
    service.start_attempt("mac", assignment.attempt_id, claim_id)
    assert service.cancel_task(second.id, PROJECTS).status == TaskStatus.CANCEL_REQUESTED
    assert len(notifications(store.path)) == 1

    report = Report(summary="Private Codex output", worktree="/owner/private/project")
    service.finish_attempt("mac", assignment.attempt_id, claim_id, TaskStatus.CANCELLED, report)
    service.finish_attempt("mac", assignment.attempt_id, claim_id, TaskStatus.CANCELLED, report)
    events = notifications(store.path)
    assert [(row["task_id"], row["kind"]) for row in events] == [
        (first.id, NotificationKind.CANCELLED),
        (second.id, NotificationKind.CANCELLED),
    ]
    assert "Private" not in json.dumps(events)
    assert "/owner" not in json.dumps(events)


def test_outbox_insertion_and_task_transition_commit_together(tmp_path):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    service = queue(store)
    task = service.create_task("phone", "demo", "This stays queued", None)
    with store.transaction() as transaction:
        transaction.connection.execute(
            """
            CREATE TRIGGER fail_outbox BEFORE INSERT ON task_notifications
            BEGIN SELECT RAISE(ABORT, 'injected failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        service.cancel_task(task.id, PROJECTS)
    assert service.get_task(task.id, PROJECTS).status == TaskStatus.QUEUED
    assert notifications(store.path) == []


def test_decision_event_replay(tmp_path):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    service = queue(store)
    task = service.create_task("phone", "demo", "Private topic", None)
    decision_id = str(uuid4())
    service.request_decision(task.id, decision_id)
    service.request_decision(task.id, decision_id)
    events = notifications(store.path)
    assert len(events) == 1
    assert events[0]["kind"] == NotificationKind.DECISION_REQUIRED


def test_telegram_posts_only_to_private_chat_and_acknowledges(tmp_path, caplog):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    task = cancelled(queue(store))
    clock = Clock()
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert request.url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        assert json.loads(request.content) == {
            "chat_id": CHAT_ID,
            "text": f"Задача отменена.\nID: {task.id}",
        }
        return success()

    async def scenario() -> None:
        async with httpx.MockTransport(handle) as transport:
            notifier = TelegramNotifier(store, transport, token=TOKEN, chat_id=CHAT_ID, clock=clock)
            with pytest.raises(ValueError, match="private user"):
                TelegramNotifier(store, transport, token=TOKEN, chat_id=-CHAT_ID)
            assert await notifier.deliver_once()
            clock.advance(60)
            assert not await notifier.deliver_once()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    assert calls == 1
    assert TOKEN not in caplog.text
    assert notifications(store.path)[0]["delivered_at"] is not None


def test_rate_limit_and_retry_survive_coordinator_restart(tmp_path, caplog):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    service = queue(store)
    cancelled(service)
    cancelled(service)
    clock = Clock()
    calls = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "parameters": {"retry_after": 61},
                    "description": f"sensitive response text {TOKEN}",
                },
            )
        return success()

    async def scenario() -> None:
        async with httpx.MockTransport(handle) as transport:
            first = TelegramNotifier(store, transport, token=TOKEN, chat_id=CHAT_ID, clock=clock)
            assert await first.deliver_once()
            restarted = TelegramNotifier(
                SQLiteStore(store.path), transport, token=TOKEN, chat_id=CHAT_ID, clock=clock
            )
            clock.advance(60)
            assert not await restarted.deliver_once()
            clock.advance(1)
            assert await restarted.deliver_once()
            assert not await restarted.deliver_once()
            clock.advance(1)
            assert await restarted.deliver_once()
            assert not await restarted.deliver_once()

    asyncio.run(scenario())
    rows = notifications(store.path)
    assert calls == 3
    assert all(row["delivered_at"] for row in rows)
    assert sorted(row["attempts"] for row in rows) == [1, 2]
    assert TOKEN not in caplog.text
    assert "sensitive response text" not in caplog.text


def test_transport_close_and_reply_size_bound(tmp_path):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    cancelled(queue(store))
    clock = Clock()

    class OversizedReply(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a" * MAX_REPLY_BYTES
            yield b"b"
            raise AssertionError("response reader continued past the limit")

        async def aclose(self) -> None:
            self.closed = True

    stream = OversizedReply()

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async def scenario() -> None:
        async with httpx.MockTransport(handle) as transport:
            notifier = TelegramNotifier(store, transport, token=TOKEN, chat_id=CHAT_ID, clock=clock)
            assert await notifier.deliver_once()

    asyncio.run(scenario())
    assert stream.closed
    row = notifications(store.path)[0]
    assert row["last_error"] == "telegram_error"
    assert row["delivered_at"] is None


def test_expired_delivery_lease_preserves_the_event(tmp_path):
    store = SQLiteStore(tmp_path / "tasks.sqlite3")
    cancelled(queue(store))
    clock = Clock()
    with store.transaction() as transaction:
        first = transaction.claim_notification(clock(), timedelta(seconds=45))
        assert first is not None
        assert transaction.claim_notification(clock(), timedelta(seconds=45)) is None
    clock.advance(46)
    with store.transaction() as transaction:
        second = transaction.claim_notification(clock(), timedelta(seconds=45))
        assert second is not None
        assert second.event.id == first.event.id
        assert second.lease_id != first.lease_id
        transaction.finish_notification(first, delivered_at=clock())
    assert notifications(store.path)[0]["delivered_at"] is None


def old_database(path: Path, monkeypatch) -> str:
    with monkeypatch.context() as old:
        old.setattr(storage, "_MIGRATIONS", storage._MIGRATIONS[:1])
        store = SQLiteStore(path)
        task = cancelled(queue(store, enabled=False))
        service = queue(store, enabled=False)
        assert service.get_task(task.id, PROJECTS).status == TaskStatus.CANCELLED
    return task.id


def test_v1_upgrade_backs_up_existing_tasks(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    task_id = old_database(path, monkeypatch)
    store = SQLiteStore(path)
    assert queue(store).get_task(task_id, PROJECTS).status == TaskStatus.CANCELLED

    (backup,) = tmp_path.glob("old.sqlite3.pre-v2.*.sqlite3")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT id, status FROM tasks").fetchone() == (task_id, "cancelled")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert notifications(path) == []
    SQLiteStore(path)
    assert list(tmp_path.glob("old.sqlite3.pre-v2.*.sqlite3")) == [backup]


def test_failed_migration_keeps_prior_database_and_backup(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    task_id = old_database(path, monkeypatch)
    broken = ("CREATE TABLE extra (id TEXT)", "INSERT INTO absent_table VALUES (1)")
    monkeypatch.setattr(storage, "_MIGRATIONS", (storage._MIGRATIONS[0], broken))
    with pytest.raises(sqlite3.OperationalError, match="absent_table"):
        SQLiteStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT id FROM tasks").fetchone()[0] == task_id
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'extra'").fetchone()
    (backup,) = tmp_path.glob("old.sqlite3.pre-v2.*.sqlite3")
    assert backup.is_file()
    assert not list(tmp_path.glob("*.partial"))
