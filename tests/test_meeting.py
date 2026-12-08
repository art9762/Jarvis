import asyncio
import json
import sqlite3
from contextlib import closing
from typing import Annotated

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from jarvis.api import create_app
from jarvis.config import Config, DeviceConfig
from jarvis.core import Conflict, NotFound, Queue
from jarvis.dialogue_models import DialogueReply
from jarvis.meeting import MeetingService
from jarvis.meeting_api import meeting_router
from jarvis.meeting_models import MeetingInput, PlanContent
from jarvis.meeting_store import SQLiteMeetingStore
from jarvis.speech_wav import encode_wav
from jarvis.storage import SQLiteStore

BASE = "/api/v1/meetings"
OWNER = {"Authorization": "Bearer meeting-fixture-owner"}
OTHER = {"Authorization": "Bearer meeting-fixture-other"}
WAV = {"Content-Type": "audio/wav"}
DEMO = frozenset({"demo"})


def clip(sample):
    return encode_wav(sample.to_bytes(2, "little", signed=True) * 100)


ALICE_SAMPLE = clip(120)
BOB_SAMPLE = clip(240)
AMBIGUOUS_SAMPLE = clip(360)
ALICE_UTTERANCE = clip(480)


class SpeechFixture:
    def __init__(self):
        self.inputs = []

    async def transcribe(self, wav):
        self.inputs.append(wav)
        return "Нужно проверить сборку."

    async def synthesize(self, text):
        raise AssertionError("A meeting turn only requests transcription")


class SpeakerFixture:
    async def embed(self, wav):
        return {
            ALICE_SAMPLE: (1.0, 0.0),
            BOB_SAMPLE: (0.0, 1.0),
            AMBIGUOUS_SAMPLE: (0.7, 0.7),
            ALICE_UTTERANCE: (0.99, 0.05),
        }[wav]


class PlannerFixture:
    def __init__(self):
        self.output = ""
        self.prompts = []

    async def reply(self, text, thread_id):
        assert thread_id is None
        self.prompts.append(text)
        return DialogueReply(self.output)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MEETING_OWNER", "meeting-fixture-owner")
    monkeypatch.setenv("TEST_MEETING_OTHER", "meeting-fixture-other")
    path = tmp_path / "coordinator.sqlite3"
    app = FastAPI()

    @app.exception_handler(NotFound)
    async def not_found(request: Request, error: NotFound):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    return app, Queue(SQLiteStore(path), {}), path


def wire(setup, **options):
    app, queue, path = setup

    def device(authorization: Annotated[str | None, Header()] = None):
        if authorization == OWNER["Authorization"]:
            return "owner"
        if authorization == OTHER["Authorization"]:
            return "other"
        raise HTTPException(401, "Invalid token")

    service = MeetingService(
        queue=queue,
        store=SQLiteMeetingStore(path),
        projects_for=lambda _device: DEMO,
        **options,
    )
    app.include_router(meeting_router(service, device))
    return service


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://jarvis.test")


async def create(http, names=None):
    response = await http.post(
        BASE, headers=OWNER, json={"participants": names or ["Алиса", "Борис"]}
    )
    assert response.status_code == 201, response.text
    return response.json()


def plan_item(person, prompt="Проверь сборку.", project="demo"):
    return {"participant_id": person, "project_id": project, "prompt": prompt}


def test_participant_limit_and_device_isolation(setup):
    wire(setup)

    async def scenario():
        async with client(setup[0]) as http:
            assert (await http.post(BASE, json={"participants": ["Алиса"]})).status_code == 401
            for names in ([], ["А", "Б", "В", "Г"], ["Алиса", "  аЛиса  "], [" "]):
                assert (
                    await http.post(BASE, headers=OWNER, json={"participants": names})
                ).status_code == 422
            meeting = await create(http, ["  Алиса  "])
            path = f"{BASE}/{meeting['id']}"
            assert meeting["participants"][0]["name"] == "Алиса"
            assert (await http.get(path, headers=OWNER)).status_code == 200
            assert (await http.get(path, headers=OTHER)).status_code == 404
            assert (await http.get(f"{path}/turns", headers=OTHER)).status_code == 404
            response = await http.post(f"{path}/turns", headers=OTHER, json={"text": "private"})
            assert response.status_code == 404
            response = await http.post(
                f"{path}/guidance", headers=OTHER, json={"question": "private"}
            )
            assert response.status_code == 404

    asyncio.run(scenario())


def test_shared_wav_waits_for_uncertain_speaker_and_learns_once(setup):
    speech = SpeechFixture()
    wire(setup, speech=speech, embedder=SpeakerFixture())

    async def scenario():
        async with client(setup[0]) as http:
            meeting = await create(http)
            path = f"{BASE}/{meeting['id']}"
            alice, bob = [participant["id"] for participant in meeting["participants"]]

            async def enroll(person, sample):
                response = await http.post(
                    f"{path}/participants/{person}/samples", headers=OWNER | WAV, content=sample
                )
                assert response.status_code == 201, response.text
                return response.json()["samples"]

            assert await enroll(alice, ALICE_SAMPLE) == 1
            assert await enroll(alice, ALICE_SAMPLE) == 1

            before_bob = await http.post(
                f"{path}/turns", headers=OWNER | WAV, content=ALICE_UTTERANCE
            )
            assert before_bob.json()["speaker_source"] == "unassigned"
            assert await enroll(bob, BOB_SAMPLE) == 1

            headers = OWNER | WAV | {"Idempotency-Key": "clip-1"}
            result = await http.post(f"{path}/turns", headers=headers, content=ALICE_UTTERANCE)
            assert result.status_code == 201
            assert result.json()["speaker_source"] == "matched"
            assert result.json()["participant_id"] == alice

            ambiguous = await http.post(
                f"{path}/turns", headers=OWNER | WAV, content=AMBIGUOUS_SAMPLE
            )
            assert ambiguous.json()["participant_id"] is None
            assert ambiguous.json()["speaker_source"] == "unassigned"
            address = f"{path}/turns/{ambiguous.json()['id']}/assign"
            assert (
                await http.post(address, headers=OTHER, json={"participant_id": alice})
            ).status_code == 404
            for _ in range(2):
                assigned = await http.post(address, headers=OWNER, json={"participant_id": alice})
                assert assigned.json()["speaker_source"] == "manual"
                assert assigned.json()["participant_id"] == alice
            assert (
                await http.post(address, headers=OWNER, json={"participant_id": bob})
            ).status_code == 409
            participants = (await http.get(path, headers=OWNER)).json()["participants"]
            assert [person["samples"] for person in participants] == [2, 1]
            replay = await http.post(f"{path}/turns", headers=headers, content=ALICE_UTTERANCE)
            assert replay.json() == result.json()
            conflict = await http.post(f"{path}/turns", headers=headers, content=AMBIGUOUS_SAMPLE)
            assert conflict.status_code == 409
            assert len(speech.inputs) == 3
            with closing(sqlite3.connect(setup[2])) as db:
                columns = db.execute("PRAGMA table_info(meeting_turns)").fetchall()
            assert all(column[2] != "BLOB" for column in columns)

    asyncio.run(scenario())


def test_audio_input_contract_and_unavailable_recognition(setup):
    wire(setup)

    async def scenario():
        async with client(setup[0]) as http:
            meeting = await create(http)
            url = f"{BASE}/{meeting['id']}/turns"
            malicious = await http.post(url, headers=OWNER | WAV, content=ALICE_SAMPLE[:-1])
            assert malicious.status_code == 422
            unavailable = await http.post(url, headers=OWNER | WAV, content=ALICE_SAMPLE)
            assert unavailable.status_code == 503
            text = await http.post(url, headers=OWNER, json={"text": "Реплика без автора."})
            assert text.json()["speaker_source"] == "unassigned"

    asyncio.run(scenario())


def test_manual_plan_revision_and_concurrent_launch_are_fenced(setup):
    wire(setup)
    _, queue, _ = setup

    async def scenario():
        async with client(setup[0]) as http:
            meeting = await create(http)
            path = f"{BASE}/{meeting['id']}"
            alice, bob = [participant["id"] for participant in meeting["participants"]]
            first = {"base_revision": 0, "items": [plan_item(alice, "Исходная задача")]}
            rev1 = (await http.put(f"{path}/plan", headers=OWNER, json=first)).json()
            assert rev1["revision"] == 1
            old_launch = f"{path}/plan/items/{rev1['items'][0]['id']}/launch"
            assert (
                await http.post(old_launch, headers=OWNER, json={"revision": 1})
            ).status_code == 409
            assert not queue.list_tasks(DEMO)
            confirmed = await http.post(f"{path}/plan/confirm", headers=OWNER, json={"revision": 1})
            assert confirmed.json()["confirmed_at"]
            second = {"base_revision": 1, "items": [plan_item(bob, "Уточнённая задача")]}
            rev2 = (await http.put(f"{path}/plan", headers=OWNER, json=second)).json()
            assert rev2["revision"] == 2 and rev2["confirmed_at"] is None
            assert (await http.put(f"{path}/plan", headers=OWNER, json=second)).status_code == 409
            assert (
                await http.post(f"{path}/plan/confirm", headers=OWNER, json={"revision": 1})
            ).status_code == 409
            assert (
                await http.post(old_launch, headers=OWNER, json={"revision": 1})
            ).status_code == 409
            confirm = await http.post(f"{path}/plan/confirm", headers=OWNER, json={"revision": 2})
            assert confirm.json()["confirmed_at"] and not queue.list_tasks(DEMO)
            url = f"{path}/plan/items/{rev2['items'][0]['id']}/launch"
            assert (await http.post(url, headers=OTHER, json={"revision": 2})).status_code == 404
            launches = await asyncio.gather(
                *(http.post(url, headers=OWNER, json={"revision": 2}) for _ in range(5))
            )
            assert all(launch.status_code == 202 for launch in launches)
            ids = {launch.json()["id"] for launch in launches}
            assert len(ids) == 1
            task = queue.list_tasks(DEMO)[0]
            assert task.id in ids and task.prompt == "Уточнённая задача"
            assert (await http.get(f"{path}/plan", headers=OWNER)).json()["items"][0][
                "task_id"
            ] == task.id
            assert (await http.get(f"{path}/plan?revision=1", headers=OWNER)).json()[
                "revision"
            ] == 1

    asyncio.run(scenario())


def test_launch_recovery_reuses_task_after_process_restart(setup):
    service = wire(setup)
    _, queue, path = setup
    meeting = service.create("owner", MeetingInput(participants=["Алиса"]))
    draft = service.edit_plan(
        "owner",
        meeting.id,
        0,
        PlanContent(items=[plan_item(meeting.participants[0].id)]),
    )
    service.confirm("owner", meeting.id, draft.revision)
    item = service.store.reserve_launch(
        "owner", meeting.id, draft.revision, draft.items[0].id, DEMO
    )
    original = queue.create_task(
        "\0meeting:owner",
        item.project_id,
        item.prompt,
        f"{meeting.id}:{draft.revision}:{item.id}",
    )
    reopened = MeetingService(
        queue=queue, store=SQLiteMeetingStore(path), projects_for=lambda _: DEMO
    )
    assert reopened.launch("owner", meeting.id, draft.revision, item.id).id == original.id
    assert [task.id for task in queue.list_tasks(DEMO)] == [original.id]
    assert reopened.plan("owner", meeting.id, None).items[0].task_id == original.id


def test_draft_is_strict_and_owner_must_resolve_speakers_before_confirm(setup):
    planner = PlannerFixture()
    wire(setup, planner=planner)

    async def scenario():
        async with client(setup[0]) as http:
            meeting = await create(http)
            address = f"{BASE}/{meeting['id']}"
            alice = meeting["participants"][0]["id"]
            turn = await http.post(
                f"{address}/turns", headers=OWNER, json={"text": "Сделаем тесты."}
            )
            endpoint = f"{address}/plan/draft"
            body = {"base_revision": 0}
            assert (await http.post(endpoint, headers=OWNER, json=body)).status_code == 409
            assert not planner.prompts
            assign = await http.post(
                f"{address}/turns/{turn.json()['id']}/assign",
                headers=OWNER,
                json={"participant_id": alice},
            )
            assert assign.status_code == 200
            planner.output = "```json\n{}\n```"
            assert (await http.post(endpoint, headers=OWNER, json=body)).status_code == 502
            planner.output = json.dumps({"items": [plan_item(alice, project="unknown")]})
            assert (await http.post(endpoint, headers=OWNER, json=body)).status_code == 502
            planner.output = json.dumps({"items": [plan_item(alice)]})
            made = await http.post(endpoint, headers=OWNER, json=body)
            assert made.status_code == 201 and made.json()["revision"] == 1
            assert "Сделаем тесты." in planner.prompts[-1]
            await http.post(f"{address}/turns", headers=OWNER, json={"text": "А кто проверит?"})
            confirm = await http.post(
                f"{address}/plan/confirm", headers=OWNER, json={"revision": 1}
            )
            assert confirm.status_code == 409
            planner.output = "Согласуйте, кто отвечает за проверку."
            guidance = await http.post(
                f"{address}/guidance", headers=OWNER, json={"question": "Что уточнить?"}
            )
            assert guidance.json()["reply"] == planner.output
            assert not setup[1].list_tasks(DEMO)

    asyncio.run(scenario())


def test_sherpa_adapter_feeds_normalized_pcm_and_flushes(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from jarvis.meeting_speaker import SherpaSpeakerEmbedder

    path = tmp_path / "model.onnx"
    path.touch()
    calls = []

    class ConfigFixture:
        def __init__(self, **options):
            assert options["model"] == str(path)
            assert options["provider"] == "cpu"

        def validate(self):
            return True

    class StreamFixture:
        def accept_waveform(self, *, sample_rate, waveform):
            assert sample_rate == 16000
            assert list(waveform) == [-1.0, 0.5]
            calls.append("samples")

        def input_finished(self):
            calls.append("finished")

    class ExtractorFixture:
        def __init__(self, configuration):
            assert isinstance(configuration, ConfigFixture)
            calls.append("loaded")

        def create_stream(self):
            return StreamFixture()

        def is_ready(self, stream):
            return calls[-1] == "finished"

        def compute(self, stream):
            return (1.0, 2.0)

    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        SimpleNamespace(
            SpeakerEmbeddingExtractorConfig=ConfigFixture,
            SpeakerEmbeddingExtractor=ExtractorFixture,
        ),
    )
    adapter = SherpaSpeakerEmbedder(path)
    wave = encode_wav(b"\x00\x80\x00\x40")
    assert asyncio.run(adapter.embed(wave)) == (1.0, 2.0)
    assert asyncio.run(adapter.embed(wave)) == (1.0, 2.0)
    assert calls == ["loaded", "samples", "finished", "samples", "finished"]


def test_coordinator_exposes_meeting_api(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MEETING_OWNER", "meeting-fixture-owner")
    config = Config(
        database=tmp_path / "api.sqlite",
        devices={"owner": DeviceConfig(token_env="TEST_MEETING_OWNER", projects=DEMO)},
        workers={},
    )

    async def scenario():
        async with client(create_app(config)) as web:
            assert (await web.post(BASE, json={"participants": ["Alice"]})).status_code == 401
            created = await web.post(BASE, headers=OWNER, json={"participants": ["Alice", "Bob"]})
            assert created.status_code == 201
            assert len(created.json()["participants"]) == 2

    asyncio.run(scenario())
