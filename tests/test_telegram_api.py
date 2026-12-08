import asyncio
import json

import httpx

from jarvis import api
from jarvis.config import Config, DeviceConfig, TelegramConfig


def test_api_lifespan_delivers_cancelled_task_to_telegram(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TELEGRAM_TOKEN", "12345:fixture-private")
    monkeypatch.setenv("JARVIS_DEVICE_TOKEN", "fixture-device")
    delivered = asyncio.Event()
    sent = []

    def receive(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        delivered.set()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(
        api.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(receive)
    )
    config = Config(
        database=tmp_path / "coordinator.sqlite",
        devices={"phone": DeviceConfig(token_env="JARVIS_DEVICE_TOKEN", projects={"demo"})},
        workers={},
        telegram=TelegramConfig(token_env="JARVIS_TELEGRAM_TOKEN", chat_id=12345),
    )

    async def scenario():
        app = api.create_app(config)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://jarvis.test",
                headers={"Authorization": "Bearer fixture-device"},
            ) as client,
        ):
            result = await client.post(
                "/api/v1/tasks", json={"project_id": "demo", "prompt": "private prompt"}
            )
            assert result.status_code == 202
            task_id = result.json()["id"]
            result = await client.post(f"/api/v1/tasks/{task_id}/cancel")
            assert result.json()["status"] == "cancelled"
            await asyncio.wait_for(delivered.wait(), timeout=5)
        assert sent[0]["chat_id"] == 12345
        assert task_id in sent[0]["text"]
        assert "private prompt" not in sent[0]["text"]

    asyncio.run(scenario())
