import asyncio

import httpx
from fastapi import FastAPI

from jarvis.api import create_app
from jarvis.config import Config, DeviceConfig
from jarvis.panel import panel_router


def test_panel_serves_only_known_same_origin_assets():
    app = FastAPI()
    app.include_router(panel_router())

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            redirect = await client.get("/panel", follow_redirects=False)
            assert redirect.status_code == 307
            assert redirect.headers["location"] == "/panel/"
            for name, mime in {
                "": "text/html",
                "panel.css": "text/css",
                "panel.js": "text/javascript",
                "mark.png": "image/png",
            }.items():
                response = await client.get(f"/panel/{name}")
                assert response.status_code == 200
                assert response.headers["content-type"].startswith(mime)
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-content-type-options"] == "nosniff"
                assert response.headers["referrer-policy"] == "no-referrer"
                policy = response.headers["content-security-policy"]
                assert "default-src 'none'" in policy
                assert "connect-src 'self'" in policy
                assert "frame-ancestors 'none'" in policy
            page = (await client.get("/panel/")).text
            assert 'src="/panel/panel.js"' in page
            assert 'href="/panel/panel.css"' in page
            assert 'type="password"' in page
            assert "https://" not in page
            assert (await client.get("/panel/settings.toml")).status_code == 404
            assert (await client.get("/panel/%2e%2e%2fconfig.py")).status_code == 404

    asyncio.run(scenario())


def test_panel_does_not_change_device_auth_or_task_api(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_PANEL_TEST_DEVICE", "fixture-token")
    app = create_app(
        Config(
            database=tmp_path / "tasks.sqlite3",
            devices={
                "panel": DeviceConfig(token_env="JARVIS_PANEL_TEST_DEVICE", projects={"demo"})
            },
            workers={},
        )
    )
    app.include_router(panel_router())

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            page = await client.get("/panel/")
            assert page.status_code == 200
            assert "fixture-token" not in page.text
            assert (await client.get("/api/v1/tasks")).status_code == 401
            device = {
                "Authorization": "Bearer fixture-token",
                "Idempotency-Key": "panel-create-once",
            }
            task = {"project_id": "demo", "prompt": "Check packaging"}
            created = await client.post("/api/v1/tasks", headers=device, json=task)
            repeated = await client.post("/api/v1/tasks", headers=device, json=task)
            assert created.status_code == repeated.status_code == 202
            assert repeated.json()["id"] == created.json()["id"]
            assert "/panel/" not in (await client.get("/openapi.json")).json()["paths"]

    asyncio.run(scenario())
