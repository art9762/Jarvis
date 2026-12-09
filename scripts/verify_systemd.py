"""Run one fixture-only coordinator under a native Linux systemd manager."""

import argparse
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from verify_upgrade import TASKS, api, require

PROJECT_ID = "systemd-smoke"
_TASK_KEY = "task-before-systemd-restart"
_INVALID_TOKEN = "fixture-invalid-token"
_LISTENING = re.compile(r"Uvicorn running on (http://127\.0\.0\.1:\d+)\b")


@dataclass(frozen=True)
class Fixture:
    directory: Path
    unit: Path
    user: str
    uid: int
    token: str
    prompt: str

    @property
    def installed_unit(self) -> Path:
        return Path("/run/systemd/system") / self.unit.name


def run(*args: str | Path, privileged: bool = False) -> str:
    prefix = ["sudo", "-n"] if privileged else []
    result = subprocess.run(
        [*prefix, *args], check=True, stdout=subprocess.PIPE, text=True, timeout=30
    )
    return result.stdout


def render(directory: Path, binaries: Path) -> Fixture:
    identifier = uuid4().hex
    account = pwd.getpwuid(os.getuid())
    token = secrets.token_urlsafe(32)
    token_name = f"JARVIS_SYSTEMD_FIXTURE_{identifier.upper()}"
    fixture = Fixture(
        directory,
        directory / f"jarvis-smoke-{identifier}.service",
        account.pw_name,
        account.pw_uid,
        token,
        f"Fixture task {uuid4().hex}",
    )
    config = directory / "jarvis.toml"
    env_file = directory / "fixture.env.toml"
    config.touch(mode=0o600)
    env_file.touch(mode=0o600)
    config.write_text(
        f'database = "queue.sqlite3"\nworkers = {{}}\n\n'
        f'[devices.fixture]\ntoken_env = "{token_name}"\nprojects = ["{PROJECT_ID}"]\n',
        encoding="utf-8",
    )
    env_file.write_text(f'{token_name} = "{token}"\n', encoding="utf-8")
    service = run(
        binaries / "jarvis-service",
        "render",
        "systemd",
        "--user",
        fixture.user,
        "--jarvis-bin",
        binaries / "jarvis",
        "--config",
        config,
        "--env-file",
        env_file,
        "--host",
        "127.0.0.1",
        "--port",
        "0",
    )
    require(
        f"User={fixture.user}\n" in service and "UMask=0077\n" in service,
        "Rendered service lacks the fixture account or its private default mode.",
    )
    require(
        all(str(path) in service for path in (binaries / "jarvis", config, env_file)),
        "Rendered service did not use the fixture's absolute paths.",
    )
    require(token not in service, "Rendered service contains the fixture credential.")
    require(
        all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (config, env_file)),
        "Fixture credentials and settings require private files.",
    )
    fixture.unit.write_text(service, encoding="utf-8")
    return fixture


@contextmanager
def installed(fixture: Fixture) -> Iterator[None]:
    unit = fixture.installed_unit
    require(not unit.exists(), "Temporary service name unexpectedly exists.")
    loaded = False
    try:
        run("install", "-m", "0644", "--", fixture.unit, unit, privileged=True)
        require(
            unit.stat().st_uid == 0 and stat.S_IMODE(unit.stat().st_mode) == 0o644,
            "Installed unit must be root-owned and writable only by root.",
        )
        run("systemctl", "daemon-reload", privileged=True)
        loaded = True
        yield
    finally:
        try:
            if loaded:
                try:
                    run("systemctl", "stop", unit.name, privileged=True)
                except subprocess.TimeoutExpired:
                    run("systemctl", "kill", "--signal=SIGKILL", unit.name, privileged=True)
                    run("systemctl", "stop", unit.name, privileged=True)
        finally:
            run("rm", "-f", "--", unit, privileged=True)
            run("systemctl", "daemon-reload", privileged=True)


def journal(fixture: Fixture, invocation: str | None = None) -> str:
    selectors = [f"_SYSTEMD_INVOCATION_ID={invocation}"] if invocation else []
    return run(
        "journalctl",
        "--boot",
        "--unit",
        fixture.unit.name,
        "--no-pager",
        "--output=cat",
        *selectors,
        privileged=True,
    )


def ready(fixture: Fixture) -> tuple[str, str]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        fields = run(
            "systemctl",
            "show",
            fixture.unit.name,
            "--property=MainPID",
            "--property=InvocationID",
            "--property=User",
            "--property=FragmentPath",
        )
        values = dict(line.split("=", 1) for line in fields.splitlines() if "=" in line)
        invocation = values["InvocationID"]
        if invocation and int(values["MainPID"]) > 0:
            current = journal(fixture, invocation)
            if match := _LISTENING.search(current):
                require(
                    values["User"] == fixture.user
                    and values["FragmentPath"] == str(fixture.installed_unit),
                    "The loaded unit or configured service account is different from the fixture.",
                )
                status = Path(f"/proc/{values['MainPID']}/status").read_text(encoding="utf-8")
                actual_uids = re.search(r"^Uid:\s+(.+)$", status, re.MULTILINE)
                require(
                    actual_uids is not None
                    and actual_uids.group(1).split() == [str(fixture.uid)] * 4,
                    "The coordinator process is running under an unexpected account.",
                )
                return match[1], invocation
        time.sleep(0.15)
    raise RuntimeError("systemd did not start Jarvis on a loopback port before the deadline.")


def verify(fixture: Fixture) -> None:
    require(
        sys.platform == "linux" and Path("/proc/1/comm").read_text().strip() == "systemd",
        "The service smoke requires native Linux with systemd as PID 1.",
    )
    run("true", privileged=True)
    require(fixture.uid != 0, "Run the smoke as the unprivileged fixture service account.")
    run("systemd-analyze", "verify", fixture.unit)

    body = {"project_id": PROJECT_ID, "prompt": fixture.prompt}
    with installed(fixture):
        try:
            run("systemctl", "start", fixture.unit.name, privileged=True)
            address, first_invocation = ready(fixture)
            api(address, _INVALID_TOKEN, "GET", TASKS, 401)
            submitted = api(address, fixture.token, "POST", TASKS, 202, body=body, key=_TASK_KEY)
            require(submitted["status"] == "queued", "Fixture task is not queued.")
            task_url = f"{TASKS}/{submitted['id']}"
            initial = api(address, fixture.token, "GET", task_url, 200)
            require(initial == submitted, "The created task was not returned by its stable ID.")

            run("systemctl", "restart", fixture.unit.name, privileged=True)
            address, second_invocation = ready(fixture)
            require(first_invocation != second_invocation, "Coordinator invocation did not change.")
            detail = api(address, fixture.token, "GET", task_url, 200)
            replay = api(address, fixture.token, "POST", TASKS, 202, body=body, key=_TASK_KEY)
            require(
                detail == initial and replay == initial,
                "Service restart changed the task or replay.",
            )
            api(
                address,
                fixture.token,
                "POST",
                TASKS,
                409,
                key=_TASK_KEY,
                body={"project_id": PROJECT_ID, "prompt": "Different fixture prompt"},
            )
            cancelled = api(address, fixture.token, "POST", f"{task_url}/cancel", 200)
            require(cancelled["status"] == "cancelled", "Fixture cancellation did not complete.")
            replay = api(address, fixture.token, "POST", TASKS, 202, body=body, key=_TASK_KEY)
            require(
                replay == cancelled and cancelled["id"] == submitted["id"],
                "Cancellation changed the task ID or no longer replays.",
            )
            database = fixture.directory / "queue.sqlite3"
            require(
                database.stat().st_uid == fixture.uid
                and stat.S_IMODE(database.stat().st_mode) == 0o600,
                "Coordinator SQLite belongs to an unexpected account or is not private.",
            )
            record = f"POST {task_url}/cancel"
            journal_deadline = time.monotonic() + 5
            logs = journal(fixture)
            while record not in logs and time.monotonic() < journal_deadline:
                time.sleep(0.15)
                logs = journal(fixture)
            require(
                record in logs and f"GET {task_url}" in logs,
                "The unit journal did not include the exercised HTTP requests.",
            )
            require(
                all(value not in logs for value in (fixture.token, fixture.prompt, _INVALID_TOKEN)),
                "The unit journal includes private fixture request data.",
            )
        except Exception:
            with suppress(subprocess.SubprocessError):
                output = (
                    journal(fixture)
                    .replace(fixture.token, "<token>")
                    .replace(fixture.prompt, "<prompt>")
                    .replace(_INVALID_TOKEN, "<invalid-token>")
                )
                print(output[-4000:], file=sys.stderr)
            raise
    require(not fixture.installed_unit.exists(), "The temporary systemd unit was not removed.")
    print(f"systemd lifecycle and authenticated API passed on {os.uname().machine}.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--render-only", action="store_true", help="Render without starting a service"
    )
    parser.add_argument("--bin-dir", type=Path, default=Path(sys.executable).absolute().parent)
    options = parser.parse_args()
    binaries = options.bin_dir.expanduser().absolute()
    with TemporaryDirectory(prefix="jarvis-systemd-smoke-") as working:
        fixture = render(Path(working).resolve(), binaries)
        if options.render_only:
            print("Fixture unit and private settings rendered successfully.", flush=True)
        else:
            verify(fixture)


if __name__ == "__main__":
    main()
