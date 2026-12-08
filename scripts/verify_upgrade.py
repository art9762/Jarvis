"""Build two wheels and verify an installed coordinator upgrade on loopback."""

import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

BASELINE_TAG = "v0.1.0-alpha.1"
BASELINE_COMMIT = "d932f829f0f06f1f7c22ea58b75cbb7cc1ca2ccb"
TOKEN_ENV = "JARVIS_UPGRADE_FIXTURE_TOKEN"
PROJECT_ID = "upgrade-fixture"
TASKS = "/api/v1/tasks"
_LISTENING = re.compile(r"Uvicorn running on (http://127\.0\.0\.1:\d+)\b")
_OPENER = build_opener(ProxyHandler({}))


def require(condition: bool, description: str) -> None:
    if not condition:
        raise RuntimeError(description)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8", timeout=20).strip()


def unpack_baseline(root: Path, work: Path) -> Path:
    try:
        commit = git(root, "rev-parse", "--verify", f"refs/tags/{BASELINE_TAG}^{{commit}}")
    except subprocess.CalledProcessError:
        raise RuntimeError(
            f"Fetch the baseline tag {BASELINE_TAG} before running this check."
        ) from None
    require(commit == BASELINE_COMMIT, f"{BASELINE_TAG} does not point to its published commit.")

    source = work / "baseline-source"
    source.mkdir()
    archive_path = work / "baseline.tar"
    with archive_path.open("wb") as archive:
        subprocess.run(
            ["git", "archive", "--format=tar", commit],
            cwd=root,
            stdout=archive,
            check=True,
            timeout=30,
        )
    with tarfile.open(archive_path) as archive:
        archive.extractall(source, filter="data")
    return source


def uv(source: Path, *args: str | Path) -> None:
    subprocess.run(["uv", "--quiet", *args], cwd=source, check=True, timeout=240)


def install(source: Path, work: Path, label: str) -> Path:
    outputs = work / f"{label}-wheel"
    requirements = work / f"{label}-requirements.txt"
    environment = work / f"{label}-venv"
    uv(source, "build", "--wheel", "--python", sys.executable, "--out-dir", outputs)
    wheels = list(outputs.glob("jarvis-*.whl"))
    require(len(wheels) == 1, f"Expected one {label} wheel.")
    uv(
        source,
        "export",
        "--locked",
        "--no-dev",
        "--no-emit-project",
        "--format",
        "requirements.txt",
        "--output-file",
        requirements,
    )
    uv(source, "venv", "--python", sys.executable, environment)
    python = environment / "bin" / "python"
    uv(source, "pip", "sync", "--python", python, "--require-hashes", "--strict", requirements)
    uv(source, "pip", "install", "--python", python, "--no-deps", wheels[0])

    installed = subprocess.check_output(
        [
            python,
            "-I",
            "-c",
            "import importlib.metadata, jarvis; "
            "print(importlib.metadata.version('jarvis')); print(jarvis.__file__)",
        ],
        cwd=work,
        encoding="utf-8",
        timeout=20,
    ).splitlines()
    require(
        len(installed) == 2 and Path(installed[1]).resolve().is_relative_to(environment.resolve()),
        f"The {label} import did not come from its wheel environment.",
    )
    if label == "baseline":
        require(installed[0] == "0.1.0a1", "The baseline wheel version did not match alpha.1.")
    print(f"Installed {label} wheel ({installed[0]}).", flush=True)
    return environment / "bin"


def fixture_env(cwd: Path, token: str) -> dict[str, str]:
    essentials = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP")
    return {key: os.environ[key] for key in essentials if key in os.environ} | {
        "HOME": str(cwd),
        "PYTHONNOUSERSITE": "1",
        TOKEN_ENV: token,
    }


def _startup_address(process: subprocess.Popen, log_path: Path) -> str:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        log = log_path.read_text(encoding="utf-8", errors="replace")
        if process.poll() is not None:
            raise RuntimeError(f"Coordinator exited during fixture startup.\n{log[-3000:]}")
        if match := _LISTENING.search(log):
            return match.group(1)
        time.sleep(0.05)
    raise RuntimeError("Installed coordinator did not open a loopback address before its deadline.")


@contextmanager
def coordinator(binary: Path, config: Path, token: str, label: str) -> Iterator[str]:
    cwd = config.parent
    log_path = cwd / f"{label}.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [binary, "--config", config, "serve", "--host", "127.0.0.1", "--port", "0"],
            cwd=cwd,
            env=fixture_env(cwd, token),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield _startup_address(process, log_path)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired as error:
                    process.kill()
                    process.wait(timeout=5)
                    raise RuntimeError("Fixture coordinator failed to stop gracefully.") from error


def api(
    address: str,
    token: str,
    method: str,
    path: str,
    code: int,
    *,
    body: dict[str, Any] | None = None,
    key: str | None = None,
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key is not None:
        headers["Idempotency-Key"] = key
    request = Request(
        address + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        response = _OPENER.open(request, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        require(
            response.status == code,
            f"{method} {path} returned HTTP {response.status}, expected HTTP {code}.",
        )
        return json.load(response)


def create(address: str, token: str, prompt: str, key: str) -> dict[str, Any]:
    return api(
        address,
        token,
        "POST",
        TASKS,
        202,
        body={"project_id": PROJECT_ID, "prompt": prompt},
        key=key,
    )


def preserves_fields(actual: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return all(key in actual and actual[key] == value for key, value in baseline.items())


def verify_tasks(address: str, token: str, expected: dict[str, dict[str, Any]]) -> None:
    listed = api(address, token, "GET", TASKS, 200)
    by_id = {row["id"]: row for row in listed}
    require(
        len(listed) == len(expected)
        and all(preserves_fields(by_id.get(row["id"], {}), row) for row in expected.values()),
        "The task list did not preserve the baseline records.",
    )
    for key, baseline in expected.items():
        detail = api(address, token, "GET", f"{TASKS}/{baseline['id']}", 200)
        repeated = create(address, token, baseline["prompt"], key)
        require(
            preserves_fields(detail, baseline) and preserves_fields(repeated, baseline),
            "A baseline task field or its replay changed.",
        )
        api(
            address,
            token,
            "POST",
            TASKS,
            409,
            body={"project_id": PROJECT_ID, "prompt": "Different fixture content."},
            key=key,
        )


def inspect_database(path: Path, expected: dict[str, dict[str, Any]]) -> int:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        require(
            db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "SQLite integrity failed."
        )
        version = db.execute("PRAGMA user_version").fetchone()[0]
        stored = db.execute(
            """SELECT idempotency_key, id, project_id, prompt, status FROM tasks"""
        ).fetchall()
        require(
            {
                key: (task_id, project, prompt, status)
                for key, task_id, project, prompt, status in stored
            }
            == {
                key: (row["id"], PROJECT_ID, row["prompt"], row["status"])
                for key, row in expected.items()
            },
            "SQLite did not preserve the task data and replay keys.",
        )
        return version


def service_command(binary: Path, token: str, cwd: Path, *args: str | Path) -> None:
    subprocess.run([binary, *args], cwd=cwd, env=fixture_env(cwd, token), check=True, timeout=30)


def run_check(root: Path, work: Path) -> None:
    baseline_source = unpack_baseline(root, work)
    baseline_bin = install(baseline_source, work, "baseline")
    candidate_bin = install(root, work, "candidate")

    state = work / "state"
    state.mkdir(mode=0o700)
    config = state / "jarvis.toml"
    config.write_text(
        f'database = "coordinator.sqlite3"\nworkers = {{}}\n\n'
        f'[devices.fixture]\ntoken_env = "{TOKEN_ENV}"\nprojects = ["{PROJECT_ID}"]\n',
        encoding="utf-8",
    )
    config.chmod(0o600)
    original_settings = config.read_bytes()
    database = state / "coordinator.sqlite3"
    token = secrets.token_urlsafe(32)

    with coordinator(baseline_bin / "jarvis", config, token, "baseline") as address:
        queued_key = "baseline-queued"
        cancelled_key = "baseline-cancelled"
        queued = create(address, token, "Queued before upgrade.", queued_key)
        pending = create(address, token, "Cancelled before upgrade.", cancelled_key)
        cancelled = api(address, token, "POST", f"{TASKS}/{pending['id']}/cancel", 200)
        require(queued["status"] == "queued", "Baseline queue fixture was not queued.")
        require(cancelled["status"] == "cancelled", "Baseline cancellation did not complete.")
        expected = {queued_key: queued, cancelled_key: cancelled}
        verify_tasks(address, token, expected)
    require(inspect_database(database, expected) == 1, "Baseline SQLite schema must be version 1.")
    print("Baseline coordinator preserved one queued and one cancelled task.", flush=True)

    snapshot = work / "pre-upgrade"
    service = candidate_bin / "jarvis-service"
    service_command(service, token, state, "backup", "--config", config, "--output", snapshot)
    require(
        (snapshot / "jarvis.toml").read_bytes() == original_settings, "Snapshot settings changed."
    )
    require(
        inspect_database(snapshot / "coordinator.sqlite3", expected) == 1,
        "Manual snapshot must contain the unmodified v1 schema.",
    )

    with coordinator(candidate_bin / "jarvis", config, token, "upgrade") as address:
        verify_tasks(address, token, expected)
    current_version = inspect_database(database, expected)
    require(current_version > 1, "Candidate did not advance the v1 SQLite schema.")
    automatic_backups = list(state.glob(f"{database.name}.pre-v{current_version}.*.sqlite3"))
    require(len(automatic_backups) == 1, "Expected one automatic migration backup.")
    require(
        stat.S_IMODE(automatic_backups[0].stat().st_mode) == 0o600,
        "Migration backup is readable by another local account.",
    )
    require(
        inspect_database(automatic_backups[0], expected) == 1,
        "Automatic migration backup did not contain the unmodified v1 schema.",
    )
    require(config.read_bytes() == original_settings, "Upgrade changed the settings file.")
    print(
        f"Installed upgrade to SQLite v{current_version} and both v1 snapshots passed.", flush=True
    )

    rotated = secrets.token_urlsafe(32)
    with coordinator(candidate_bin / "jarvis", config, rotated, "rotated-token") as address:
        api(address, token, "GET", TASKS, 401)
        verify_tasks(address, rotated, expected)
    require(
        list(state.glob(f"{database.name}.pre-v{current_version}.*.sqlite3")) == automatic_backups,
        "Restart unexpectedly repeated the SQLite migration.",
    )
    print("Restart rejected the previous token and preserved all task data.", flush=True)

    restored = work / "restored"
    restored.mkdir(mode=0o700)
    restore_config = restored / "jarvis.toml"
    restore_database = restored / "coordinator.sqlite3"
    service_command(
        service,
        token,
        restored,
        "restore",
        "--snapshot",
        snapshot,
        "--config",
        restore_config,
        "--database",
        restore_database,
    )
    require(restore_config.read_bytes() == original_settings, "Restored settings changed.")
    require(inspect_database(restore_database, expected) == 1, "Restored schema must be version 1.")
    with coordinator(baseline_bin / "jarvis", restore_config, token, "rollback") as address:
        verify_tasks(address, token, expected)
    print("Rollback snapshot started correctly with the installed baseline CLI.", flush=True)


if __name__ == "__main__":
    checkout = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="jarvis-upgrade-") as fixture:
        run_check(checkout, Path(fixture))
