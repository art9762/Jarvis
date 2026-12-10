import asyncio
import sqlite3
from contextlib import closing
from typing import Annotated

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from jarvis.config import Config, DeviceConfig
from jarvis.core import Conflict, NotFound, Queue, TaskStatus
from jarvis.dialogue import DialogueReply, DialogueService
from jarvis.dialogue_api import dialogue_router
from jarvis.dialogue_models import TurnStatus
from jarvis.dialogue_store import SQLiteDialogueStore
from jarvis.speech_wav import SAMPLE_RATE, encode_wav
from jarvis.storage import SQLiteStore

BASE = "/api/v1"
OWNER = {"Authorization": "Bearer fake-owner-token"}
GUEST = {"Authorization": "Bearer fake-guest-token"}
PROJECTS = frozenset({"demo", "notes"})
SAMPLE = encode_wav(b"\x00\x00" * 40)


class FakeSpeech:
    def __init__(self, transcript="статус задач"):
        self.transcript = transcript
        self.heard = []
        self.spoke = []

    async def transcribe(self, wav):
        self.heard.append(wav)
        return self.transcript

    async def synthesize(self, text):
        self.spoke.append(text)
        return SAMPLE


class FakeBackend:
    def __init__(self):
        self.received = []

    async def reply(self, text, thread_id):
        self.received.append((text, thread_id))
        return DialogueReply(f"Ответ на «{text}».", thread_id or f"thread-{len(self.received)}")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_DIALOGUE_OWNER", "fake-owner-token")
    monkeypatch.setenv("TEST_DIALOGUE_GUEST", "fake-guest-token")
    config = Config(
        database=tmp_path / "coordinator.sqlite3",
        devices={
            "owner": DeviceConfig(token_env="TEST_DIALOGUE_OWNER", projects=PROJECTS),
            "guest": DeviceConfig(token_env="TEST_DIALOGUE_GUEST", projects={"guest-only"}),
        },
        workers={},
    )
    app = FastAPI()

    @app.exception_handler(NotFound)
    async def not_found(request: Request, error: NotFound):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    queue = Queue(SQLiteStore(config.database), {})
    return app, queue, config


def wire_dialogue(setup, *, speech=None, backend=None, store=None):
    app, queue, config = setup
    store = store or SQLiteDialogueStore(config.database)

    def identity(authorization: Annotated[str | None, Header()] = None):
        for headers, subject in ((OWNER, "owner"), (GUEST, "guest")):
            if authorization == headers["Authorization"]:
                return subject
        raise HTTPException(401, "Invalid token")

    service = DialogueService(
        queue=queue,
        store=store,
        projects_for=lambda device: config.devices[device].projects,
        speech=speech,
        backend=backend,
    )
    app.include_router(dialogue_router(service, identity))
    return service


def http_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://jarvis.test")


async def session(client, *, headers=OWNER, **body):
    response = await client.post(f"{BASE}/sessions", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def send_turn(client, session_id, text, *, key=None, headers=OWNER):
    request_headers = headers | ({"Idempotency-Key": key} if key else {})
    response = await client.post(
        f"{BASE}/sessions/{session_id}/turns", headers=request_headers, json={"text": text}
    )
    assert response.status_code == 202, response.text
    return response.json()


async def turn_state(client, turn_id):
    response = await client.get(f"{BASE}/turns/{turn_id}", headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()


def test_turn_access_and_idempotency(setup):
    service = wire_dialogue(setup)

    async def scenario():
        async with http_client(setup[0]) as client:
            assert (await client.post(f"{BASE}/sessions")).status_code == 401
            denied = await client.post(
                f"{BASE}/sessions", headers=GUEST, json={"project_id": "demo"}
            )
            assert denied.status_code == 404
            session_id = await session(client)
            duplicates = await asyncio.gather(
                *(send_turn(client, session_id, "статус", key="same") for _ in range(6))
            )
            turn_id = duplicates[0]["id"]
            assert all(item["id"] == turn_id for item in duplicates)
            turn_url = f"{BASE}/turns/{turn_id}"
            audio_url = f"{turn_url}/audio"
            assert (await client.get(audio_url, headers=OWNER)).status_code == 409
            assert (await client.get(turn_url, headers=GUEST)).status_code == 404
            assert (await client.get(audio_url, headers=GUEST)).status_code == 404

            submit_url = f"{BASE}/sessions/{session_id}/turns"
            intruder = await client.post(submit_url, headers=GUEST, json={"text": "статус"})
            assert intruder.status_code == 404
            conflict = await client.post(
                submit_url,
                headers=OWNER | {"Idempotency-Key": "same"},
                json={"text": "отмени задачу"},
            )
            assert conflict.status_code == 409

            assert await service.process_next()
            state = await turn_state(client, turn_id)
            assert state["status"] == "completed"
            assert state["text"] == "статус"
            assert (await client.get(audio_url, headers=OWNER)).status_code == 404
            replay = await send_turn(client, session_id, "статус", key="same")
            assert replay == state
            assert not await service.process_next()

    asyncio.run(scenario())


def test_audio_format_validation_and_durable_reply(setup):
    speech = FakeSpeech("Проверь статус Задачи.")
    service = wire_dialogue(setup, speech=speech)

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            submit = f"{BASE}/sessions/{session_id}/turns"
            headers = OWNER | {"Content-Type": "audio/wav", "Idempotency-Key": "clip"}
            malformed = await client.post(submit, headers=headers, content=SAMPLE[:-1])
            assert malformed.status_code == 422
            overlong = encode_wav(bytes((30 * SAMPLE_RATE + 1) * 2))
            assert (await client.post(submit, headers=headers, content=overlong)).status_code == 422
            oversized = bytes(30 * SAMPLE_RATE * 2 + 4097)
            assert (
                await client.post(submit, headers=headers, content=oversized)
            ).status_code == 413
            response = await client.post(submit, headers=headers, content=SAMPLE)
            assert response.status_code == 202, response.text
            turn_id = response.json()["id"]
            assert await service.process_next()
            state = await turn_state(client, turn_id)
            assert state["status"] == "completed"
            assert state["audio_available"] and state["text"] == "Проверь статус Задачи."
            output = await client.get(f"{BASE}/turns/{turn_id}/audio", headers=OWNER)
            assert output.status_code == 200
            assert output.headers["content-type"] == "audio/wav"
            assert output.headers["cache-control"] == "no-store"
            assert output.content == SAMPLE
            replay = await client.post(submit, headers=headers, content=SAMPLE)
            assert replay.json() == state
            assert speech.heard == [SAMPLE]
            assert speech.spoke == [state["reply"]]
            with closing(sqlite3.connect(setup[2].database)) as db:
                row = db.execute(
                    "SELECT input_audio, output_audio FROM dialogue_turns WHERE id = ?", (turn_id,)
                ).fetchone()
            assert row == (None, SAMPLE)

    asyncio.run(scenario())


def test_no_speech_preserves_text_and_rejects_audio(setup):
    service = wire_dialogue(setup)

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            address = f"{BASE}/sessions/{session_id}/turns"
            wrong_media = await client.post(address, headers=OWNER, content=SAMPLE)
            assert wrong_media.status_code == 415
            wav = await client.post(
                address, headers=OWNER | {"Content-Type": "audio/wav"}, content=SAMPLE
            )
            assert wav.status_code == 503
            whitespace = await client.post(address, headers=OWNER, json={"text": "\t "})
            assert whitespace.status_code == 422
            turn = await send_turn(client, session_id, "статус")
            assert await service.process_next()
            state = await turn_state(client, turn["id"])
            assert state["status"] == "completed" and not state["audio_available"]

    asyncio.run(scenario())


def test_propose_clarify_confirm_and_saved_turn_replay(setup):
    service = wire_dialogue(setup)
    _, queue, _ = setup

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            proposal = await send_turn(client, session_id, "Джарвис, создай задачу: Почини сборку")
            project = await send_turn(client, session_id, "проект demo")
            confirmation = await send_turn(client, session_id, "подтверждаю", key="yes")
            assert await service.process_next()
            assert "Укажите проект" in (await turn_state(client, proposal["id"]))["reply"]
            assert await service.process_next()
            assert "Почини сборку" in (await turn_state(client, project["id"]))["reply"]
            assert not queue.list_tasks(PROJECTS)
            assert await service.process_next()
            done = await turn_state(client, confirmation["id"])
            tasks = queue.list_tasks(PROJECTS)
            assert len(tasks) == 1
            assert tasks[0].id == done["task_id"]
            assert tasks[0].prompt == "Почини сборку" and tasks[0].project_id == "demo"
            assert await send_turn(client, session_id, "подтверждаю", key="yes") == done
            assert not await service.process_next()

    asyncio.run(scenario())


def test_offline_status_and_cancel_require_target_when_ambiguous(setup):
    service = wire_dialogue(setup)
    _, queue, _ = setup
    first = queue.create_task("owner", "demo", "Find me", "first")
    second = queue.create_task("owner", "notes", "Do not cancel me", "second")
    queue.create_task("guest", "guest-only", "Hidden", "guest-task")

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            status = await send_turn(client, session_id, f"статус задачи {first.id[:8]}")
            ambiguous = await send_turn(client, session_id, "отмени задачу")
            exact = await send_turn(client, session_id, f"отмени задачу {first.id[:8]}")
            assert await service.process_next()
            assert (await turn_state(client, status["id"]))["task_id"] == first.id
            assert await service.process_next()
            assert "Уточните идентификатор" in (await turn_state(client, ambiguous["id"]))["reply"]
            assert queue.get_task(first.id, PROJECTS).status == TaskStatus.QUEUED
            assert await service.process_next()
            assert (await turn_state(client, exact["id"]))["task_id"] == first.id
            assert queue.get_task(first.id, PROJECTS).status == TaskStatus.CANCELLED
            assert queue.get_task(second.id, PROJECTS).status == TaskStatus.QUEUED

    asyncio.run(scenario())


@pytest.mark.parametrize("transcript", ["Джарвис, статус, задач.", "Статус за дач."])
def test_spoken_status_tolerates_observed_transcription_variants(setup, transcript):
    backend = FakeBackend()
    service = wire_dialogue(setup, speech=FakeSpeech(transcript), backend=backend)
    _, queue, _ = setup
    task = queue.create_task("owner", "demo", "Check the build", "voice-build")

    async def scenario():
        local = service.create_session("owner", "demo")
        turn = service.submit_turn("owner", local.id, SAMPLE, None)
        assert await service.process_next()
        result = service.get_turn("owner", turn.id)
        assert result.text == transcript
        assert result.task_id == task.id
        assert result.reply and "в очереди" in result.reply
        assert backend.received == []
        assert queue.list_tasks(PROJECTS) == [task]

    asyncio.run(scenario())


def test_status_transcription_corrections_leave_task_commands_exact(setup):
    speech = FakeSpeech()
    backend = FakeBackend()
    service = wire_dialogue(setup, speech=speech, backend=backend)
    _, queue, _ = setup
    task = queue.create_task("owner", "demo", "Keep this task", "voice-build")

    async def scenario():
        local = service.create_session("owner", "demo")
        service.submit_turn("owner", local.id, "Собери проект", None)
        assert await service.process_next()

        for transcript in ("Да,", "Отмени, задачу."):
            speech.transcript = transcript
            turn = service.submit_turn("owner", local.id, SAMPLE, None)
            assert await service.process_next()
            result = service.get_turn("owner", turn.id)
            assert result.text == transcript
            assert result.task_id is None

        assert [text for text, _ in backend.received] == ["Да,", "Отмени, задачу."]
        assert queue.list_tasks(PROJECTS) == [task]

    asyncio.run(scenario())


def test_retry_never_cancels_a_new_task(setup):
    service = wire_dialogue(setup)
    _, queue, config = setup
    original = queue.create_task("owner", "demo", "Originally selected", "original")

    async def scenario():
        local = service.create_session("owner", "demo")
        turn = service.submit_turn("owner", local.id, "отмени задачу", None)
        claim = service.store.claim(0)
        assert claim is not None and claim.turn.id == turn.id
        # Simulate a crash after the queue change but before saving the response.
        assert service.store.save_cancel_target(claim, original.id)
        queue.cancel_task(original.id, PROJECTS)
        another = queue.create_task("owner", "demo", "Appeared after cancellation", "later")

        recovered_store = SQLiteDialogueStore(config.database)
        recovered = DialogueService(
            queue=queue, store=recovered_store, projects_for=service.projects_for
        )
        assert await recovered.process_next()
        assert recovered.get_turn("owner", turn.id).task_id == original.id
        assert queue.get_task(another.id, PROJECTS).status == TaskStatus.QUEUED

    asyncio.run(scenario())


def test_retry_after_queue_effect_reuses_task_id(setup):
    service = wire_dialogue(setup)
    _, queue, config = setup

    async def scenario():
        local = service.create_session("owner", "demo")
        service.submit_turn("owner", local.id, "создай задачу: Собери проект", None)
        confirmed = service.submit_turn("owner", local.id, "да", None)
        assert await service.process_next()
        claim = service.store.claim(0)
        assert claim is not None and claim.turn.id == confirmed.id
        initial = queue.create_task("\0dialogue:owner", "demo", "Собери проект", confirmed.id)
        recovered_store = SQLiteDialogueStore(config.database)
        recovered = DialogueService(
            queue=queue, store=recovered_store, projects_for=service.projects_for
        )
        assert await recovered.process_next()
        assert [task.id for task in queue.list_tasks(PROJECTS)] == [initial.id]
        assert recovered.get_turn("owner", confirmed.id).task_id == initial.id

    asyncio.run(scenario())


def test_turn_lease_never_reorders_one_session(setup):
    service = wire_dialogue(setup)
    session1 = service.create_session("owner", "demo")
    session2 = service.create_session("owner", "notes")
    first = service.submit_turn("owner", session1.id, "первый", None)
    second = service.submit_turn("owner", session1.id, "второй", None)
    other = service.submit_turn("owner", session2.id, "другая сессия", None)

    claim1 = service.store.claim(60)
    claim2 = service.store.claim(60)
    assert claim1 is not None and claim1.turn.id == first.id
    assert claim2 is not None and claim2.turn.id == other.id
    assert service.store.claim(60) is None

    service.store.release(claim1)
    replacement = service.store.claim(60)
    assert replacement is not None and replacement.turn.id == first.id
    assert replacement.claim_id != claim1.claim_id
    service.store.finish(claim1, TurnStatus.FAILED, error="Unfenced stale result")
    assert service.get_turn("owner", first.id).status == TurnStatus.PROCESSING
    service.store.finish(replacement, TurnStatus.COMPLETED)
    next_turn = service.store.claim(60)
    assert next_turn is not None and next_turn.turn.id == second.id


def test_dialogue_backend_thread_saved_per_session(setup):
    backend = FakeBackend()
    service = wire_dialogue(setup, backend=backend)

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            other_session = await session(client)
            first = await send_turn(client, session_id, "Расскажи про дождь")
            await send_turn(client, session_id, "А почему?")
            await send_turn(client, other_session, "Расскажи про снег")
            assert await service.process_next()
            assert await service.process_next()
            assert await service.process_next()
            assert "дождь" in (await turn_state(client, first["id"]))["reply"]
            assert backend.received == [
                ("Расскажи про дождь", None),
                ("А почему?", "thread-1"),
                ("Расскажи про снег", None),
            ]

    asyncio.run(scenario())


def test_lifespan_processes_turn_and_keeps_text_if_tts_fails(setup):
    class UnavailableTTS(FakeSpeech):
        async def synthesize(self, text):
            raise RuntimeError("Private provider details")

    service = wire_dialogue(setup, speech=UnavailableTTS())

    async def scenario():
        async with http_client(setup[0]) as client:
            session_id = await session(client)
            turn = await send_turn(client, session_id, "статус")
            async with service.lifespan(), asyncio.timeout(2):
                while True:
                    view = await turn_state(client, turn["id"])
                    if view["status"] == "completed":
                        break
                    await asyncio.sleep(0.01)
            assert view["reply"] and not view["audio_available"]
            assert view["error"] == "Текст готов. Не удалось озвучить ответ."

    asyncio.run(scenario())
