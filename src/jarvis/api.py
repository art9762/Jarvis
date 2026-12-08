from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import Config, read_token
from .core import (
    PROTOCOL_VERSION,
    Assignment,
    Conflict,
    NotFound,
    Queue,
    Report,
    Task,
    TaskStatus,
    WorkerSpec,
)
from .storage import SQLiteStore


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=32000)

    @field_validator("prompt")
    @classmethod
    def reject_blank_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Prompt is blank")
        return value


class WorkerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol_version: int = Field(strict=True)


class AttemptRequest(WorkerRequest):
    claim_id: UUID


class FinishRequest(AttemptRequest):
    status: TaskStatus
    report: Report


def verify_protocol(request: WorkerRequest) -> None:
    if request.protocol_version != PROTOCOL_VERSION:
        raise HTTPException(409, f"Worker protocol version {PROTOCOL_VERSION} required")


def create_app(config: Config) -> FastAPI:
    devices = {name: read_token(device.token_env) for name, device in config.devices.items()}
    workers = {name: read_token(worker.token_env) for name, worker in config.workers.items()}
    all_tokens = [*devices.values(), *workers.values()]
    if len(all_tokens) != len(set(all_tokens)):
        raise ValueError("Use a different token for each device and worker")

    queue = Queue(
        SQLiteStore(config.database),
        {
            name: WorkerSpec(projects=frozenset(worker.projects), rating=worker.rating)
            for name, worker in config.workers.items()
        },
        heartbeat_ttl=config.heartbeat_ttl,
    )
    app = FastAPI(title="Jarvis", version="0.1.0-alpha.1")
    bearer = HTTPBearer(auto_error=False)

    def authenticate(tokens: dict[str, str]):
        def identify(
            credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
        ) -> str:
            if credentials and credentials.credentials.isascii():
                for identity, token in tokens.items():
                    if compare_digest(credentials.credentials, token):
                        return identity
            raise HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})

        return identify

    device_identity = authenticate(devices)
    worker_identity = authenticate(workers)

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/api/v1/tasks", status_code=202)
    def create_task(
        data: TaskInput,
        device_id: Annotated[str, Depends(device_identity)],
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=256)] = None,
    ) -> Task:
        if data.project_id not in config.devices[device_id].projects:
            raise HTTPException(404, "Unknown project")
        return queue.create_task(device_id, data.project_id, data.prompt, idempotency_key)

    @app.get("/api/v1/tasks")
    def list_tasks(device_id: Annotated[str, Depends(device_identity)]) -> list[Task]:
        return queue.list_tasks(config.devices[device_id].projects)

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: str, device_id: Annotated[str, Depends(device_identity)]) -> Task:
        return queue.get_task(task_id, config.devices[device_id].projects)

    @app.post("/api/v1/tasks/{task_id}/cancel")
    def cancel_task(task_id: str, device_id: Annotated[str, Depends(device_identity)]) -> Task:
        return queue.cancel_task(task_id, config.devices[device_id].projects)

    @app.post("/worker/v1/poll", include_in_schema=False)
    def poll(
        data: WorkerRequest, worker_id: Annotated[str, Depends(worker_identity)]
    ) -> Assignment | None:
        verify_protocol(data)
        return queue.poll_worker(worker_id)

    @app.post("/worker/v1/attempts/{attempt_id}/start", include_in_schema=False)
    def start(
        attempt_id: str, data: AttemptRequest, worker_id: Annotated[str, Depends(worker_identity)]
    ) -> Assignment:
        verify_protocol(data)
        return queue.start_attempt(worker_id, attempt_id, str(data.claim_id))

    @app.post("/worker/v1/attempts/{attempt_id}/finish", include_in_schema=False)
    def finish(
        attempt_id: str, data: FinishRequest, worker_id: Annotated[str, Depends(worker_identity)]
    ) -> Task:
        verify_protocol(data)
        return queue.finish_attempt(
            worker_id, attempt_id, str(data.claim_id), data.status, data.report
        )

    return app
