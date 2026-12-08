import asyncio
import socket
import sys

import pytest
import uvicorn

from jarvis.api import create_app
from jarvis.config import Config, DeviceConfig

pytest.importorskip("mcp")


def test_mcp_tools_over_stdio_against_a_live_coordinator(tmp_path, monkeypatch):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    monkeypatch.setenv("JARVIS_MCP_TEST", "fixture-mcp-secret")
    config = Config(
        database=tmp_path / "queue.sqlite",
        devices={"client": DeviceConfig(token_env="JARVIS_MCP_TEST", projects={"demo"})},
        workers={},
    )

    async def scenario():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address = f"http://127.0.0.1:{listener.getsockname()[1]}"
            coordinator = uvicorn.Server(
                uvicorn.Config(create_app(config), log_level="error", access_log=False)
            )
            web = asyncio.create_task(coordinator.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(20):
                    while not coordinator.started:
                        await asyncio.sleep(0.02)
                    start = StdioServerParameters(
                        command=sys.executable,
                        args=[
                            "-m",
                            "jarvis.mcp_server",
                            "--url",
                            address,
                            "--token-env",
                            "JARVIS_MCP_TEST",
                        ],
                        env={"JARVIS_MCP_TEST": "fixture-mcp-secret"},
                    )
                    async with stdio_client(start) as (receive, send):
                        async with ClientSession(receive, send) as session:
                            await session.initialize()
                            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                            assert set(tools) == {
                                "jarvis_create_task",
                                "jarvis_get_task",
                                "jarvis_list_tasks",
                                "jarvis_cancel_task",
                            }
                            assert tools["jarvis_get_task"].annotations.read_only_hint
                            data = {
                                "project_id": "demo",
                                "prompt": "fixture task",
                                "idempotency_key": "mcp-replay",
                            }
                            first = await session.call_tool("jarvis_create_task", data)
                            replay = await session.call_tool("jarvis_create_task", data)
                            assert not first.is_error and not replay.is_error
                            uid = first.structured_content["id"]
                            assert replay.structured_content["id"] == uid
                            task = await session.call_tool("jarvis_get_task", {"task_id": uid})
                            assert task.structured_content["status"] == "queued"
                            denied = await session.call_tool(
                                "jarvis_create_task", data | {"project_id": "restricted"}
                            )
                            assert denied.is_error and "HTTP 404" in denied.content[0].text
                            assert "fixture-mcp-secret" not in denied.content[0].text
                            final = await session.call_tool("jarvis_cancel_task", {"task_id": uid})
                            assert final.structured_content["status"] == "cancelled"
                            listing = await session.call_tool("jarvis_list_tasks", {})
                            assert [
                                entry["id"] for entry in listing.structured_content["result"]
                            ] == [uid]
            finally:
                coordinator.should_exit = True
                await asyncio.wait_for(web, timeout=5)

    asyncio.run(scenario())
