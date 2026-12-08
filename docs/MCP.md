# Задачи Jarvis из Codex и Claude Code

Адаптер MCP запускается локально через stdio и обращается к тому же API Jarvis, что и остальные клиенты. Он использует отдельный токен устройства с выбранными проектами.

```sh
uv sync --locked --extra mcp --python 3.12
```

Запишите токен в приватный TOML-файл окружения так же, как для службы. Имя переменной по умолчанию — `JARVIS_MCP_TOKEN`. Укажите абсолютный путь к `.venv/bin/jarvis-mcp` и к этому файлу. Если координатор доступен через HTTPS с локальным центром сертификации, добавьте `--ca-cert /path/to/ca.pem`. [Файлы окружения и службы](INSTALL.md)

## Codex

Укажите сервер в настройках Codex для нужного проекта или учётной записи.

```toml
[mcp_servers.jarvis]
command = "/path/to/Jarvis/.venv/bin/jarvis-mcp"
args = ["--url", "http://127.0.0.1:8765", "--env-file", "/path/to/jarvis.env.toml"]
```

[Документация MCP в Codex](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## Claude Code

Выполните в проекте, для которого нужен сервер:

```sh
claude mcp add --scope local --transport stdio jarvis -- \
  "/path/to/Jarvis/.venv/bin/jarvis-mcp" \
  --url http://127.0.0.1:8765 \
  --env-file "/path/to/jarvis.env.toml"
```

[Документация MCP в Claude Code](https://code.claude.com/docs/en/mcp)

## Операции

| Инструмент | Что возвращает |
| --- | --- |
| `jarvis_create_task` | Созданная задача. При повторе передайте тот же ключ и запрос. |
| `jarvis_list_tasks` | Задачи доступных проектов. |
| `jarvis_get_task` | Статус и отчёт по задаче. |
| `jarvis_cancel_task` | Состояние после запроса на отмену. Дождитесь итогового статуса. |

Проверка запускает настоящий транспорт stdio, инструменты MCP и координатор на loopback. Ей не нужны модель или токен провайдера.

```sh
uv run --locked --extra mcp pytest -q tests/test_mcp.py
```
