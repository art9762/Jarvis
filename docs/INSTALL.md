# Запуск служб и резервные копии

Jarvis можно запускать в терминале или как службу. Для фонового запуска используйте ту же версию пакета и тот же конфигурационный файл, что и при ручной проверке. Настройка Git-репозитория и штатного входа Codex описана в [текстовом сценарии](TEXT_TASKS.md).

## Установка

Скачайте wheel выбранного [релиза](https://github.com/art9762/Jarvis/releases) и файл `SHA256SUMS.txt`, затем сравните контрольную сумму wheel из этого файла. Для среды, собранной из исходников, выполните `uv sync --locked --python 3.12` на коммите выбранного тега. Используйте абсолютные пути к `.venv/bin/jarvis` и `.venv/bin/jarvis-service` из этого checkout.

Для службы создайте отдельный TOML-файл окружения с доступом `0600`. Имена переменных совпадают со значениями `token_env` в конфигурации Jarvis. Координатору передайте токены зарегистрированных клиентов и исполнителей, исполнителю — только его токен. Файл окружения содержит строки верхнего уровня, например `JARVIS_MAC_TOKEN = "значение"`. Переданные процессу переменные имеют приоритет. Конфигурация допускает запуск вручную через `jarvis --config /path/to/jarvis.local.toml --env-file /path/to/jarvis.env.toml serve`.

## Исполнитель macOS через launchd

Сгенерируйте plist после проверки ручного запуска. В примере `JARVIS_BIN` и `SERVICE_BIN` указывают на исполняемые файлы в домашнем каталоге учётной записи, где настроен штатный CLI. В конфигурации задайте абсолютные пути к Codex и к командам проверок вне системного PATH.

```sh
mkdir -p "$HOME/Library/LaunchAgents"
"$SERVICE_BIN" render launchd \
  --jarvis-bin "$JARVIS_BIN" \
  --worker-id mac \
  --url https://jarvis.example:8765 \
  --ca-cert "/path/to/local-ca.pem" \
  --config "/path/to/jarvis.local.toml" \
  --env-file "/path/to/jarvis.env.toml" \
  > "$HOME/Library/LaunchAgents/local.jarvis.worker.plist"
plutil -lint "$HOME/Library/LaunchAgents/local.jarvis.worker.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.jarvis.worker.plist"
```

Для остановки используйте `launchctl bootout "gui/$(id -u)/local.jarvis.worker"`. При повторном запуске сохраняйте каталог рабочего дерева и SQLite-журнал исполнителя.

## Координатор Linux через systemd

Сгенерируйте unit от имени оператора. Учётная запись `jarvis` должна читать конфигурацию, ключ TLS и свой TOML-файл окружения, а также иметь право записи в каталог SQLite. Путь загрузки выполняемого файла должен быть доступен этой учётной записи.

```sh
"$SERVICE_BIN" render systemd \
  --jarvis-bin "$JARVIS_BIN" \
  --user jarvis \
  --host 0.0.0.0 \
  --config /etc/jarvis/jarvis.local.toml \
  --env-file /etc/jarvis/jarvis.env.toml \
  --ssl-certfile /etc/jarvis/cert.pem \
  --ssl-keyfile /etc/jarvis/key.pem > jarvis.service
systemd-analyze verify ./jarvis.service
sudo install -m 0644 jarvis.service /etc/systemd/system/jarvis.service
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis
```

Для проверки состояния используйте `systemctl status jarvis`, для вывода службы — `journalctl -u jarvis`.

### Приёмка службы в CI

Linux x64 и ARM64 в GitHub Actions запускают установленный Jarvis под штатным systemd. Проверка создаёт временный unit в `/run/systemd/system`, работает от имени учётной записи раннера и использует отдельные SQLite, токен и loopback-порт. Она создаёт задачу, перезапускает службу, сверяет ID и идемпотентный повтор, запрашивает отмену и проверяет, что журнал сохраняет HTTP-события без токена и текста задачи. Сценарий останавливает и удаляет временный unit после прогона.

Для повторения внутри отдельной Linux-ВМ с systemd как PID 1 установите Jarvis в окружение `uv` и запустите команду от непривилегированной учётной записи с доступным `sudo -n`.

```sh
uv sync --locked --all-extras --python 3.12
uv run --locked --all-extras python scripts/verify_systemd.py
```

Флаг `--render-only` проверяет генерацию unit и права временных файлов на Mac или Linux без запуска служб. Проверка на физическом Raspberry Pi проводится отдельно.

## Обновление и восстановление

Перед изменением версии остановите службы. Запустите `jarvis-service backup` рядом с координатором. Он создаёт закрытый каталог с копией настроек и согласованным снимком SQLite. На машине с координатором и исполнителем передайте `--worker-id mac`, чтобы включить рабочий журнал. Для этой операции оба файла SQLite должны быть доступны на машине, запускающей команду.

```sh
"$SERVICE_BIN" backup --config "/path/to/jarvis.local.toml" --output "/path/to/new-backup"
```

Храните токены, ключ TLS, рабочие деревья Git и журнал удалённого исполнителя в собственной резервной копии. Эти файлы не входят в снимок координатора.

Для восстановления с остановленными службами сохраните текущие файлы под отдельными именами. Запустите `jarvis-service restore` со свободными путями. Путь `--database` должен совпадать с `database` в сохранённом TOML. Относительные пути отсчитываются от каталога будущего файла `--config`.

```sh
"$SERVICE_BIN" restore \
  --snapshot "/path/to/new-backup" \
  --config "/path/to/jarvis.local.toml" \
  --database "/path/to/.jarvis/coordinator.sqlite3"
```

Для восстановления журнала передайте `--worker-journal` с путём из поля `journal` того исполнителя, который включён в снимок. Чтобы изменить имена или абсолютные пути, отредактируйте `jarvis.toml` в отдельной копии снимка перед восстановлением. Проверьте остальные относительные пути при переносе конфигурации. После обновления или восстановления проверьте список задач и совпадение ID ранее созданной задачи. На Linux и macOS автоматические тесты проверяют резервное копирование, восстановление и сохранение задач. Физический прогон unit на Raspberry Pi входит в приёмку устройства.
