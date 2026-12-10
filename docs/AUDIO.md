# Звук и внешний клиент Jarvis

Координатор принимает отдельные аудиореплики в формате WAV PCM 16 бит, 16 кГц, моно, до 30 секунд. Локальный терминал распознаёт слово активации, определяет границы реплики и озвучивает ответы. Дежурный звук обрабатывается локально в кольцевом буфере в памяти. В API уходит активная реплика с коротким фрагментом перед ней. При обычной настройке распознавание и синтез выполняются на машине с координатором.

## Речевые движки

Понадобятся `whisper-cli` из whisper.cpp, многоязычная модель Whisper, Piper с русской моделью и соседним файлом `.onnx.json`, а также FFmpeg для перевода результата Piper в PCM 16 кГц. Для установки Piper отдельно от Jarvis подходит `uv tool install piper-tts==1.9.0`. Убедитесь, что `whisper-cli --help`, `piper --help` и `ffmpeg -version` работают от имени сервиса. [Модели whisper.cpp](https://github.com/ggml-org/whisper.cpp/tree/master/models) · [CLI Piper](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/CLI.md) · [Модель Irina](https://huggingface.co/rhasspy/piper-voices/blob/main/ru/ru_RU/irina/medium/MODEL_CARD)

В локальной конфигурации координатора добавьте раздел.

```toml
[speech]
whisper_model = "/absolute/path/to/ggml-tiny.bin"
piper_model = "/absolute/path/to/ru_RU-irina-medium.onnx"
whisper_command = ["whisper-cli", "-t", "4"]
piper_command = ["piper"]
ffmpeg_command = ["ffmpeg"]
language = "ru"
timeout = 90
```

Команды задаются массивами аргументов. Для бинарника вне `PATH` укажите абсолютный путь. Координатор использует временный приватный каталог для обработки активного WAV и удаляет его после завершения. Текст для Piper подаётся в стандартный вход.

Чтобы включить облачное распознавание активной реплики, добавьте `[speech.cloud]` с HTTPS `base_url`, `token_env`, `model` и `timeout`. Например, для OpenAI укажите `base_url = "https://api.openai.com/v1"`, `token_env = "JARVIS_SPEECH_API_KEY"` и `model = "gpt-4o-mini-transcribe"`. Ключ передайте координатору через окружение. Если запрос распознавания не удался, координатор использует локальное распознавание. Синтез остаётся локальным. [API транскрипции OpenAI](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create)

## Запись и воспроизведение через API

Запустите координатор по [инструкции для текстовых задач](TEXT_TASKS.md). Клиент читает `JARVIS_PHONE_TOKEN` из окружения. Параметр `--token-env` выбирает другое имя переменной. По умолчанию используется HTTP на loopback, для подключения по сети укажите `--url https://jarvis.example:8765` и, при своём центре сертификации, `--ca-cert /path/to/ca.pem` перед подкомандой.

```sh
uv run --locked python -m jarvis.client session-create --project demo
```

Скопируйте `id` из ответа в `SESSION_ID` и отправьте текст или запись. Код завершения команды с `--wait` учитывает итог хода.
При обрыве связи во время опроса `jarvis-voice` и клиент с `--wait` или `--audio-out` продолжают ждать ответ по ID принятой реплики до истечения времени ожидания.

```sh
uv run --locked python -m jarvis.client turn-text "$SESSION_ID" "Какие задачи сейчас выполняются?" --wait
pw-record --rate 16000 --channels 1 --format s16 --sample-count 80000 request.wav
uv run --locked python -m jarvis.client turn-wav "$SESSION_ID" request.wav --key example-audio-1 --audio-out reply.wav
pw-play reply.wav
```

На Mac готовый файл можно привести к формату команды через `ffmpeg -i input.wav -ac 1 -ar 16000 -c:a pcm_s16le request.wav` и проиграть ответ через `afplay reply.wav`. В API также доступны `turn-get ID` и `turn-audio ID reply.wav`. При повторной отправке сохраните ключ `--key` и тот же файл. Для фоновых задач предусмотрены `task-create PROJECT PROMPT`, `task-list`, `task-get ID` и `task-cancel ID`. [Справочник PipeWire для записи и воспроизведения](https://docs.pipewire.org/page_man_pw-cat_1.html)

## Терминал с микрофоном

Режим `--manual` запускает запись реплики после Enter или сигнала `SIGUSR1` процессу. В остальных режимах терминал использует sherpa-onnx. Реплика завершается после паузы. Три последовательных 20-миллисекундных кадра речи во время озвучки или ручной триггер останавливают проигрыватель. Эта реплика становится следующим ходом диалога. Для отмены фоновой задачи нужна отдельная команда.

```sh
uv run --locked python -m jarvis.voice_terminal --manual --project demo
```

На Mac передайте `--capture 'ffmpeg -nostdin -loglevel error -f avfoundation -i :0 -ac 1 -ar 16000 -f s16le pipe:1'` и `--play 'afplay {wav}'`. Выберите номер своего аудиовхода и разрешите терминалу доступ к микрофону в настройках macOS. По умолчанию текст ответа не печатается. В интерактивном сеансе его можно вывести флагом `--show-replies`.

На Pi подключите источник и выход модуля подавления эха PipeWire. Пример пользовательского файла `~/.config/pipewire/pipewire.conf.d/90-jarvis-aec.conf`.

```spa
context.modules = [
    { name = libpipewire-module-echo-cancel
      args = {
          library.name = aec/libspa-aec-webrtc
          source.props = { node.name = "jarvis-capture" }
          sink.props = { node.name = "jarvis-playback" }
      }
    }
]
```

После загрузки модуля задайте клиенту `--capture 'pw-record --target jarvis-capture --latency 20ms --rate 16000 --channels 1 --format s16 --raw -'` и `--play 'pw-play --target jarvis-playback --latency 40ms {wav}'`. Подберите RMS-порог `--speech-rms` при включённой колонке и паузу `--silence-ms` по своей речи. [Модуль подавления эха PipeWire](https://docs.pipewire.org/page_module_echo_cancel.html)

### Слово активации

Для локального распознавания подходит потоковый набор Zipformer zh-en 3M с моделями `chunk-8` и фонемной разметкой английского имени Jarvis. Задайте метку `Джарвис` в своём файле `keywords.txt`.

```text
JH AA1 R V AH0 S @Джарвис
```

Пример запуска с распакованными моделями. Значения чувствительности ниже проверены только на синтетических фразах и служат отправной точкой для подбора на устройстве.

```sh
KWS=/absolute/path/to/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20
uv run --locked --extra voice jarvis-voice \
  --project demo --tokens "$KWS/tokens.txt" \
  --encoder "$KWS/encoder-epoch-13-avg-2-chunk-8-left-64.int8.onnx" \
  --decoder "$KWS/decoder-epoch-13-avg-2-chunk-8-left-64.onnx" \
  --joiner "$KWS/joiner-epoch-13-avg-2-chunk-8-left-64.int8.onnx" \
  --keywords-file /absolute/path/to/keywords.txt --keyword 'Джарвис' \
  --sherpa-score 2 --sherpa-threshold 0.1 --sherpa-beam 12 --preroll-ms 480 \
  --capture 'pw-record --target jarvis-capture --latency 20ms --rate 16000 --channels 1 --format s16 --raw -' \
  --play 'pw-play --target jarvis-playback --latency 40ms {wav}'
```

[Подготовка модели и список слов для sherpa-onnx](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html) · [Потоковый API распознавания слова](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/keyword-spotter.py)

## Проверки

На Mac ARM64 синтетическая фраза Piper 1.9.0 прошла нормализацию FFmpeg 7.1 до PCM 16 кГц и распознавание whisper.cpp 1.9.6. Sherpa-onnx 2.0.3 обнаружил слово в штатной английской записи и в трёх синтетических русских примерах после подбора параметров. Для программы терминала автоматические тесты проверяют ограничение WAV, запуск внешних бинарников, доставку через клиент, передачу в облако через HTTP-имитатор и перебивание воспроизведения. Точность и задержка с физическим микрофоном, эхо на Pi и живой облачный API остаются отдельными проверками.

## Общий микрофон на встрече

Для встречи создайте запись с именами участников и скопируйте `id` из результата. Чтобы открыть уже созданную встречу и прочитать ID участников, вызовите `meeting-open ID`.

```sh
uv run --locked python -m jarvis.client meeting-create 'Алиса' 'Борис'
uv run --locked python -m jarvis.client meeting-open "$MEETING_ID"
uv run --locked python -m jarvis.voice_terminal --meeting-id "$MEETING_ID"
```

В режиме встречи терминал выделяет реплики по голосовой активности и паузам в том же 16-кГц потоке. Запись начинается от речи без слова активации. При `--manual` начало каждой реплики задаётся через Enter или `SIGUSR1`. Используйте тот же параметр `--capture` для выбора общего микрофона. Пока одна реплика обрабатывается, терминал держит до трёх следующих WAV в памяти и отправляет их по очереди. Если очередь заполнена, терминал просит повторить последнюю реплику.

Терминал печатает имя говорящего и ID реплики. Когда не удалось определить говорящего, он выводит ID реплики и список участников для уточнения. Текст печатается только с `--show-replies`. Прочитать записанные реплики, уточнить говорящего или вручную отправить WAV можно из другого терминала с тем же токеном.

```sh
uv run --locked python -m jarvis.client meeting-turns "$MEETING_ID"
uv run --locked python -m jarvis.client meeting-wav "$MEETING_ID" turn.wav --key meeting-turn-1
uv run --locked python -m jarvis.client meeting-assign "$MEETING_ID" "$TURN_ID" "$PARTICIPANT_ID"
uv run --locked python -m jarvis.client meeting-enroll "$MEETING_ID" "$PARTICIPANT_ID" sample.wav
```

Для WAV с известным говорящим передайте `meeting-wav ... --speaker ID`. Образец для `meeting-enroll` содержит голос одного участника. Режим общего микрофона рассчитан на реплики по очереди. [Атрибуция говорящих и согласование плана](MEETING.md)
