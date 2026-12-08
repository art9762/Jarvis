import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from .core import NotificationKind, TaskNotification
from .storage import NotificationClaim, SQLiteStore

logger = logging.getLogger(__name__)
MAX_PRIVATE_CHAT_ID = 0xFF_FFFF_FFFF
MAX_REPLY_BYTES = 16384
REQUEST_TIMEOUT = 15
DELIVERY_LEASE = timedelta(seconds=45)
MIN_SEND_INTERVAL = timedelta(seconds=1)
CONFIG_RETRY = timedelta(minutes=15)

MESSAGES = {
    NotificationKind.SUCCEEDED: "Задача завершена.",
    NotificationKind.FAILED: "Задача завершилась с ошибкой.",
    NotificationKind.CANCELLED: "Задача отменена.",
    NotificationKind.INTERRUPTED: "Выполнение задачи прервано.",
    NotificationKind.DECISION_REQUIRED: "Для задачи требуется решение.",
}


@dataclass(frozen=True)
class Retry:
    reason: str
    delay: timedelta
    pause_queue: bool = False


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def _read_reply(response: httpx.Response) -> dict:
    if response.is_stream_consumed:
        reply = response.content
        if len(reply) > MAX_REPLY_BYTES:
            return {}
    else:
        reply = bytearray()
        async for chunk in response.aiter_raw():
            if len(reply) + len(chunk) > MAX_REPLY_BYTES:
                return {}
            reply.extend(chunk)
    try:
        data = json.loads(reply)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


class TelegramNotifier:
    """Deliver the local outbox to one configured Telegram private chat."""

    def __init__(
        self,
        store: SQLiteStore,
        transport: httpx.AsyncBaseTransport,
        *,
        token: str,
        chat_id: int,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) is None:
            raise ValueError("Invalid Telegram bot token format.")
        if type(chat_id) is not int or not 1 <= chat_id <= MAX_PRIVATE_CHAT_ID:
            raise ValueError("Set Telegram chat_id to the numeric ID of a private user.")
        self._endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._store = store
        self._transport = transport
        self._clock = clock

    def _claim(self) -> NotificationClaim | None:
        with self._store.transaction() as transaction:
            return transaction.claim_notification(self._clock(), DELIVERY_LEASE)

    def _finish(self, claim: NotificationClaim, retry: Retry | None) -> None:
        at = self._clock()
        with self._store.transaction() as transaction:
            if retry is None:
                transaction.finish_notification(
                    claim, delivered_at=at, pause_until=at + MIN_SEND_INTERVAL
                )
            else:
                deadline = at + retry.delay
                transaction.finish_notification(
                    claim,
                    retry_at=deadline,
                    last_error=retry.reason,
                    pause_until=deadline if retry.pause_queue else None,
                )

    async def deliver_once(self) -> bool:
        claim = await asyncio.to_thread(self._claim)
        if claim is None:
            return False
        retry = await self._send(claim.event, claim.attempts)
        await asyncio.to_thread(self._finish, claim, retry)
        if retry is not None:
            logger.warning("Telegram delivery delayed (%s).", retry.reason)
        return True

    async def run(self) -> None:
        while True:
            try:
                await self.deliver_once()
            except sqlite3.OperationalError:
                logger.warning("Telegram outbox database is temporarily unavailable.")
                await asyncio.sleep(5)
                continue
            await asyncio.sleep(MIN_SEND_INTERVAL.total_seconds())

    async def _send(self, event: TaskNotification, attempts: int) -> Retry | None:
        delay = timedelta(seconds=min(15 * 2 ** min(attempts - 1, 6), 900))
        request = httpx.Request(
            "POST",
            self._endpoint,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            json={"chat_id": self._chat_id, "text": f"{MESSAGES[event.kind]}\nID: {event.task_id}"},
        )
        # The token is in the URL, so use the transport without HTTPX's client request logger.
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with aclosing(await self._transport.handle_async_request(request)) as reply:
                    status = reply.status_code
                    body = await _read_reply(reply)
        except (httpx.TransportError, TimeoutError):
            return Retry("network_error", delay)

        if status == 429 or body.get("error_code") == 429:
            parameters = body.get("parameters")
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if type(retry_after) is int and 1 <= retry_after <= 31_536_000:
                delay = timedelta(seconds=retry_after)
            return Retry("rate_limit", delay, pause_queue=True)

        if status in {401, 403, 404} or body.get("error_code") in (401, 403, 404):
            return Retry("bot_or_chat_unavailable", CONFIG_RETRY, pause_queue=True)

        if 200 <= status < 300 and body.get("ok") is True:
            result = body.get("result")
            chat = result.get("chat") if isinstance(result, dict) else None
            if (
                isinstance(chat, dict)
                and chat.get("id") == self._chat_id
                and chat.get("type") == "private"
                and type(result.get("message_id")) is int
            ):
                return None
            return Retry("unconfirmed_recipient", delay)

        return Retry("telegram_error", delay)
