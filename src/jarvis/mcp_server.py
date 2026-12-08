from __future__ import annotations

import argparse
import ssl
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import Field, TypeAdapter, ValidationError

from .cli import loopback
from .config import load_environment, read_token
from .core import Task

if TYPE_CHECKING:
    from mcp.server import MCPServer

TASKS = TypeAdapter(list[Task])


def create_mcp(
    origin: str,
    token: str,
    *,
    verify: ssl.SSLContext | bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    url = urlsplit(origin)
    if url.scheme != "https" and not (url.scheme == "http" and loopback(url.hostname)):
        raise ValueError("The coordinator URL requires HTTPS outside loopback")
    if (
        not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("Use the coordinator origin as --url")

    app = MCPServer(
        "Jarvis",
        instructions="Use the Jarvis task tools when the user asks to manage a project task.",
        log_level="WARNING",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    async def request(method: str, path: str, **kwargs: object) -> httpx.Response:
        try:
            async with httpx.AsyncClient(
                base_url=origin,
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
                verify=verify,
                trust_env=False,
                transport=transport,
            ) as client:
                response = await client.request(method, f"/api/v1/tasks{path}", **kwargs)
                response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise ToolError(
                f"Jarvis rejected the request (HTTP {error.response.status_code})."
            ) from None
        except httpx.RequestError:
            raise ToolError("Could not reach the Jarvis coordinator.") from None
        return response

    def read_task(response: httpx.Response) -> Task:
        try:
            return Task.model_validate_json(response.content)
        except ValidationError:
            raise ToolError("Jarvis returned an invalid task response.") from None

    @app.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        )
    )
    async def jarvis_create_task(
        project_id: Annotated[str, Field(min_length=1, max_length=128)],
        prompt: Annotated[str, Field(min_length=1, max_length=32000)],
        idempotency_key: Annotated[str, Field(min_length=1, max_length=256)],
    ) -> Task:
        """Queue a project task at the user's request. Reuse the same idempotency key on retry."""
        response = await request(
            "POST",
            "",
            json={"project_id": project_id, "prompt": prompt},
            headers={"Idempotency-Key": idempotency_key},
        )
        return read_task(response)

    @app.tool(annotations=read_only)
    async def jarvis_get_task(task_id: UUID) -> Task:
        """Read the status and any local execution report for a Jarvis task."""
        return read_task(await request("GET", f"/{task_id}"))

    @app.tool(annotations=read_only)
    async def jarvis_list_tasks() -> list[Task]:
        """List tasks in the projects accessible to the Jarvis device token."""
        response = await request("GET", "")
        try:
            return TASKS.validate_json(response.content)
        except ValidationError:
            raise ToolError("Jarvis returned an invalid task list.") from None

    @app.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
        )
    )
    async def jarvis_cancel_task(task_id: UUID) -> Task:
        """Request cancellation of a Jarvis task. The coordinator reports actual completion."""
        return read_task(await request("POST", f"/{task_id}/cancel"))

    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="jarvis-mcp")
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--token-env", default="JARVIS_MCP_TOKEN")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--ca-cert", type=Path)
    args = parser.parse_args()
    try:
        if args.env_file is not None:
            load_environment(args.env_file)
        verify = ssl.create_default_context(cafile=args.ca_cert) if args.ca_cert else True
        server = create_mcp(args.url, read_token(args.token_env), verify=verify)
    except ModuleNotFoundError:
        parser.exit(1, "jarvis-mcp: install Jarvis with the mcp extra\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"jarvis-mcp: {error}\n")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
