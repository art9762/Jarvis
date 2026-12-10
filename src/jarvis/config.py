import os
import re
import stat
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class DeviceConfig(Settings):
    token_env: str = Field(min_length=1)
    projects: frozenset[str]


class ProjectConfig(Settings):
    path: Path
    base_ref: str = Field(default="main", min_length=1)
    checks: tuple[tuple[str, ...], ...] = ()

    @model_validator(mode="after")
    def validate_checks(self) -> "ProjectConfig":
        if any(not argv or not argv[0] for argv in self.checks):
            raise ValueError("Each check must specify an executable")
        return self


class ProviderConfig(Settings):
    dialect: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    token_env: str = Field(min_length=1)
    timeout: float = Field(default=90, gt=0, allow_inf_nan=False)


class WorkerConfig(Settings):
    token_env: str = Field(min_length=1)
    rating: int = 0
    projects: dict[str, ProjectConfig]
    worktrees: Path
    journal: Path
    codex_command: tuple[str, ...] = ("codex",)
    engine: Literal["codex", "provider", "claude"] = "codex"
    claude_command: tuple[str, ...] = ("claude",)
    provider: ProviderConfig | None = None
    timeout_seconds: float = Field(default=1800, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_command(self) -> "WorkerConfig":
        if not self.codex_command or not self.codex_command[0]:
            raise ValueError("codex_command must specify an executable")
        if not self.claude_command or not self.claude_command[0]:
            raise ValueError("claude_command must specify an executable")
        if self.engine == "provider" and self.provider is None:
            raise ValueError("The provider engine requires provider settings")
        return self


class CodexDialogueConfig(Settings):
    cwd: Path
    command: tuple[str, ...] = ("codex",)
    timeout: float = Field(default=90, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_command(self) -> "CodexDialogueConfig":
        if not self.command or not self.command[0]:
            raise ValueError("command must specify a Codex executable")
        return self


class CloudSpeechConfig(Settings):
    base_url: str
    token_env: str = Field(min_length=1)
    model: str = "gpt-4o-mini-transcribe"
    timeout: float = Field(default=20, gt=0, allow_inf_nan=False)


class SpeechConfig(Settings):
    whisper_model: Path
    piper_model: Path
    whisper_command: tuple[str, ...] = ("whisper-cli",)
    piper_command: tuple[str, ...] = ("piper",)
    ffmpeg_command: tuple[str, ...] = ("ffmpeg",)
    language: str = "ru"
    timeout: float = Field(default=90, gt=0, allow_inf_nan=False)
    cloud: CloudSpeechConfig | None = None


class TelegramConfig(Settings):
    token_env: str = Field(min_length=1)
    chat_id: int = Field(strict=True, ge=1, le=0xFF_FFFF_FFFF)


class MeetingConfig(Settings):
    speaker_model: Path | None = None
    speaker_threads: int = Field(default=1, ge=1, le=16)
    min_similarity: float = Field(default=0.75, ge=0, le=1)
    min_margin: float = Field(default=0.1, gt=0, le=2)


class Config(Settings):
    database: Path
    devices: dict[str, DeviceConfig]
    workers: dict[str, WorkerConfig]
    heartbeat_ttl: float = Field(default=10, gt=0, allow_inf_nan=False)
    dialogue: CodexDialogueConfig | None = None
    speech: SpeechConfig | None = None
    telegram: TelegramConfig | None = None
    meetings: MeetingConfig = Field(default_factory=MeetingConfig)

    @classmethod
    def load(cls, path: Path, *, base_dir: Path | None = None) -> "Config":
        path = path.expanduser().resolve()
        with path.open("rb") as stream:
            config = cls.model_validate(tomllib.load(stream))
        directory = path.parent if base_dir is None else base_dir

        def absolute(location: Path) -> Path:
            return (directory / location.expanduser()).absolute()

        config.database = absolute(config.database)
        if config.meetings.speaker_model is not None:
            config.meetings.speaker_model = absolute(config.meetings.speaker_model)
        if config.dialogue is not None:
            config.dialogue.cwd = absolute(config.dialogue.cwd)
        if config.speech is not None:
            config.speech.whisper_model = absolute(config.speech.whisper_model)
            config.speech.piper_model = absolute(config.speech.piper_model)
        for worker in config.workers.values():
            worker.worktrees = absolute(worker.worktrees)
            worker.journal = absolute(worker.journal)
            for project in worker.projects.values():
                project.path = absolute(project.path)
        return config


def read_token(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or not value.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError(f"Set {name} to a non-empty ASCII token without whitespace")
    return value


def load_environment(path: Path) -> None:
    with path.expanduser().open("rb") as stream:
        if os.fstat(stream.fileno()).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError("The environment file must be private to the service account")
        values = tomllib.load(stream)
    for name, value in values.items():
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            or not isinstance(value, str)
            or "\0" in value
        ):
            raise ValueError("The environment file must contain only string environment variables")
    for name, value in values.items():
        os.environ.setdefault(name, value)
