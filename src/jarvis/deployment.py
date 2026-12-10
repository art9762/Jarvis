"""Render service definitions and move SQLite snapshots without embedding credentials."""

import argparse
import json
import os
import plistlib
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .config import Config

FILES = ("jarvis.toml", "coordinator.sqlite3", "worker.sqlite3")


def private_copy(source: Path, dest: Path) -> None:
    with source.open("rb") as src, open(dest, "xb", opener=_private_open) as target:
        shutil.copyfileobj(src, target)


def _private_open(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def sqlite_snapshot(source: Path, dest: Path) -> None:
    with open(dest, "xb", opener=_private_open):
        pass
    try:
        with (
            closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as live,
            closing(sqlite3.connect(dest)) as snapshot,
        ):
            live.backup(snapshot)
            if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("The SQLite snapshot failed its integrity check")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def backup(config_path: Path, output: Path, worker_id: str | None = None) -> None:
    config = Config.load(config_path)
    if worker_id is not None and worker_id not in config.workers:
        raise ValueError("Unknown worker ID")
    output.mkdir(mode=0o700)
    try:
        private_copy(config_path, output / FILES[0])
        sqlite_snapshot(config.database, output / FILES[1])
        if worker_id is not None:
            sqlite_snapshot(config.workers[worker_id].journal, output / FILES[2])
        manifest = {
            "format": 1,
            "created_at": datetime.now(UTC).isoformat(),
            "worker_id": worker_id,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except BaseException:
        shutil.rmtree(output)
        raise


def restore(
    source: Path, config_path: Path, database: Path, worker_journal: Path | None = None
) -> None:
    manifest = json.loads((source / "manifest.json").read_text())
    if manifest.get("format") != 1:
        raise ValueError("Unsupported snapshot format")
    paths = [config_path, database]
    if worker_journal is not None:
        if manifest.get("worker_id") is None:
            raise ValueError("The snapshot has no worker journal")
        paths.append(worker_journal)
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("Use separate paths for settings and databases")
    config = Config.load(source / FILES[0], base_dir=config_path.resolve().parent)
    if config.database.resolve() != database.resolve():
        raise ValueError(f"--database must match the restored configuration: {config.database}")
    if worker_journal is not None:
        worker = config.workers.get(manifest["worker_id"])
        if worker is None:
            raise ValueError("The snapshot settings do not define the backed-up worker")
        if worker.journal.resolve() != worker_journal.resolve():
            raise ValueError(
                f"--worker-journal must match the restored configuration: {worker.journal}"
            )
    completed = []
    try:
        private_copy(source / FILES[0], config_path)
        completed.append(config_path)
        for name, output in zip(FILES[1:], paths[1:], strict=False):
            sqlite_snapshot(source / name, output)
            completed.append(output)
    except BaseException:
        for path in completed:
            path.unlink()
        raise


def systemd_argument(arg: str) -> str:
    return json.dumps(arg.replace("%", "%%").replace("$", "$$"), ensure_ascii=False)


def systemd_unit(user: str, argv: list[str]) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user, re.IGNORECASE):
        raise ValueError("Use a valid systemd service account name")
    args = " ".join(map(systemd_argument, argv))
    return f"""[Unit]
Description=Jarvis coordinator
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
UMask=0077
ExecStart={args}
Restart=on-failure
RestartSec=3
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
"""


def launchd_plist(label: str, argv: list[str]) -> bytes:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]+", label):
        raise ValueError("Use a reverse-DNS launchd job label")
    return plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 5,
            "Umask": 0o077,
        }
    )


def render(args: argparse.Namespace) -> bytes:
    argv = [
        str(args.jarvis_bin.expanduser().absolute()),
        "--config",
        str(args.config.expanduser().absolute()),
    ]
    if args.env_file is not None:
        argv += ["--env-file", str(args.env_file.expanduser().absolute())]
    if args.platform == "launchd":
        argv += ["worker", "--id", args.worker_id, "--url", args.url]
        if args.ca_cert is not None:
            argv += ["--ca-cert", str(args.ca_cert.expanduser().absolute())]
        return launchd_plist(args.label, argv)

    if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
        raise ValueError("Set both --ssl-certfile and --ssl-keyfile")
    argv += ["serve", "--host", args.host, "--port", str(args.port)]
    if args.ssl_certfile is not None:
        argv += [
            "--ssl-certfile",
            str(args.ssl_certfile.expanduser().absolute()),
            "--ssl-keyfile",
            str(args.ssl_keyfile.expanduser().absolute()),
        ]
    return systemd_unit(args.user, argv).encode()


def main() -> None:
    parser = argparse.ArgumentParser(prog="jarvis-service")
    commands = parser.add_subparsers(dest="action", required=True)
    render_parser = commands.add_parser("render")
    platforms = render_parser.add_subparsers(dest="platform", required=True)
    mac = platforms.add_parser("launchd")
    mac.add_argument("--worker-id", required=True)
    mac.add_argument("--url", default="http://127.0.0.1:8765")
    mac.add_argument("--ca-cert", type=Path)
    mac.add_argument("--label", default="local.jarvis.worker")
    linux = platforms.add_parser("systemd")
    linux.add_argument("--user", required=True)
    linux.add_argument("--host", default="127.0.0.1")
    linux.add_argument("--port", type=int, default=8765)
    linux.add_argument("--ssl-certfile", type=Path)
    linux.add_argument("--ssl-keyfile", type=Path)
    for platform in (mac, linux):
        platform.add_argument("--jarvis-bin", type=Path, required=True)
        platform.add_argument("--config", type=Path, required=True)
        platform.add_argument("--env-file", type=Path)

    backup_parser = commands.add_parser("backup")
    backup_parser.add_argument("--config", type=Path, required=True)
    backup_parser.add_argument("--output", type=Path, required=True)
    backup_parser.add_argument("--worker-id")
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("--snapshot", type=Path, required=True)
    restore_parser.add_argument("--config", type=Path, required=True)
    restore_parser.add_argument("--database", type=Path, required=True)
    restore_parser.add_argument("--worker-journal", type=Path)

    args = parser.parse_args()
    try:
        if args.action == "render":
            sys.stdout.buffer.write(render(args))
        elif args.action == "backup":
            backup(args.config, args.output, args.worker_id)
        else:
            restore(args.snapshot, args.config, args.database, args.worker_journal)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"jarvis-service: {error}\n")


if __name__ == "__main__":
    main()
