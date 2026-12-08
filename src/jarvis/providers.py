import asyncio
import ipaddress
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REPLY_CHARS = 16000
MAX_TOOL_CALLS = 32
_OUTPUT_TOKENS = 4096
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ENDPOINTS = {
    "openai_chat_completions": "/chat/completions",
    "openai_responses": "/responses",
    "anthropic_messages": "/messages",
}
_DIALECT_ALIASES = {
    "chat": "openai_chat_completions",
    "openai_chat": "openai_chat_completions",
    "chat_completions": "openai_chat_completions",
    "responses": "openai_responses",
    "anthropic": "anthropic_messages",
    "messages": "anthropic_messages",
}

type JSONObject = dict[str, Any]


class ProviderError(RuntimeError):
    """A safe summary of a provider request or protocol failure."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: JSONObject


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: JSONObject


@dataclass(frozen=True)
class Message:
    role: str
    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    native_items: tuple[JSONObject, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class ProviderReply:
    text: str
    calls: tuple[ToolCall, ...] = ()
    native_items: tuple[JSONObject, ...] = field(default=(), repr=False)

    def as_message(self) -> Message:
        return Message("assistant", self.text, self.calls, native_items=self.native_items)


def _object(value: Any) -> JSONObject:
    if not isinstance(value, dict):
        raise ProviderError("Provider returned an invalid object.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list) or len(value) > 256:
        raise ProviderError("Provider returned an invalid array.")
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise ProviderError("Provider returned an invalid string.")
    value.encode("utf-8")
    return value


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _encode_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _tool_arguments(arguments: Any) -> JSONObject:
    return _object(json.loads(_string(arguments), parse_constant=_reject_constant))


def _validated_call(identifier: Any, name: Any, arguments: JSONObject) -> ToolCall:
    identifier = _string(identifier)
    name = _string(name)
    _encode_json(arguments).encode("utf-8")
    if not (1 <= len(identifier) <= 256) or not _TOOL_NAME.fullmatch(name):
        raise ProviderError("Provider returned an invalid tool call.")
    return ToolCall(identifier, name, arguments)


def _reply(
    text: str, calls: list[ToolCall], native_items: tuple[JSONObject, ...] = ()
) -> ProviderReply:
    if len(calls) > MAX_TOOL_CALLS or len({call.id for call in calls}) != len(calls):
        raise ProviderError("Provider returned duplicate or excessive tool calls.")
    if not text.strip() and not calls:
        raise ProviderError("Provider returned no assistant text or tool calls.")
    return ProviderReply(text[:MAX_REPLY_CHARS], tuple(calls), native_items)


def _content_text(blocks: list[Any], *, text_type: str) -> str:
    parts = []
    for raw in blocks:
        block = _object(raw)
        kind = block.get("type")
        if kind == "refusal":
            raise ProviderError("Provider refused the request.")
        if kind != text_type:
            raise ProviderError("Provider returned an unsupported message block.")
        parts.append(_string(block.get("text")))
    return "\n".join(parts)


def _chat_inputs(messages: list[Message], system: str) -> list[JSONObject]:
    result: list[JSONObject] = [{"role": "system", "content": system}] if system else []
    for message in messages:
        entry: JSONObject = {"role": message.role, "content": message.text}
        if message.role == "tool":
            entry["tool_call_id"] = message.tool_call_id
        elif message.calls:
            entry["content"] = message.text or None
            entry["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": _encode_json(call.arguments)},
                }
                for call in message.calls
            ]
        result.append(entry)
    return result


def _chat_reply(body: JSONObject) -> ProviderReply:
    choices = _array(body.get("choices"))
    if not choices:
        raise ProviderError("Provider returned no chat completion choices.")
    choice = _object(choices[0])
    finish = choice.get("finish_reason")
    if finish not in (None, "stop", "tool_calls"):
        raise ProviderError("Provider chat completion was incomplete or refused.")
    message = _object(choice.get("message"))
    if message.get("role", "assistant") != "assistant" or message.get("refusal"):
        raise ProviderError("Provider did not return an assistant message.")
    content = message.get("content")
    text = (
        _content_text(_array(content), text_type="text")
        if isinstance(content, list)
        else (_string(content) if content is not None else "")
    )
    calls = []
    raw_calls = message.get("tool_calls")
    for raw in _array(raw_calls if raw_calls is not None else []):
        entry = _object(raw)
        if entry.get("type") != "function":
            raise ProviderError("Provider returned an unsupported tool call.")
        function = _object(entry.get("function"))
        calls.append(
            _validated_call(
                entry.get("id"), function.get("name"), _tool_arguments(function.get("arguments"))
            )
        )
    if finish == "tool_calls" and not calls:
        raise ProviderError("Provider did not return the announced chat tool calls.")
    return _reply(text, calls)


def _responses_inputs(messages: list[Message]) -> list[JSONObject]:
    result = []
    for message in messages:
        if message.role == "tool":
            result.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message.text,
                }
            )
        elif message.role == "assistant" and message.native_items:
            result.extend(message.native_items)
        else:
            if message.text:
                result.append({"role": message.role, "content": message.text})
            result.extend(
                {
                    "type": "function_call",
                    "call_id": call.id,
                    "name": call.name,
                    "arguments": _encode_json(call.arguments),
                }
                for call in message.calls
            )
    return result


def _responses_reply(body: JSONObject) -> ProviderReply:
    if body.get("status", "completed") != "completed" or body.get("error") is not None:
        raise ProviderError("Provider response did not complete successfully.")
    items = []
    texts = []
    calls = []
    for raw in _array(body.get("output")):
        item = _object(raw)
        if item.get("status") not in (None, "completed"):
            raise ProviderError("Provider returned an incomplete response item.")
        match item.get("type"):
            case "reasoning":
                # Reasoning stays opaque in the returned assistant message and is replayed as-is.
                pass
            case "message":
                if item.get("role", "assistant") != "assistant":
                    raise ProviderError("Provider did not return an assistant message.")
                texts.append(_content_text(_array(item.get("content")), text_type="output_text"))
            case "function_call":
                calls.append(
                    _validated_call(
                        item.get("call_id"),
                        item.get("name"),
                        _tool_arguments(item.get("arguments")),
                    )
                )
            case _:
                raise ProviderError("Provider returned an unsupported response item.")
        items.append(item)
    return _reply("\n".join(texts), calls, tuple(items))


def _anthropic_inputs(messages: list[Message]) -> list[JSONObject]:
    result: list[JSONObject] = []
    tool_output: list[JSONObject] | None = None
    for message in messages:
        if message.role == "tool":
            if tool_output is None:
                tool_output = []
                result.append({"role": "user", "content": tool_output})
            tool_output.append(
                {
                    "type": "tool_result",
                    "tool_use_id": message.tool_call_id,
                    "content": message.text,
                }
            )
            continue

        tool_output = None
        if message.role == "assistant" and message.native_items:
            content = list(message.native_items)
        else:
            content = [{"type": "text", "text": message.text}] if message.text else []
            content.extend(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
                for call in message.calls
            )
        result.append({"role": message.role, "content": content})
    return result


def _anthropic_reply(body: JSONObject) -> ProviderReply:
    stop = body.get("stop_reason")
    if stop not in (None, "end_turn", "tool_use", "stop_sequence"):
        raise ProviderError("Provider message was incomplete or refused.")
    if (
        body.get("role", "assistant") != "assistant"
        or body.get("type", "message") != "message"
        or body.get("error") is not None
    ):
        raise ProviderError("Provider did not return an assistant message.")
    blocks = []
    texts = []
    calls = []
    for raw in _array(body.get("content")):
        block = _object(raw)
        match block.get("type"):
            case "text":
                texts.append(_string(block.get("text")))
            case "tool_use":
                calls.append(
                    _validated_call(block.get("id"), block.get("name"), _object(block.get("input")))
                )
            case "thinking" | "redacted_thinking":
                pass
            case _:
                raise ProviderError("Provider returned an unsupported message block.")
        blocks.append(block)
    if stop == "tool_use" and not calls:
        raise ProviderError("Provider did not return the announced Messages tool calls.")
    return _reply("\n".join(texts), calls, tuple(blocks))


def _validate_history(messages: list[Message]) -> None:
    if not messages:
        raise ProviderError("A provider request needs at least one message.")
    pending = set()
    for message in messages:
        if message.role == "tool":
            if message.tool_call_id not in pending or message.calls or message.native_items:
                raise ProviderError("A tool result did not match a pending call.")
            pending.remove(message.tool_call_id)
            continue
        if pending:
            raise ProviderError("Every tool call needs a result before the next message.")
        if message.role not in ("user", "assistant") or message.tool_call_id is not None:
            raise ProviderError("Provider messages require a user, assistant, or tool role.")
        if not message.text.strip() and not message.calls:
            raise ProviderError("An empty provider message cannot be sent.")
        if message.role == "user" and (message.calls or message.native_items):
            raise ProviderError("User messages cannot contain provider tool items.")
        pending = {call.id for call in message.calls}
        if len(pending) != len(message.calls):
            raise ProviderError("A message contains duplicate tool calls.")
    if pending:
        raise ProviderError("Every tool call needs a result before the next message.")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint(base_url: str, path: str) -> str:
    try:
        url = httpx.URL(base_url)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise ProviderError("Provider base_url is invalid.") from None
    if (
        not url.host
        or url.userinfo
        or "?" in str(url)
        or "#" in str(url)
        or not (url.scheme == "https" or (url.scheme == "http" and _is_loopback(url.host)))
    ):
        raise ProviderError("Provider base_url must be HTTPS or loopback HTTP without credentials.")
    return f"{str(url).rstrip('/')}{path}"


class ProviderClient:
    def __init__(
        self,
        *,
        dialect: str,
        base_url: str,
        model: str,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 90,
    ) -> None:
        dialect = dialect.strip().lower().replace("-", "_")
        self.dialect = _DIALECT_ALIASES.get(dialect, dialect)
        if self.dialect not in _ENDPOINTS:
            raise ProviderError("Unknown provider dialect.")
        if not api_key or any(not 33 <= ord(char) <= 126 for char in api_key):
            raise ProviderError("Provider API key is missing or invalid.")
        if not model.strip() or not math.isfinite(timeout) or timeout <= 0:
            raise ProviderError("Provider model and positive timeout are required.")

        self.url = _endpoint(base_url, _ENDPOINTS[self.dialect])
        self.model = model
        self.transport = transport
        self.timeout = timeout
        self._headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if self.dialect == "anthropic_messages":
            self._headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        else:
            self._headers["Authorization"] = f"Bearer {api_key}"

    async def exchange(
        self, messages: list[Message], tools: list[ToolSpec] | None = None, *, system: str = ""
    ) -> ProviderReply:
        _validate_history(messages)
        tools = tools or []
        names = {tool.name for tool in tools}
        if len(names) != len(tools) or any(not _TOOL_NAME.fullmatch(name) for name in names):
            raise ProviderError("Provider tools must have unique, valid names.")

        try:
            payload = _encode_json(self._request(messages, tools, system)).encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            raise ProviderError("Provider request cannot be encoded.") from None
        if len(payload) > MAX_REQUEST_BYTES:
            raise ProviderError("Provider request exceeds the size limit.")

        response = await self._post(payload)
        try:
            body = _object(json.loads(response, parse_constant=_reject_constant))
            if self.dialect == "openai_chat_completions":
                reply = _chat_reply(body)
            elif self.dialect == "openai_responses":
                reply = _responses_reply(body)
            else:
                reply = _anthropic_reply(body)
        except (ValueError, TypeError, RecursionError):
            raise ProviderError("Provider returned malformed JSON.") from None
        if any(call.name not in names for call in reply.calls):
            raise ProviderError("Provider requested an unavailable tool.")
        return reply

    def _request(self, messages: list[Message], tools: list[ToolSpec], system: str) -> JSONObject:
        body: JSONObject = {"model": self.model}
        specs = [
            {"name": tool.name, "description": tool.description, "parameters": tool.parameters}
            for tool in tools
        ]
        if self.dialect == "openai_chat_completions":
            body.update(
                messages=_chat_inputs(messages, system),
                max_completion_tokens=_OUTPUT_TOKENS,
                store=False,
            )
            if specs:
                body["tools"] = [{"type": "function", "function": spec} for spec in specs]
        elif self.dialect == "openai_responses":
            body.update(
                input=_responses_inputs(messages),
                max_output_tokens=_OUTPUT_TOKENS,
                store=False,
                include=["reasoning.encrypted_content"],
            )
            if system:
                body["instructions"] = system
            if specs:
                body["tools"] = [{"type": "function", **spec, "strict": False} for spec in specs]
        else:
            body.update(messages=_anthropic_inputs(messages), max_tokens=_OUTPUT_TOKENS)
            if system:
                body["system"] = system
            if tools:
                body["tools"] = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.parameters,
                    }
                    for tool in tools
                ]
        return body

    async def _post(self, payload: bytes) -> bytes:
        result = bytearray()
        try:
            async with (
                asyncio.timeout(self.timeout),
                httpx.AsyncClient(
                    timeout=self.timeout,
                    transport=self.transport,
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
                client.stream("POST", self.url, headers=self._headers, content=payload) as response,
            ):
                if not response.is_success:
                    raise ProviderError(f"Provider returned HTTP {response.status_code}.")
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    if len(result) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ProviderError("Provider response exceeds the size limit.")
                    result.extend(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("Provider request timed out.") from None
        except httpx.HTTPError:
            raise ProviderError("Provider connection failed.") from None
        return bytes(result)
