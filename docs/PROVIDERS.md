# Внешние провайдеры

Адаптеры используют выбранный протокол, базовый URL API, точный ID модели и отдельный ключ. Указывайте префикс API в `base_url`, например `https://api.openai.com/v1`. Jarvis добавляет путь выбранной операции.

| Значение `dialect` | Операция | Аутентификация |
| --- | --- | --- |
| `openai_chat_completions` | `POST /chat/completions` | Bearer |
| `openai_responses` | `POST /responses` | Bearer |
| `anthropic_messages` | `POST /messages` | `x-api-key` и `anthropic-version` |

Для удалённого провайдера используется HTTPS. HTTP поддерживается на loopback для локальной разработки. Ключ передаётся только в заголовке исходного запроса. Jarvis завершает запрос при перенаправлении и сообщает код HTTP без тела ответа провайдера.

## Обмен вызовами инструментов

Запросы и результаты инструментов связаны по ID вызова. Jarvis проверяет имена вызываемых инструментов по списку доступных, принимает JSON-объект аргументов и возвращает результаты каждому вызову. Для Anthropic несколько результатов группируются в одно сообщение. Для Responses Jarvis запрашивает `store: false` и повторно передаёт типизированные элементы истории, включая зашифрованные элементы рассуждения, если они есть в ответе. [OpenAI Function Calling](https://developers.openai.com/api/docs/guides/function-calling) · [OpenAI Responses и данные сессии](https://developers.openai.com/api/docs/guides/reasoning) · [Anthropic Messages и инструменты](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)

Запросы имеют предельный размер и тайм-аут. После сетевой ошибки Jarvis не повторяет платный запрос автоматически. По завершении хода адаптер возвращает текст и структурированные вызовы. Протоколы проверяются с имитацией HTTP.

## CheapVibeCode

В публичной инструкции сервиса указан базовый URL `https://ru.cheapvibecode.ru/v1`. ID выберите по каталогу самого сервиса. Для живого теста нужен ключ от своего аккаунта и модель, которая проходит проверку инструментов. [Документация CheapVibeCode](https://cheapvibecode.ru/en/docs)

## Исполнитель с API модели

Отдельный исполнитель может выполнять кодовые задачи через любой из описанных контрактов.

```toml
[workers.api_mac]
engine = "provider"
token_env = "JARVIS_API_WORKER_TOKEN"
worktrees = ".jarvis/api-worktrees"
journal = ".jarvis/api-worker.sqlite3"

[workers.api_mac.provider]
dialect = "openai_chat_completions"
base_url = "https://ru.cheapvibecode.ru/v1"
model = "model-id-from-your-provider"
token_env = "JARVIS_PROVIDER_API_KEY"

[workers.api_mac.projects.demo]
path = "/absolute/path/to/repository"
base_ref = "main"
checks = [["git", "diff", "--check"]]
```

Задайте ID модели из доступного списка провайдера. Токены Jarvis и ключ API задаются отдельно в окружении. Запустите исполнителя командой `uv run --locked jarvis worker --id api_mac`. Обычный исполнитель сохраняет штатный вход Codex.

Перед отправкой запроса проекта Jarvis проверяет два хода с инструментом: модель вызывает запись файла в одноразовом подкаталоге рабочего дерева и получает проверенный результат. Если этот обмен не прошёл, задача получает статус ошибки. Для самой задачи модель может просматривать каталоги, читать, записывать, изменять и удалять UTF-8 файлы в Git worktree. Git-метаданные и символические ссылки защищены. Заданные в проекте проверки запускает локальный исполнитель, а отчёт содержит их реальные коды завершения.

Автоматические тесты проверяют три контракта через имитаторы API и выполняют пробу инструментов и проверки в реальном временном Git worktree. Живой вызов CheapVibeCode требует настроенного ключа и выбранной модели.
