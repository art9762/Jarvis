"""Small stdio fixture speaking the Codex App Server methods used by Jarvis."""

import json
import sys
from pathlib import Path

THREAD_ID = "fake-thread"
TURN_ID = "fake-turn"


def emit(message):
    print(json.dumps(message), flush=True)


def turn(status, error=None):
    return {"id": TURN_ID, "items": [], "status": status, "error": error}


def complete(status, error=None):
    emit(
        {
            "method": "turn/completed",
            "params": {"threadId": THREAD_ID, "turn": turn(status, error)},
        }
    )


def run_server():
    assert "app-server" in sys.argv
    cwd = Path.cwd()
    initialized = False
    prompt = None
    for line in sys.stdin:
        message = json.loads(line)
        method = message["method"]
        params = message.get("params", {})
        if method == "initialize":
            result = {
                "codexHome": str(cwd),
                "platformFamily": "unix",
                "platformOs": sys.platform,
                "userAgent": "codex-fixture/0.137.0",
            }
        elif method == "initialized":
            initialized = True
            continue
        elif method == "thread/start":
            assert initialized
            assert params["approvalPolicy"] == "never"
            assert params["sandbox"] == "workspace-write"
            cwd = Path(params["cwd"])
            result = {"thread": {"id": THREAD_ID}}
        elif method == "turn/start":
            assert params["threadId"] == THREAD_ID
            assert prompt is None
            prompt = params["input"][0]["text"]
            with (cwd / "starts.txt").open("a") as starts:
                starts.write("turn started\n")
            result = {"turn": turn("inProgress")}
        elif method == "turn/interrupt":
            assert params == {"threadId": THREAD_ID, "turnId": TURN_ID}
            assert prompt in {"hold-for-cancel", "complete-while-cancelling"}
            (cwd / "interrupted.txt").write_text("request received\n")
            result = {}
        else:
            raise AssertionError(f"Unexpected client method: {method}")

        emit({"id": message["id"], "result": result})
        if method == "turn/start" and prompt == "write-marker":
            (cwd / "result.txt").write_text("written in the worktree\n")
            emit(
                {
                    "method": "item/completed",
                    "params": {
                        "completedAtMs": 1,
                        "threadId": THREAD_ID,
                        "turnId": TURN_ID,
                        "item": {
                            "type": "agentMessage",
                            "id": "message",
                            "text": "Fixture wrote result.txt.",
                        },
                    },
                }
            )
            complete("completed")
        elif method == "turn/start" and prompt == "fail-turn":
            complete("failed", {"message": "Fixture error.", "codexErrorInfo": None})
        elif method == "turn/interrupt":
            if prompt == "hold-for-cancel":
                complete("interrupted")
            else:
                (cwd / "result.txt").write_text("written in the worktree\n")
                complete("completed")


if __name__ == "__main__":
    run_server()
