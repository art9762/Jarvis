import asyncio
import os
import sys
from pathlib import Path

import pytest

from jarvis.claude import run_claude

SESSION = "f7aebd05-3407-4f89-a2ee-26cd1fb122f3"
FAKE = r"""
import json
import os
import sys
import time
from pathlib import Path

case, *args = sys.argv[1:]
assert '--safe-mode' in args
assert args[args.index('--setting-sources') + 1] == 'user'
settings = json.loads(args[args.index('--settings') + 1])
assert 'ANTHROPIC_BASE_URL' not in settings['env']
assert settings['permissions']['allow'] == [f"Edit(/{Path.cwd()}/**)"]
assert 'ANTHROPIC_API_KEY' not in os.environ and 'ANTHROPIC_BASE_URL' not in os.environ

def emit(event):
    print(json.dumps(event), flush=True)

if 'auth' in args:
    assert args[-3:] == ['auth', 'status', '--json']
    emit({
        'loggedIn': True,
        'authMethod': 'api_key' if case == 'api-key' else 'oauth_token',
        'apiProvider': 'firstParty',
        'email': 'private-account-fixture'
    })
    sys.exit(0)

def option(flag):
    return args[args.index(flag) + 1]

assert '--print' in args and '--verbose' in args
assert option('--permission-mode') == 'dontAsk'
assert option('--output-format') == 'stream-json'
assert option('--input-format') == 'text'
assert option('--disallowed-tools') == 'mcp__*'
assert '--strict-mcp-config' in args and '--no-chrome' in args
assert '--disable-slash-commands' in args
tools = option('--tools').split(',')
assert set(tools) == {'Read', 'Write', 'Edit', 'Glob', 'Grep'}
assert json.loads(option('--mcp-config')) == {'mcpServers': {}}
prompt = sys.stdin.read()
assert prompt == '--dangerously-skip-permissions\nCreate marker.'
assert prompt not in args
Path('model-started').write_text(str(os.getpid()))

session_id = 'f7aebd05-3407-4f89-a2ee-26cd1fb122f3'
if case != 'no-init':
    emit({
        'type': 'system',
        'subtype': 'init',
        'session_id': session_id,
        'tools': tools + (['Bash'] if case == 'extra-tool' else []),
        'mcp_servers': [{'name': 'bad'}] if case == 'extra-mcp' else [],
        'permissionMode': 'dontAsk',
        'cwd': str(Path.cwd()),
    })

if case == 'wait':
    time.sleep(60)

if case == 'broken':
    print('private malformed response bytes', flush=True)
    sys.exit(0)

if case == 'missing':
    sys.exit(0)

if case == 'result-error':
    emit({
        'type': 'assistant',
        'error': 'authentication_failed',
        'message': {'content': 'private provider error description'},
    })

if case not in {'result-error', 'extra-tool', 'extra-mcp'}:
    Path('marker.txt').write_text('jarvis fixture\n')

emit({
    'type': 'result',
    'subtype': 'error_during_execution' if case == 'result-error' else 'success',
    'is_error': case == 'result-error',
    'result': 'private provider error description' if case == 'result-error' else 'Marker created.',
    'session_id': '01523ac6-5038-48fa-b80e-5cd1ad41f775' if case == 'wrong-id' else session_id,
    'permission_denials': [{'tool_name': 'WebFetch'}] if case == 'tool-denied' else [],
})
if case == 'exit-error':
    sys.exit(1)
"""
PROMPT = "--dangerously-skip-permissions\nCreate marker."


@pytest.fixture
def fake(tmp_path: Path, monkeypatch):
    executable = tmp_path / "fake_claude.py"
    executable.write_text(FAKE)
    worktree = tmp_path / "git worktree"
    worktree.mkdir()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "only-a-test-fixture")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://provider.example.invalid")
    return executable, worktree


def command(fake, case):
    return sys.executable, str(fake[0]), case


def test_claude_uses_native_login_scoped_tools_and_private_stdin(fake):
    async def scenario():
        return await run_claude(command(fake, "write"), fake[1], PROMPT, asyncio.Event(), 5)

    result = asyncio.run(scenario())
    assert result.status == "completed"
    assert result.thread_id == SESSION
    assert result.turn_id is None
    assert result.summary == "Marker created."
    assert (fake[1] / "marker.txt").read_text() == "jarvis fixture\n"


def test_claude_rejects_api_key_mode_before_model_launch(fake):
    async def scenario():
        return await run_claude(command(fake, "api-key"), fake[1], PROMPT, asyncio.Event(), 5)

    result = asyncio.run(scenario())
    assert result.status == "failed"
    assert "OAuth" in result.summary
    assert "private-account-fixture" not in result.summary
    assert not (fake[1] / "model-started").exists()


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("extra-tool", "failed"),
        ("extra-mcp", "failed"),
        ("no-init", "interrupted"),
        ("broken", "interrupted"),
        ("missing", "interrupted"),
        ("wrong-id", "interrupted"),
        ("result-error", "failed"),
        ("exit-error", "failed"),
        ("tool-denied", "failed"),
    ],
)
def test_claude_requires_scoped_session_and_actual_terminal_result(fake, case, status):
    async def scenario():
        return await run_claude(command(fake, case), fake[1], PROMPT, asyncio.Event(), 5)

    result = asyncio.run(scenario())
    assert result.status == status
    assert result.summary
    assert "private" not in result.summary
    if case == "result-error":
        assert "error_during_execution" in result.summary
        assert "authentication_failed" in result.summary


def test_claude_cancels_before_launch(fake):
    async def scenario():
        cancel = asyncio.Event()
        cancel.set()
        return await run_claude(command(fake, "write"), fake[1], PROMPT, cancel, 5)

    result = asyncio.run(scenario())
    assert result.status == "cancelled"
    assert not (fake[1] / "model-started").exists()


def test_claude_stops_running_process_before_reporting_cancellation(fake):
    started = fake[1] / "model-started"

    async def scenario():
        cancel = asyncio.Event()
        async with asyncio.timeout(5):
            running = asyncio.create_task(
                run_claude(command(fake, "wait"), fake[1], PROMPT, cancel, 6)
            )
            try:
                while not started.exists() or not started.read_text():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
                cancel.set()
                result = await running
            finally:
                if not running.done():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
        return result

    result = asyncio.run(scenario())
    assert result.status == "cancelled"
    assert result.thread_id == SESSION
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)
