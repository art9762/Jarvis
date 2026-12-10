import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from .core import TERMINAL_STATUSES, NotFound, Queue, Task, TaskStatus
from .dialogue_models import (
    DialogueBackend,
    DialogueStore,
    InputType,
    PendingTask,
    SessionState,
    SessionView,
    Speech,
    TurnClaim,
    TurnReply,
    TurnStatus,
    TurnView,
)
from .dialogue_models import DialogueReply as DialogueReply
from .speech_wav import MAX_OUTPUT_SECONDS, validate_wav

MAX_TEXT_LENGTH = 32000
logger = logging.getLogger(__name__)

_WAKE_PREFIX = re.compile(r"^(?:джарвис|jarvis)(?:[,.!?:]\s*|\s+|$)", re.IGNORECASE)
_TASK_ID = r"[0-9a-f-]{6,36}"
_STATUS = re.compile(
    rf"^(?:(?:покажи|проверь|скажи|узнай) )?статус(?: задач[аи]?)?(?: (?P<id>{_TASK_ID}))?$"
)
_CANCEL = re.compile(rf"^(?:отмени|останови) (?:(?:фоновую )?задачу(?: |$))?(?P<id>{_TASK_ID})?$")
_PROPOSE = re.compile(
    r"^(?:создай|поставь|запусти) задачу(?:\s+([^:\n]+?))?\s*:\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_BUILD = re.compile(r"^собери(?: проект)?(?:\s+([\w.-]+))?$", re.IGNORECASE)
_CONFIRM = frozenset({"да", "подтверждаю", "подтверждаю задачу"})
_REJECT = frozenset({"нет", "отклони предложение", "не создавай задачу"})
_TASK_LABELS = {
    TaskStatus.QUEUED: "в очереди",
    TaskStatus.ASSIGNED: "назначена исполнителю",
    TaskStatus.RUNNING: "выполняется",
    TaskStatus.CANCEL_REQUESTED: "отмена запрошена",
    TaskStatus.SUCCEEDED: "выполнена",
    TaskStatus.FAILED: "завершилась ошибкой",
    TaskStatus.CANCELLED: "отменена",
    TaskStatus.INTERRUPTED: "прервана",
}
_OFFLINE_REPLY = (
    "Могу проверить статус, отменить задачу или подготовить новую. "
    "Например, скажите «статус задач»."
)


def _project_id(spoken: str, allowed: frozenset[str]) -> str | None:
    spoken = spoken.strip()
    if spoken in allowed:
        return spoken
    matches = [project for project in allowed if project.casefold() == spoken.casefold()]
    return matches[0] if len(matches) == 1 else None


def _choose_project(allowed: frozenset[str]) -> str:
    if not allowed:
        return "У этого устройства нет доступных проектов."
    projects = ", ".join(sorted(allowed))
    return f"Укажите проект. Доступные проекты — {projects}."


def _propose(project_id: str, prompt: str) -> str:
    preview = prompt[:237].rstrip() + "…" if len(prompt) > 240 else prompt
    return f"Создать в проекте {project_id} задачу «{preview}»? Ответьте «да» или «нет»."


def _task_list(tasks: list[Task]) -> str:
    return ". ".join(
        f"{task.project_id} {task.id[:8]} — {_TASK_LABELS[task.status]}" for task in tasks[:5]
    )


class DialogueService:
    def __init__(
        self,
        *,
        queue: Queue,
        store: DialogueStore,
        projects_for: Callable[[str], frozenset[str]],
        speech: Speech | None = None,
        backend: DialogueBackend | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.queue = queue
        self.store = store
        self.projects_for = projects_for
        self.speech = speech
        self.backend = backend
        self.timeout_seconds = timeout_seconds

    def create_session(self, device_id: str, project_id: str | None) -> SessionView:
        projects = self.projects_for(device_id)
        if project_id is not None and project_id not in projects:
            raise NotFound("Unknown project.")
        if project_id is None and len(projects) == 1:
            project_id = next(iter(projects))
        return self.store.create_session(device_id, project_id)

    def submit_turn(
        self, device_id: str, session_id: str, content: str | bytes, key: str | None
    ) -> TurnView:
        return self.store.create_turn(device_id, session_id, content, key)

    def get_turn(self, device_id: str, turn_id: str) -> TurnView:
        return self.store.get_turn(device_id, turn_id)

    def get_audio(self, device_id: str, turn_id: str) -> bytes:
        return self.store.get_audio(device_id, turn_id)

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        worker = asyncio.create_task(self._process_pending())
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def _process_pending(self) -> None:
        while True:
            try:
                if await self.process_next():
                    continue
            except Exception as error:
                logger.warning("Dialogue processing will retry (%s)", type(error).__name__)
            await asyncio.sleep(0.2)

    async def process_next(self) -> bool:
        lease_seconds = 3 * self.timeout_seconds + 40
        claim = await asyncio.to_thread(self.store.claim, lease_seconds)
        if claim is None:
            return False
        try:
            await self._process(claim)
        except asyncio.CancelledError:
            await asyncio.to_thread(self.store.release, claim)
            raise
        return True

    async def _process(self, claim: TurnClaim) -> None:
        text = claim.turn.text
        reply_text = claim.turn.reply
        if text is None:
            if self.speech is None or claim.input_audio is None:
                await asyncio.to_thread(
                    self.store.finish, claim, TurnStatus.FAILED, error="Распознавание недоступно."
                )
                return
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    text = (await self.speech.transcribe(claim.input_audio)).strip()
                if not text or len(text) > MAX_TEXT_LENGTH:
                    raise ValueError("Invalid speech transcription")
            except Exception:
                await asyncio.to_thread(
                    self.store.finish,
                    claim,
                    TurnStatus.FAILED,
                    error="Не удалось распознать реплику.",
                )
                return
            if not await asyncio.to_thread(self.store.save_transcript, claim, text):
                return

        if reply_text is None:
            reply = await self._reply(text, claim)
            if reply is None or not await asyncio.to_thread(self.store.save_reply, claim, reply):
                return
            reply_text = reply.text

        audio = None
        error = None
        if self.speech is not None:
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    audio = await self.speech.synthesize(reply_text)
                validate_wav(audio, max_seconds=MAX_OUTPUT_SECONDS)
            except Exception:
                audio = None
                error = "Текст готов. Не удалось озвучить ответ."
        await asyncio.to_thread(
            self.store.finish, claim, TurnStatus.COMPLETED, audio=audio, error=error
        )

    async def _reply(self, text: str, claim: TurnClaim) -> TurnReply | None:
        session = claim.session
        sentence = _WAKE_PREFIX.sub("", text.strip()).strip()
        command = " ".join(sentence.strip(" .!?").split()).casefold()
        projects = self.projects_for(session.device_id)
        pending = session.pending
        if not command:
            return TurnReply("Слушаю.", session.thread_id, pending)

        status_command = command
        if claim.turn.input_type == InputType.AUDIO:
            status_command = " ".join(command.replace(",", " ").split())
            status_command = re.sub(r"\bза дач\b", "задач", status_command)
        status = _STATUS.fullmatch(status_command)
        if status or status_command in {"задачи", "какие задачи"}:
            query = status["id"] if status else None
            response, linked_id = await asyncio.to_thread(self._task_status, projects, query)
            return TurnReply(response, session.thread_id, pending, linked_id)

        cancel = _CANCEL.fullmatch(command)
        if cancel or claim.cancel_target_id is not None:
            return await self._cancel_task(projects, cancel["id"] if cancel else None, claim)

        if pending is not None and command in _REJECT:
            return TurnReply("Предложение отклонено.", session.thread_id, None)

        if pending is not None and command in _CONFIRM:
            if pending.project_id is None:
                return TurnReply(_choose_project(projects), session.thread_id, pending)
            if pending.project_id not in projects:
                return TurnReply("Устройство потеряло доступ к проекту.", session.thread_id, None)
            # Isolate server-generated replay keys from client-supplied task keys.
            task = await asyncio.to_thread(
                self.queue.create_task,
                "\0dialogue:" + session.device_id,
                pending.project_id,
                pending.prompt,
                claim.turn.id,
            )
            return TurnReply(f"Задача {task.id[:8]} поставлена.", session.thread_id, None, task.id)

        proposal = _PROPOSE.fullmatch(sentence)
        build = _BUILD.fullmatch(sentence.strip(" .!?"))
        if proposal or build:
            spoken_id = proposal[1] if proposal else build[1]
            prompt = proposal[2].strip() if proposal else "Собери проект."
            if not prompt:
                return TurnReply("Уточните, что нужно сделать.", session.thread_id, pending)
            project_id = self._proposal_project(spoken_id, session, projects)
            pending_task = PendingTask(project_id, prompt) if projects else None
            if project_id is None:
                return TurnReply(_choose_project(projects), session.thread_id, pending_task)
            return TurnReply(_propose(project_id, prompt), session.thread_id, pending_task)

        if pending is not None and pending.project_id is None:
            project_id = _project_id(command.removeprefix("проект "), projects)
            if project_id is not None:
                return TurnReply(
                    _propose(project_id, pending.prompt),
                    session.thread_id,
                    PendingTask(project_id, pending.prompt),
                )

        if self.backend is not None:
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    model_reply = await self.backend.reply(sentence, session.thread_id)
                reply = model_reply.text.strip()
                if reply:
                    return TurnReply(
                        reply[:MAX_TEXT_LENGTH], model_reply.thread_id or session.thread_id, pending
                    )
            except Exception as error:
                logger.warning("Dialogue backend unavailable (%s)", type(error).__name__)
        return TurnReply(_OFFLINE_REPLY, session.thread_id, pending)

    def _proposal_project(
        self, spoken_id: str | None, session: SessionState, projects: frozenset[str]
    ) -> str | None:
        if spoken_id is not None:
            return _project_id(spoken_id, projects)
        default_project = session.view.project_id
        return default_project if default_project in projects else None

    def _task_status(self, projects: frozenset[str], query: str | None) -> tuple[str, str | None]:
        tasks = self.queue.list_tasks(projects)
        if query is None:
            if not tasks:
                return "В доступных проектах задач нет.", None
            links = tasks[0].id if len(tasks) == 1 else None
            return f"Последние задачи. {_task_list(tasks)}.", links
        matches = [task for task in tasks if task.id.startswith(query)]
        if not matches:
            return "Задача с таким идентификатором не найдена.", None
        if len(matches) > 1:
            return "Укажите более длинную часть идентификатора.", None
        task = matches[0]
        return f"Задача {task.id[:8]} {_TASK_LABELS[task.status]}.", task.id

    async def _cancel_task(
        self, projects: frozenset[str], query: str | None, claim: TurnClaim
    ) -> TurnReply | None:
        session = claim.session
        target_id = claim.cancel_target_id
        if target_id is None:
            tasks = await asyncio.to_thread(self.queue.list_tasks, projects)
            matches = (
                [task for task in tasks if task.id.startswith(query)]
                if query
                else [task for task in tasks if task.status not in TERMINAL_STATUSES]
            )
            if not matches:
                message = (
                    "Задача с таким идентификатором не найдена." if query else "Активных задач нет."
                )
                return TurnReply(message, session.thread_id, session.pending)
            if len(matches) > 1:
                return TurnReply(
                    f"Уточните идентификатор. {_task_list(matches)}.",
                    session.thread_id,
                    session.pending,
                )
            target_id = matches[0].id
            if not await asyncio.to_thread(self.store.save_cancel_target, claim, target_id):
                return None

        try:
            task = await asyncio.to_thread(self.queue.cancel_task, target_id, projects)
        except NotFound:
            return TurnReply("Задача недоступна.", session.thread_id, session.pending)
        return TurnReply(
            f"Задача {task.id[:8]} {_TASK_LABELS[task.status]}.",
            session.thread_id,
            session.pending,
            task.id,
        )
