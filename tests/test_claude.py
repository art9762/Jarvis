import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jarvis.claude import run_claude
from jarvis.config import ProjectConfig, WorkerConfig
from jarvis.core import Assignment, TaskStatus
from jarvis.runner import run_assignment

SESSION = "f7aebd05-3407-4f89-a2ee-26cd1fb122f3"
FAKE = r"""
import json
import os
import sys
import time
from pathlib import Path

case, *args = sys.argv[1:]
if args == ['--version']:
    print('2.1.233 (Claude Code)' if case == 'old' else '2.1.337 (Claude Code)')
    sys.exit(0)
assert '--safe-mode' in args
setting_sources = args[args.index('--setting-sources') + 1]
if case != 'user-profile-only':
    assert setting_sources == ''
settings = json.loads(args[args.index('--settings') + 1])
assert 'ANTHROPIC_BASE_URL' not in settings['env']
assert settings['permissions']['allow'] == [f"Edit(/{Path.cwd()}/**)"]
assert 'ANTHROPIC_API_KEY' not in os.environ and 'ANTHROPIC_BASE_URL' not in os.environ

def emit(event):
    print(json.dumps(event), flush=True)

if 'auth' in args:
    assert args[-3:] == ['auth', 'status', '--json']
    logged_in = case != 'user-profile-only' or 'user' in setting_sources.split(',')
    auth_method = 'oauth_token' if logged_in else 'none'
    if case == 'api-key':
        auth_method = 'api_key'
    emit({
        'loggedIn': logged_in,
        'authMethod': auth_method,
        'apiProvider': 'firstParty',
        'email': 'private-account-fixture'
    })
    sys.exit(0 if logged_in else 1)

def option(flag):
    return args[args.index(flag) + 1]

assert '--print' in args and '--verbose' in args
assert option('--permission-mode') == 'dontAsk'
assert option('--permission-prompts') == 'none'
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


@pytest.mark.parametrize("case", ["api-key", "user-profile-only"])
def test_claude_requires_native_login_before_model_launch(fake, case):
    async def scenario():
        return await run_claude(command(fake, case), fake[1], PROMPT, asyncio.Event(), 5)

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


def test_old_claude_cli_is_rejected_before_model_call(fake):
    result = asyncio.run(run_claude(command(fake, "old"), fake[1], PROMPT, asyncio.Event(), 5))
    assert result.status == "failed"
    assert "2.1.314" in result.summary


def test_configured_claude_engine_uses_the_normal_worker_worktree(fake, tmp_path):
    repository = tmp_path / "base"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repository)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "Fixture",
        ],
        check=True,
    )
    worker = WorkerConfig(
        token_env="FIXTURE_TOKEN",
        engine="claude",
        claude_command=command(fake, "write"),
        projects={},
        worktrees=tmp_path / "trees",
        journal=tmp_path / "worker.sqlite",
    )
    assignment = Assignment(
        attempt_id="claude-attempt",
        task_id="claude-task",
        project_id="demo",
        prompt=PROMPT,
        cancel_requested=False,
        started=True,
    )
    project = ProjectConfig(path=repository, checks=(("git", "diff", "--check"),))
    status, report = asyncio.run(run_assignment(assignment, project, worker, asyncio.Event()))
    assert status is TaskStatus.SUCCEEDED
    assert report.engine == "claude" and report.agent_session_id
    assert report.codex_thread_id is None
    assert report.checks[0].exit_code == 0
    assert (Path(report.worktree) / "marker.txt").read_text() == "jarvis fixture\n"
    assert not (repository / "marker.txt").exists()
