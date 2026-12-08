import asyncio
import json

import httpx
import pytest

from jarvis import providers
from jarvis.providers import Message, ProviderClient, ProviderError, ToolCall, ToolSpec

KEY = "fixture-secret-key"
BASE_URL = "https://provider.invalid/proxy/v1"
MODEL = "test-model"
SYSTEM = "Use the supplied project tools."
READ = ToolSpec(
    "read_text",
    "Read a file in the worktree.",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    },
)
WRITE = ToolSpec(
    "write_text",
    "Write text in the worktree.",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
        "required": ["path", "text"],
        "additionalProperties": False,
    },
)


def provider(dialect, handler, **overrides):
    options = dict(
        dialect=dialect,
        base_url=BASE_URL,
        model=MODEL,
        api_key=KEY,
        transport=httpx.MockTransport(handler),
    )
    return ProviderClient(**(options | overrides))


def assert_request(request, path, *, anthropic=False):
    assert request.method == "POST"
    assert request.url == httpx.URL(BASE_URL + path)
    assert request.headers["content-type"] == "application/json"
    if anthropic:
        assert request.headers["x-api-key"] == KEY
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers
    else:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert "x-api-key" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == MODEL and KEY not in request.content.decode()
    return body


def chat_response(text=None, calls=(), *, finish=None):
    return {
        "choices": [
            {
                "finish_reason": finish or ("tool_calls" if calls else "stop"),
                "message": {
                    "role": "assistant",
                    "content": text,
                    "tool_calls": list(calls),
                },
            }
        ]
    }


def chat_call(identifier, name, arguments):
    return {
        "type": "function",
        "id": identifier,
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def test_chat_exchange_with_tool_result():
    requests = []

    def handler(request):
        body = assert_request(request, "/chat/completions")
        requests.append(body)
        assert body["store"] is False
        assert body["messages"][:2] == [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "Read the README."},
        ]
        assert body["tools"][0] == {
            "type": "function",
            "function": {
                "name": READ.name,
                "description": READ.description,
                "parameters": READ.parameters,
            },
        }
        if len(requests) == 1:
            return httpx.Response(
                200, json=chat_response(calls=(chat_call("read-1", READ.name, {"path": "README"}),))
            )
        assistant, result = body["messages"][-2:]
        assert assistant["role"] == "assistant" and assistant["content"] is None
        assert assistant["tool_calls"][0]["id"] == "read-1"
        assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"path": "README"}
        assert result == {"role": "tool", "tool_call_id": "read-1", "content": "Example"}
        return httpx.Response(200, json=chat_response("Read the file."))

    async def scenario():
        client = provider("openai-chat-completions", handler)
        history = [Message("user", "Read the README.")]
        reply = await client.exchange(history, [READ], system=SYSTEM)
        assert reply.calls == (ToolCall("read-1", READ.name, {"path": "README"}),)
        history.extend([reply.as_message(), Message("tool", "Example", tool_call_id="read-1")])
        complete = await client.exchange(history, [READ], system=SYSTEM)
        assert complete.text == "Read the file." and not complete.calls

    asyncio.run(scenario())
    assert len(requests) == 2


def test_responses_replays_reasoning_and_successive_tool_results():
    reasoning = {
        "type": "reasoning",
        "id": "reason-1",
        "encrypted_content": "opaque-encrypted-reasoning",
        "summary": [],
    }
    first_call = {
        "type": "function_call",
        "id": "item-1",
        "call_id": "call-1",
        "name": READ.name,
        "arguments": '{"path":"README"}',
        "status": "completed",
    }
    second_call = {
        "type": "function_call",
        "id": "item-2",
        "call_id": "call-2",
        "name": WRITE.name,
        "arguments": '{"path":"result.txt","text":"Example"}',
        "status": "completed",
    }
    final_text = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Saved result.txt.", "annotations": []}],
    }
    requests = []

    def handler(request):
        body = assert_request(request, "/responses")
        requests.append(body)
        assert body["store"] is False and "previous_response_id" not in body
        assert body["include"] == ["reasoning.encrypted_content"]
        assert body["instructions"] == SYSTEM
        assert body["tools"][0]["type"] == "function"
        assert body["tools"][0]["parameters"] == READ.parameters
        assert body["tools"][0]["strict"] is False
        expected = [{"role": "user", "content": "Save an example."}]
        if len(requests) > 1:
            expected.extend(
                [
                    reasoning,
                    first_call,
                    {"type": "function_call_output", "call_id": "call-1", "output": "Example"},
                ]
            )
        if len(requests) > 2:
            expected.extend(
                [
                    second_call,
                    {"type": "function_call_output", "call_id": "call-2", "output": "Wrote file."},
                ]
            )
        assert body["input"] == expected
        replies = ([reasoning, first_call], [second_call], [final_text])
        return httpx.Response(
            200, json={"status": "completed", "output": replies[len(requests) - 1]}
        )

    async def scenario():
        client = provider("openai_responses", handler)
        history = [Message("user", "Save an example.")]
        first = await client.exchange(history, [READ, WRITE], system=SYSTEM)
        assert first.calls[0].id == "call-1"
        assert "opaque-encrypted-reasoning" not in repr(first)
        history.extend([first.as_message(), Message("tool", "Example", tool_call_id="call-1")])
        second = await client.exchange(history, [READ, WRITE], system=SYSTEM)
        assert second.calls == (
            ToolCall("call-2", WRITE.name, {"path": "result.txt", "text": "Example"}),
        )
        history.extend([second.as_message(), Message("tool", "Wrote file.", tool_call_id="call-2")])
        complete = await client.exchange(history, [READ, WRITE], system=SYSTEM)
        assert complete.text == "Saved result.txt."

    asyncio.run(scenario())
    assert len(requests) == 3


def test_anthropic_groups_parallel_tool_results():
    thinking = {"type": "thinking", "thinking": "test thinking", "signature": "opaque"}
    blocks = [
        thinking,
        {"type": "text", "text": "Reading two files."},
        {"type": "tool_use", "id": "tool-1", "name": READ.name, "input": {"path": "a"}},
        {"type": "tool_use", "id": "tool-2", "name": READ.name, "input": {"path": "b"}},
    ]
    requests = []

    def handler(request):
        body = assert_request(request, "/messages", anthropic=True)
        requests.append(body)
        assert body["system"] == SYSTEM and body["max_tokens"] > 0
        assert body["tools"] == [
            {"name": READ.name, "description": READ.description, "input_schema": READ.parameters}
        ]
        assert body["messages"][0] == {
            "role": "user",
            "content": [{"type": "text", "text": "Read a and b."}],
        }
        if len(requests) == 1:
            return httpx.Response(
                200, json={"role": "assistant", "content": blocks, "stop_reason": "tool_use"}
            )
        assert body["messages"][1] == {"role": "assistant", "content": blocks}
        assert body["messages"][2] == {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tool-1", "content": "A"},
                {"type": "tool_result", "tool_use_id": "tool-2", "content": "B"},
            ],
        }
        return httpx.Response(
            200,
            json={"content": [{"type": "text", "text": "Both read."}], "stop_reason": "end_turn"},
        )

    async def scenario():
        client = provider("anthropic_messages", handler)
        history = [Message("user", "Read a and b.")]
        reply = await client.exchange(history, [READ], system=SYSTEM)
        assert reply.text == "Reading two files."
        assert tuple(call.id for call in reply.calls) == ("tool-1", "tool-2")
        history.extend(
            [
                reply.as_message(),
                Message("tool", "A", tool_call_id="tool-1"),
                Message("tool", "B", tool_call_id="tool-2"),
            ]
        )
        complete = await client.exchange(history, [READ], system=SYSTEM)
        assert complete.text == "Both read." and not complete.calls

    asyncio.run(scenario())
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("dialect", "response", "expected"),
    [
        ("chat", {"choices": []}, "no chat completion"),
        ("chat", chat_response("partial", finish="length"), "incomplete"),
        ("chat", chat_response("wrong", finish="tool_calls"), "announced"),
        ("chat", chat_response(calls=(chat_call("id", "unknown", {}),)), "unavailable"),
        (
            "chat",
            chat_response(
                calls=(chat_call("same", READ.name, {}), chat_call("same", READ.name, {}))
            ),
            "duplicate",
        ),
        ("responses", {"status": "incomplete", "output": []}, "did not complete"),
        ("responses", {"output": [{"type": "server_tool"}]}, "unsupported"),
        (
            "responses",
            {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "id",
                        "name": READ.name,
                        "arguments": '{"number":NaN}',
                    }
                ]
            },
            "malformed JSON",
        ),
        ("messages", {"stop_reason": "max_tokens", "content": []}, "incomplete"),
        (
            "messages",
            {"content": [{"type": "tool_use", "id": "bad", "name": READ.name, "input": []}]},
            "invalid object",
        ),
        ("messages", {"content": [{"type": "text", "text": "  "}]}, "no assistant text"),
    ],
)
def test_rejects_invalid_or_unoffered_output(dialect, response, expected):
    client = provider(dialect, lambda request: httpx.Response(200, json=response))
    with pytest.raises(ProviderError, match=expected):
        asyncio.run(client.exchange([Message("user", "example")], [READ]))


def test_error_body_and_redirect_are_never_exposed():
    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(
            302, headers={"Location": "https://untrusted.invalid/leak"}, content=KEY
        )

    client = provider("chat", handler)
    with pytest.raises(ProviderError, match=r"^Provider returned HTTP 302\.$") as error:
        asyncio.run(client.exchange([Message("user", "hello")]))
    assert KEY not in str(error.value) and requests == [httpx.URL(BASE_URL + "/chat/completions")]


def test_connection_errors_hide_transport_error_text():
    def handler(request):
        raise httpx.ConnectError(f"Do not leak {KEY}", request=request)

    client = provider("chat", handler)
    with pytest.raises(ProviderError, match=r"^Provider connection failed\.$") as error:
        asyncio.run(client.exchange([Message("user", "hello")]))
    assert error.value.__cause__ is None and KEY not in str(error.value)


def test_provider_has_a_total_deadline():
    async def handler(request):
        await asyncio.Event().wait()

    client = provider("chat", handler, timeout=0.02)
    with pytest.raises(ProviderError, match="request timed out"):
        asyncio.run(client.exchange([Message("user", "hello")]))


def test_request_and_response_sizes_are_bounded(monkeypatch):
    def handler(request):
        return httpx.Response(200, content=b"x" * 80)

    client = provider("chat", handler)
    message = Message("user", "hello")
    with monkeypatch.context() as scope:
        scope.setattr(providers, "MAX_REQUEST_BYTES", 2)
        with pytest.raises(ProviderError, match="request exceeds"):
            asyncio.run(client.exchange([message]))
    monkeypatch.setattr(providers, "MAX_RESPONSE_BYTES", 64)
    with pytest.raises(ProviderError, match="response exceeds"):
        asyncio.run(client.exchange([message]))


@pytest.mark.parametrize(
    "base_url",
    [
        "http://provider.invalid/v1",
        "https://token@provider.invalid/v1",
        "https://provider.invalid/v1?ignored=1",
        "https://provider.invalid/v1#",
    ],
)
def test_rejects_unsafe_or_non_base_urls(base_url):
    with pytest.raises(ProviderError, match="base_url"):
        provider("chat", lambda request: None, base_url=base_url)


def test_missing_or_unmatched_tool_result_fails_before_request():
    def handler(request):
        raise AssertionError("Invalid history should not be sent")

    client = provider("chat", handler)
    user = Message("user", "hello")
    assistant = Message("assistant", calls=(ToolCall("pending", READ.name, {}),))
    with pytest.raises(ProviderError, match="needs a result"):
        asyncio.run(client.exchange([user, assistant]))
    with pytest.raises(ProviderError, match="did not match"):
        asyncio.run(
            client.exchange([user, assistant, Message("tool", "wrong", tool_call_id="other")])
        )
