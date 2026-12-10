import asyncio
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from jarvis.api import create_app
from jarvis.config import Config, DeviceConfig, ProjectConfig, TelegramConfig, WorkerConfig
from jarvis.worker import Worker

OWNER = "secret-for-fixture-device-owner"
SECOND_DEVICE = "secret-for-fixture-device-second"
RESTRICTED_DEVICE = "secret-for-fixture-device-restricted"
MAC = "secret-for-fixture-worker-mac"
SPARE = "secret-for-fixture-worker-spare"
TASKS = "/api/v1/tasks"
POLL = "/worker/v1/poll"
PROTOCOL = {"protocol_version": 1}
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
MARKER_CHECK = (
    sys.executable,
    "-c",
    "from pathlib import Path\nprint(Path('result.txt').read_text().strip())",
)


def git(path, *args):
    return subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = tmp_path / "repository"
    source.mkdir()
    git(source, "init", "--initial-branch=main")
    (source / "tracked.txt").write_text("original\n")
    git(source, "add", "tracked.txt")
    git(
        source,
        "-c",
        "user.name=Jarvis fixture",
        "-c",
        "user.email=jarvis@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "fixture base",
    )

    monkeypatch.setenv("JARVIS_TEST_OWNER", OWNER)
    monkeypatch.setenv("JARVIS_TEST_SECOND", SECOND_DEVICE)
    monkeypatch.setenv("JARVIS_TEST_RESTRICTED", RESTRICTED_DEVICE)
    monkeypatch.setenv("JARVIS_TEST_MAC", MAC)
    monkeypatch.setenv("JARVIS_TEST_SPARE", SPARE)
    project = ProjectConfig(path=source, checks=(MARKER_CHECK,))
    codex = (sys.executable, str(Path(__file__).with_name("fake_codex.py")))
    mac = WorkerConfig(
        token_env="JARVIS_TEST_MAC",
        rating=50,
        projects={"demo": project},
        worktrees=tmp_path / "mac-worktrees",
        journal=tmp_path / "mac.sqlite3",
        codex_command=codex,
        timeout_seconds=10,
    )
    spare = WorkerConfig(
        token_env="JARVIS_TEST_SPARE",
        rating=10,
        projects={"demo": project, "separate": project},
        worktrees=tmp_path / "spare-worktrees",
        journal=tmp_path / "spare.sqlite3",
        codex_command=codex,
        timeout_seconds=10,
    )
    return Config(
        database=tmp_path / "queue.sqlite3",
        devices={
            "owner": DeviceConfig(token_env="JARVIS_TEST_OWNER", projects={"demo"}),
            "second": DeviceConfig(token_env="JARVIS_TEST_SECOND", projects={"demo"}),
            "restricted": DeviceConfig(token_env="JARVIS_TEST_RESTRICTED", projects={"separate"}),
        },
        workers={"mac": mac, "spare": spare},
    )


def client(app, token, transport=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.AsyncClient(
        base_url="http://jarvis.test",
        headers=headers,
        transport=transport or httpx.ASGITransport(app=app),
    )


async def submit(owner, prompt, key=None):
    headers = {"Idempotency-Key": key} if key is not None else {}
    response = await owner.post(
        TASKS, json={"project_id": "demo", "prompt": prompt}, headers=headers
    )
    assert response.status_code == 202, response.text
    return response.json()


async def get_task(owner, task_id):
    response = await owner.get(f"{TASKS}/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def cancel_task(owner, task_id):
    response = await owner.post(f"{TASKS}/{task_id}/cancel")
    assert response.status_code == 200, response.text
    return response.json()


async def poll(worker):
    response = await worker.post(POLL, json=PROTOCOL)
    assert response.status_code == 200, response.text
    return response.json()


async def end_task(owner, task_id, worker):
    async with asyncio.timeout(12):
        while True:
            await worker.step()
            task = await get_task(owner, task_id)
            if task["status"] in TERMINAL:
                return task
            await asyncio.sleep(0.02)


class OfflineOnFinish(httpx.AsyncBaseTransport):
    def __init__(self, app):
        self.connected = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request):
        if request.url.path.endswith("/finish"):
            raise httpx.ConnectError("fixture dropped finish", request=request)
        return await self.connected.handle_async_request(request)

    async def aclose(self):
        await self.connected.aclose()


class LostStartReply(httpx.ASGITransport):
    def __init__(self, app):
        super().__init__(app=app)
        self.dropped = False

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if request.url.path.endswith("/start") and not self.dropped:
            assert response.status_code == 200
            self.dropped = True
            await response.aclose()
            raise httpx.ReadError("fixture dropped start reply", request=request)
        return response


def test_device_scope_idempotency_and_queued_cancel(setup):
    async def scenario():
        app = create_app(setup)
        async with (
            client(app, None) as anonymous,
            client(app, MAC) as worker_token,
            client(app, OWNER) as owner,
            client(app, SECOND_DEVICE) as second,
            client(app, RESTRICTED_DEVICE) as restricted,
        ):
            assert (await anonymous.get(TASKS)).status_code == 401
            assert (await worker_token.get(TASKS)).status_code == 401
            assert (await owner.post(POLL, json=PROTOCOL)).status_code == 401
            first = await submit(owner, "test", key="request-1")
            assert first["status"] == "queued"
            assert first["attempt_id"] is None
            assert (await submit(owner, "test", key="request-1"))["id"] == first["id"]
            assert (await submit(second, "test", key="request-1"))["id"] != first["id"]
            conflict = await owner.post(
                TASKS,
                json={"project_id": "demo", "prompt": "changed"},
                headers={"Idempotency-Key": "request-1"},
            )
            assert conflict.status_code == 409
            assert (await restricted.get(TASKS)).json() == []
            assert (await restricted.get(f"{TASKS}/{first['id']}")).status_code == 404
            assert (await cancel_task(owner, first["id"]))["status"] == "cancelled"
            assert (await submit(owner, "test", key="request-1"))["status"] == "cancelled"
            assert (await cancel_task(owner, first["id"]))["status"] == "cancelled"

    asyncio.run(scenario())


def test_ranked_assignment_survives_coordinator_restart(setup):
    async def scenario():
        app = create_app(setup)
        async with (
            client(app, OWNER) as owner,
            client(app, MAC) as mac,
            client(app, SPARE) as spare,
        ):
            assert await poll(spare) is None
            assert await poll(mac) is None
            task = await submit(owner, "test dispatch")
            assert await poll(spare) is None
            assignment = await poll(mac)
            assert assignment["task_id"] == task["id"]
            assigned = await get_task(owner, task["id"])
            assert assigned["status"] == "assigned"
            assert assigned["worker_id"] == "mac"
            assert assigned["attempt_id"] == assignment["attempt_id"]
            assert await poll(mac) == assignment
            start_route = f"/worker/v1/attempts/{assignment['attempt_id']}/start"
            start_payload = PROTOCOL | {"claim_id": str(uuid4())}
            denied = await spare.post(start_route, json=start_payload)
            assert denied.status_code == 404
            start = await mac.post(start_route, json=start_payload)
            assert start.status_code == 200, start.text
            assert start.json()["started"]

        restarted = create_app(setup)
        async with (
            client(restarted, OWNER) as owner,
            client(restarted, MAC) as mac,
            client(restarted, SPARE) as spare,
        ):
            assert await poll(spare) is None
            next_delivery = await poll(mac)
            assert next_delivery["started"]
            assert next_delivery["attempt_id"] == assignment["attempt_id"]
            assert (await get_task(owner, task["id"]))["status"] == "running"
            unsupported = await mac.post(POLL, json={"protocol_version": 2})
            assert 400 <= unsupported.status_code < 500

    asyncio.run(scenario())


def test_one_worker_claim_can_start_and_finish_an_attempt(setup):
    async def scenario():
        app = create_app(setup)
        async with client(app, OWNER) as owner, client(app, MAC) as mac:
            task = await submit(owner, "test concurrent launch")
            assignment = await poll(mac)
            attempt_route = f"/worker/v1/attempts/{assignment['attempt_id']}"
            first = PROTOCOL | {"claim_id": str(uuid4())}
            second = PROTOCOL | {"claim_id": str(uuid4())}
            results = await asyncio.gather(
                mac.post(f"{attempt_route}/start", json=first),
                mac.post(f"{attempt_route}/start", json=second),
            )
            assert sorted(response.status_code for response in results) == [200, 409]
            winner, loser = (first, second) if results[0].status_code == 200 else (second, first)
            replay = await mac.post(f"{attempt_route}/start", json=winner)
            assert replay.status_code == 200, replay.text
            assert replay.json()["started"]
            assert replay.json()["attempt_id"] == assignment["attempt_id"]

            outcome = {"status": "succeeded", "report": {"summary": "Fixture finished."}}
            rejected = await mac.post(f"{attempt_route}/finish", json=loser | outcome)
            assert rejected.status_code == 409
            assert (await get_task(owner, task["id"]))["status"] == "running"
            finished = await mac.post(f"{attempt_route}/finish", json=winner | outcome)
            assert finished.status_code == 200, finished.text
            assert finished.json()["status"] == "succeeded"
            repeat_finish = await mac.post(f"{attempt_route}/finish", json=winner | outcome)
            assert repeat_finish.status_code == 200, repeat_finish.text
            assert repeat_finish.json() == finished.json()
            different = outcome | {"report": {"summary": "A different result."}}
            rejected = await mac.post(f"{attempt_route}/finish", json=winner | different)
            assert rejected.status_code == 409

    asyncio.run(scenario())


@pytest.mark.parametrize("prompt", ["write-marker", "fail-turn"])
def test_worker_runs_codex_and_reports_verified_result(setup, prompt):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        source = config.projects["demo"].path
        async with client(app, OWNER) as owner, client(app, MAC) as mac:
            worker = Worker(config, mac)
            task = await submit(owner, prompt)
            result = await end_task(owner, task["id"], worker)
            report = result["report"]
            checkout = Path(report["worktree"])
            assert git(source, "branch", "--show-current") == "main"
            assert git(source, "status", "--porcelain") == ""
            assert git(checkout, "branch", "--show-current") == report["branch"]
            assert checkout != source
            assert (checkout / "starts.txt").read_text() == "turn started\n"
            assert report["codex_thread_id"] == "fake-thread"
            assert report["codex_turn_id"] == "fake-turn"
            if prompt == "fail-turn":
                assert result["status"] == "failed"
                assert report["checks"] == []
            else:
                assert result["status"] == "succeeded"
                assert (checkout / "result.txt").is_file()
                [check] = report["checks"]
                assert check["command"] == list(MARKER_CHECK)
                assert check["exit_code"] == 0
                assert "written in the worktree" in check["output"]

    asyncio.run(scenario())


def test_failed_project_check_sets_failed_status(setup):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        project = config.projects["demo"]
        check = (sys.executable, "-c", "print('check failed')\nraise SystemExit(17)")
        config.projects["demo"] = project.model_copy(update={"checks": (check,)})
        async with client(app, OWNER) as owner, client(app, MAC) as mac:
            task = await submit(owner, "write-marker")
            result = await end_task(owner, task["id"], Worker(config, mac))
            assert result["status"] == "failed"
            [reported_check] = result["report"]["checks"]
            assert reported_check["exit_code"] == 17
            assert "check failed" in reported_check["output"]

    asyncio.run(scenario())


def test_cancel_assigned_task_before_codex_starts(setup):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        async with client(app, OWNER) as owner, client(app, MAC) as mac:
            task = await submit(owner, "write-marker")
            assert (await poll(mac))["task_id"] == task["id"]
            assert (await cancel_task(owner, task["id"]))["status"] == "cancel_requested"
            result = await end_task(owner, task["id"], Worker(config, mac))
            assert result["status"] == "cancelled"
            assert result["report"]["codex_thread_id"] is None
            assert not any(config.worktrees.glob("*/starts.txt"))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("coordinator_changed", "worker_changed", "cancel_requested"),
    [(True, True, False), (False, True, False), (True, False, False), (True, True, True)],
)
def test_assigned_project_removed_before_launch(
    setup, coordinator_changed, worker_changed, cancel_requested
):
    async def scenario():
        original = create_app(setup)
        config = setup.workers["mac"]
        without_project = config.model_copy(update={"projects": {}})
        async with client(original, OWNER) as owner, client(original, MAC) as mac:
            task = await submit(owner, "write-marker")
            assignment = await poll(mac)
            assert assignment["task_id"] == task["id"]
            if cancel_requested:
                await cancel_task(owner, task["id"])

        coordinator = original
        if coordinator_changed:
            coordinator = create_app(
                setup.model_copy(update={"workers": setup.workers | {"mac": without_project}})
            )
        worker_config = without_project if worker_changed else config
        async with client(coordinator, OWNER) as owner, client(coordinator, MAC) as mac:
            attempt_id = assignment["attempt_id"]
            if coordinator_changed:
                reply = await mac.post(
                    f"/worker/v1/attempts/{attempt_id}/start",
                    json=PROTOCOL | {"claim_id": str(uuid4())},
                )
                assert reply.status_code == 200, reply.text
                denied = reply.json()
                assert denied["cancel_requested"]
                assert not denied["started"]
                assert denied["project_unavailable"] == (not cancel_requested)
                assert denied["prompt"] == ""
                assert await poll(mac) == denied

            worker = Worker(worker_config, mac)
            await worker.step()
            closed = await get_task(owner, task["id"])
            assert closed["attempt_id"] == attempt_id
            assert worker.attempt_id is None
            assert not (config.worktrees / attempt_id).exists()
            assert (
                git(config.projects["demo"].path, "branch", "--list", f"codex/jarvis-{attempt_id}")
                == ""
            )
            if cancel_requested:
                assert closed["status"] == "cancelled"
                assert closed["report"]["summary"] == "Cancelled before launch."
            else:
                assert closed["status"] == "interrupted"
                assert (
                    closed["report"]["summary"]
                    == "The project is no longer configured for this worker."
                )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("prompt", "expected_status"),
    [
        ("hold-for-cancel", "cancelled"),
        ("complete-while-cancelling", "succeeded"),
    ],
)
def test_running_cancel_uses_actual_codex_outcome(setup, prompt, expected_status):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        if expected_status == "succeeded":
            project = config.projects["demo"]
            config.projects["demo"] = project.model_copy(update={"checks": ()})
        async with client(app, OWNER) as owner, client(app, MAC) as mac:
            worker = Worker(config, mac)
            task = await submit(owner, prompt)
            async with asyncio.timeout(10):
                while not tuple(config.worktrees.glob("*/starts.txt")):
                    await worker.step()
                    await asyncio.sleep(0.02)
            assert (await get_task(owner, task["id"]))["status"] == "running"
            assert (await cancel_task(owner, task["id"]))["status"] == "cancel_requested"
            result = await end_task(owner, task["id"], worker)
            assert result["status"] == expected_status
            checkout = Path(result["report"]["worktree"])
            assert (checkout / "interrupted.txt").is_file()
            assert (checkout / "starts.txt").read_text() == "turn started\n"

    asyncio.run(scenario())


def test_worker_replays_durable_report_after_failed_delivery(setup):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        async with client(app, OWNER) as owner:
            task = await submit(owner, "write-marker")
            async with client(app, MAC, OfflineOnFinish(app)) as disconnected:
                with pytest.raises(httpx.ConnectError, match="fixture dropped finish"):
                    await end_task(owner, task["id"], Worker(config, disconnected))
            pending = await get_task(owner, task["id"])
            assert pending["status"] == "running"
            assert pending["report"] is None

            async with client(app, MAC) as reconnected:
                result = await end_task(owner, task["id"], Worker(config, reconnected))
                assert result["status"] == "succeeded"
                assert result["attempt_id"] == pending["attempt_id"]
                assert await poll(reconnected) is None
            checkout = Path(result["report"]["worktree"])
            assert (checkout / "starts.txt").read_text() == "turn started\n"

    asyncio.run(scenario())


def test_worker_retries_acknowledged_start_without_second_launch(setup):
    async def scenario():
        app = create_app(setup)
        config = setup.workers["mac"]
        async with (
            client(app, OWNER) as owner,
            client(app, MAC, LostStartReply(app)) as mac,
        ):
            worker = Worker(config, mac)
            task = await submit(owner, "write-marker")
            with pytest.raises(httpx.ReadError, match="fixture dropped start reply"):
                await worker.step()
            pending = await get_task(owner, task["id"])
            assert pending["status"] == "running"
            assert not any(config.worktrees.glob("*/starts.txt"))

            result = await end_task(owner, task["id"], worker)
            assert result["status"] == "succeeded"
            assert result["attempt_id"] == pending["attempt_id"]
            checkout = Path(result["report"]["worktree"])
            assert (checkout / "starts.txt").read_text() == "turn started\n"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("started", "already_requested", "expected"),
    [
        (False, False, "cancelled"),
        (False, True, "cancelled"),
        (True, False, "interrupted"),
        (True, True, "interrupted"),
    ],
)
def test_cancel_after_assigned_worker_is_removed(setup, started, already_requested, expected):
    async def scenario():
        old = create_app(setup)
        async with client(old, OWNER) as owner, client(old, MAC) as worker:
            task = await submit(owner, "write-marker")
            assigned = await worker.post(POLL, json=PROTOCOL)
            assert assigned.status_code == 200
            attempt = assigned.json()["attempt_id"]
            if started:
                reply = await worker.post(
                    f"/worker/v1/attempts/{attempt}/start",
                    json={**PROTOCOL, "claim_id": str(uuid4())},
                )
                assert reply.status_code == 200 and reply.json()["started"]
            if already_requested:
                pending = await owner.post(f"{TASKS}/{task['id']}/cancel")
                assert pending.json()["status"] == "cancel_requested"

        restarted = create_app(
            setup.model_copy(update={"workers": {"spare": setup.workers["spare"]}})
        )
        async with client(restarted, OWNER) as owner, client(restarted, MAC) as removed:
            assert (await removed.post(POLL, json=PROTOCOL)).status_code == 401
            cancelled = await owner.post(f"{TASKS}/{task['id']}/cancel")
            assert cancelled.status_code == 200
            state = cancelled.json()
            assert state["status"] == expected
            assert state["attempt_id"] == attempt
            assert state["report"]["summary"]
            assert (await owner.post(f"{TASKS}/{task['id']}/cancel")).json() == state

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("started", "outcome", "expected", "summary"),
    [
        (False, "cancelled", "cancelled", "The worker was removed before starting the task."),
        (True, "succeeded", "interrupted", "The worker was removed before confirming a result."),
    ],
)
def test_worker_rejoins_after_removed_attempt_was_closed(
    setup, monkeypatch, started, outcome, expected, summary
):
    monkeypatch.setenv("JARVIS_TEST_TELEGRAM", "fixture-telegram-token")
    setup.telegram = TelegramConfig(token_env="JARVIS_TEST_TELEGRAM", chat_id=12345)

    async def scenario():
        config = setup.workers["mac"]
        original = create_app(setup)
        async with (
            client(original, OWNER) as owner,
            client(original, MAC, OfflineOnFinish(original)) as disconnected,
        ):
            task = await submit(owner, "write-marker")
            assignment = await poll(disconnected)
            if not started:
                assert (await cancel_task(owner, task["id"]))["status"] == "cancel_requested"
            with pytest.raises(httpx.ConnectError, match="fixture dropped finish"):
                await end_task(owner, task["id"], Worker(config, disconnected))

        removed = create_app(
            setup.model_copy(update={"workers": {"spare": setup.workers["spare"]}})
        )
        async with client(removed, OWNER) as owner:
            closed = await cancel_task(owner, task["id"])
            assert closed["status"] == expected
            assert closed["report"]["summary"] == summary
            assert closed["attempt_id"] == assignment["attempt_id"]

        restored = create_app(setup)
        async with client(restored, OWNER) as owner, client(restored, MAC) as mac:
            worker = Worker(config, mac)
            assert worker.outcome is not None and worker.outcome[0] == outcome
            if started:
                wrong_claim = await mac.post(
                    f"/worker/v1/attempts/{closed['attempt_id']}/finish",
                    json=PROTOCOL
                    | {
                        "claim_id": str(uuid4()),
                        "status": outcome,
                        "report": {"summary": "Wrong claim."},
                    },
                )
                assert wrong_claim.status_code == 409

            followup = await submit(owner, "write-marker")
            result = await end_task(owner, followup["id"], worker)
            assert result["status"] == "succeeded"
            assert Worker(config, mac).outcome is None
            assert (await get_task(owner, task["id"])) == closed
            original_starts = config.worktrees / closed["attempt_id"] / "starts.txt"
            assert original_starts.exists() == started
            if started:
                assert original_starts.read_text() == "turn started\n"

        with closing(sqlite3.connect(setup.database)) as db:
            events = db.execute(
                "SELECT kind FROM task_notifications WHERE task_id = ?", (task["id"],)
            ).fetchall()
        assert events == [(expected,)]

    asyncio.run(scenario())
