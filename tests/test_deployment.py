import os
import plistlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from jarvis.config import Config, load_environment
from jarvis.core import Queue
from jarvis.deployment import backup, launchd_plist, restore, systemd_unit
from jarvis.storage import SQLiteStore


def test_service_definitions_keep_arguments_and_quote_paths():
    argv = [
        "/Library/Jarvis Worker/bin/jarvis",
        "--config",
        "/Library/Jarvis 100%/$literal.toml",
        "worker",
        "--id",
        "mac",
    ]
    result = plistlib.loads(launchd_plist("local.jarvis.mac", argv))
    assert result["ProgramArguments"] == argv
    assert "EnvironmentVariables" not in result
    unit = systemd_unit("jarvis", argv)
    assert "User=jarvis" in unit
    assert 'ExecStart="/Library/Jarvis Worker/bin/jarvis"' in unit
    assert '"/Library/Jarvis 100%%/$$literal.toml"' in unit
    with pytest.raises(ValueError):
        systemd_unit("root\nExecStart=/bin/sh", argv)


def test_secret_file_only_loads_private_string_values(tmp_path, monkeypatch):
    monkeypatch.delenv("JARVIS_EXAMPLE_TOKEN", raising=False)
    monkeypatch.setenv("JARVIS_EXISTING_TOKEN", "from-process")
    env = tmp_path / "env.toml"
    env.write_text('JARVIS_EXAMPLE_TOKEN = "test-only"\nJARVIS_EXISTING_TOKEN = "file"\n')
    env.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        load_environment(env)
    env.chmod(0o600)
    load_environment(env)
    assert os.environ["JARVIS_EXAMPLE_TOKEN"] == "test-only"
    assert os.environ["JARVIS_EXISTING_TOKEN"] == "from-process"
    env.write_text('JARVIS_OTHER_TOKEN = "test-only"\nJARVIS_INVALID = false')
    with pytest.raises(ValueError, match="string"):
        load_environment(env)
    assert "JARVIS_OTHER_TOKEN" not in os.environ


def test_backup_snapshot_and_restore_without_overwriting(tmp_path: Path):
    config_path = tmp_path / "jarvis.toml"
    config_path.write_text(
        """database = "live.sqlite"
devices = {}
[workers.mac]
token_env = "JARVIS_DEPLOY_TEST_TOKEN"
projects = {}
worktrees = "worktrees"
journal = "worker.sqlite"
"""
    )
    config = Config.load(config_path)
    queue = Queue(SQLiteStore(config.database), {})
    original = queue.create_task("owner", "demo", "keep this task", "old-key")
    queue.cancel_task(original.id, frozenset({"demo"}))
    with closing(sqlite3.connect(config.workers["mac"].journal)) as worker_db, worker_db:
        worker_db.execute("CREATE TABLE journal(message TEXT)")
        worker_db.execute("INSERT INTO journal VALUES ('existing attempt')")

    snapshot = tmp_path / "snapshot"
    backup(config_path, snapshot, "mac")
    queue.create_task("owner", "demo", "after the snapshot", None)
    output = tmp_path / "recovered"
    output.mkdir()
    settings, database, worker = (
        output / name
        for name in (
            "jarvis.toml",
            "live.sqlite",
            "worker.sqlite",
        )
    )
    with pytest.raises(ValueError, match="--database must match"):
        restore(snapshot, settings, output / "renamed.sqlite", worker)
    assert not list(output.iterdir())

    with pytest.raises(ValueError, match="--worker-journal must match"):
        restore(snapshot, settings, database, output / "renamed-worker.sqlite")
    assert not list(output.iterdir())

    restore(snapshot, settings, database, worker)
    recovered_config = Config.load(settings)
    assert recovered_config.database == database
    recovered = Queue(SQLiteStore(database), {})
    tasks = recovered.list_tasks(frozenset({"demo"}))
    assert [(task.id, task.status) for task in tasks] == [(original.id, "cancelled")]
    assert recovered.create_task("owner", "demo", original.prompt, "old-key").id == original.id
    with closing(sqlite3.connect(worker)) as worker_db:
        assert worker_db.execute("SELECT message FROM journal").fetchone() == ("existing attempt",)
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (settings, database, worker))
    with pytest.raises(FileExistsError):
        restore(snapshot, output / "untouched.toml", database)
    assert not (output / "untouched.toml").exists()
    assert database.is_file()
