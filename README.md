# <img src="src/jarvis/panel_assets/mark.png" width="32" height="32" alt=""> Jarvis

> “Jarvis, build the project and message me when it’s done.”

Jarvis queues a task, finds an available machine with the right project and reports the results of its checks. Changes stay on a separate local Git branch for you to review and publish.

**[Start on a Mac](docs/TEXT_TASKS.md)** · [Web panel](docs/PANEL.md) · [API design](docs/ROADMAP.md) · [Test evidence](docs/ACCEPTANCE.md)

## What can I try?

| Version | Available today |
| --- | --- |
| [v0.1.0-alpha.1](https://github.com/art9762/Jarvis/releases/tag/v0.1.0-alpha.1) | Run the coordinator and worker on one Mac. Submit a [text task](docs/TEXT_TASKS.md) to Codex, request cancellation and inspect the report. No Raspberry Pi required. |
| [Development branch](CHANGELOG.md#unreleased) | Work toward `v0.1.0-alpha.2` includes [dialogue](docs/DIALOGUE.md), [voice and WAV exchange](docs/AUDIO.md), playback interruption and [Telegram notifications](docs/TELEGRAM.md). |
| [Hardware and services](docs/ACCEPTANCE.md) | Voice tests used recorded audio on a Mac. Telegram tests used a simulated Bot API. A physical Pi microphone and delivery to a personal chat still need verification. |

## Voice architecture

```mermaid
flowchart LR
    owner["Owner"] <-->|"Speech"| pi["Raspberry Pi 4 B<br/>Dialogue, API and queue"]
    client["ESP, phone<br/>or script"] <-->|"HTTPS"| pi
    pi <-->|"Task and report"| worker["Worker<br/>Git and checks"]
    pi -->|"Result"| telegram["Telegram"]
    classDef coordinator fill:#d0fc60,stroke:#557027,color:#152208,stroke-width:2px
    class pi coordinator
```

The planned Pi setup listens for the wake word “Jarvis” and recognizes Russian speech locally. In cloud mode the speech API receives only the active utterance. Interrupting playback lets you speak again while a task keeps running. To stop the task itself, request cancellation. External clients can exchange recorded speech over HTTPS.

## Guides for main

- **Operations** — [background services, backups and recovery](docs/INSTALL.md) and [upgrade testing](docs/UPGRADE.md).
- **Workers** — [Claude Code](docs/CLAUDE_CODE.md) and [custom providers](docs/PROVIDERS.md).
- **Clients and modes** — [MCP](docs/MCP.md), [meetings for up to three people](docs/MEETING.md) and [ESP32-S3 firmware](docs/ESP32.md).

## Development

Pick one task from the [roadmap](docs/ROADMAP.md) and use a separate branch. In the pull request, include your environment and the [checks you ran](docs/TEXT_TASKS.md).

[Changelog](CHANGELOG.md) · [Versioning](docs/VERSIONING.md) · [Agent instructions](AGENTS.md)

Jarvis is a noncommercial, open-source fan project inspired by Tony Stark’s voice assistant. Released under the [MIT license](LICENSE).
