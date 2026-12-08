import asyncio
import json
import subprocess
from pathlib import Path

import httpx

from jarvis.config import ProjectConfig, ProviderConfig, WorkerConfig
from jarvis.core import Assignment, TaskStatus
from jarvis.provider_runner import Workspace, run_provider
from jarvis.providers import ProviderClient, ToolCall
from jarvis.runner import run_assignment


def provider_reply(*, name=None, arguments=None, text="Done"):
    message = {"content": text}
    if name is not None:
        message["tool_calls"] = [
            {
                "id": f"call-{name}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ]
    return httpx.Response(200, json={"choices": [{"message": message}]})


def fixture_client(handler):
    return ProviderClient(
        dialect="openai_chat_completions",
        base_url="https://example.invalid/v1",
        model="test",
        api_key="test-token",
        transport=httpx.MockTransport(handler),
    )


def test_provider_engine_runs_capability_check_and_changes_only_worktree(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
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
    prompts = []

    def handler(request):
        body = json.loads(request.content)
        messages = body["messages"]
        prompts.append(messages)
        newest = messages[-1]
        if newest["role"] == "tool":
            return provider_reply()
        if "verification.txt" in newest["content"]:
            return provider_reply(
                name="write_file",
                arguments={"path": "verification.txt", "text": newest["content"].split()[-1][:-1]},
            )
        return provider_reply(
            name="write_file", arguments={"path": "hello.txt", "text": "fixture\n"}
        )

    monkeypatch.setenv("JARVIS_PROVIDER_TEST_SECRET", "test-token")
    monkeypatch.setattr("jarvis.runner.ProviderClient", lambda **kwargs: fixture_client(handler))
    config = WorkerConfig(
        token_env="unused-test",
        engine="provider",
        provider=ProviderConfig(
            dialect="openai_chat_completions",
            base_url="https://example.invalid/v1",
            model="test",
            token_env="JARVIS_PROVIDER_TEST_SECRET",
        ),
        worktrees=tmp_path / "worktrees",
        journal=tmp_path / "worker.sqlite",
        projects={},
    )
    project = ProjectConfig(
        path=repo,
        checks=(("git", "diff", "--check"),),
    )
    assignment = Assignment(
        task_id="task",
        attempt_id="attempt",
        project_id="demo",
        prompt="Create hello.txt",
        cancel_requested=False,
        started=True,
    )
    status, report = asyncio.run(run_assignment(assignment, project, config, asyncio.Event()))
    assert status is TaskStatus.SUCCEEDED
    worktree = Path(report.worktree)
    assert (worktree / "hello.txt").read_text() == "fixture\n"
    assert not (repo / "hello.txt").exists()
    assert not list(worktree.glob(".jarvis-provider-*"))
    assert report.checks[0].exit_code == 0
    assert len(prompts) == 4


def test_provider_without_tools_stops_before_project_prompt(tmp_path):
    state = []

    def handler(request):
        state.append(json.loads(request.content))
        return provider_reply(text="I cannot use tools.")

    result = asyncio.run(
        run_provider(fixture_client(handler), tmp_path, "PRIVATE TASK", asyncio.Event(), 10)
    )
    assert result.status == "failed"
    assert "capability check" in result.summary
    assert "PRIVATE TASK" not in json.dumps(state)
    assert not list(tmp_path.iterdir())


def test_cancellation_discards_pending_provider_reply(tmp_path):
    async def scenario():
        entered = asyncio.Event()
        cancel = asyncio.Event()

        async def handler(request):
            entered.set()
            await asyncio.sleep(30)
            raise AssertionError("Provider request should be cancelled")

        task = asyncio.create_task(
            run_provider(fixture_client(handler), tmp_path, "Write a file", cancel, 5)
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        cancel.set()
        result = await asyncio.wait_for(task, timeout=2)
        assert result.status == "cancelled"
        assert not list(tmp_path.iterdir())

    asyncio.run(scenario())


def test_workspace_tools_reject_git_paths_and_symlinks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    private = tmp_path / "private.txt"
    private.write_text("private")
    (repo / "link").symlink_to(private)
    workspace = Workspace(repo)
    for path in (".gIt/config", ".env.local", "link", "../private.txt", str(private)):
        result = workspace.execute(ToolCall("1", "write_file", {"path": path, "text": "no"}))
        assert result != "File saved."
        assert private.read_text() == "private"
    target = repo / "nested" / "text.txt"
    assert (
        workspace.execute(
            ToolCall(
                "2",
                "write_file",
                {"path": "nested/text.txt", "text": "verbatim\r\n"},
            )
        )
        == "File saved."
    )
    assert target.read_bytes() == b"verbatim\r\n"
