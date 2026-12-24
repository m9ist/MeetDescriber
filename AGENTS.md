# MeetDescriber — инструкции для агентов

## Описание проекта
Кроссплатформенное desktop-приложение (Windows + macOS, Python + tkinter) которое:
- записывает аудио с системного loopback (WASAPI на Windows, Core Audio Tap на Mac) + микрофон, во время Google Meet
- автоматически стартует/останавливает запись через Chrome Extension (Native Messaging)
- транскрибирует через GigaAM (Sber, native RU, default на Windows) либо faster-whisper, mlx-whisper на Mac — выбор через `TRANSCRIPTION_ENGINE`
- диаризует через pyannote.audio 4.x (CUDA на Windows, CPU на Mac)
- генерирует три документа: транскрипцию, смысловой анализ, follow-up через Claude Code CLI или pi (выбор в окне этапа)
- показывает всё через tray/menubar иконку + tkinter диалоги

## Agent skills

### Issue tracker

Задачи и спеки живут в GitHub Issues репы `m9ist/MeetDescriber`, команды через `gh`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: один `GLOSSARY.md` в корне, решения в `docs/adr/`. See `docs/agents/domain.md`.

## Контракт репы

### Команды проверки

Ими доказывается готовность Таски. Запускать из корня репы.

| Что | Команда |
|---|---|
| Сборка | `python -m compileall -q app tools tests config.py prompts.py setup.py` |
| Импорт | `python -c "import app.main, app.processing.pipeline, app.ui.dialogs"` |
| Линт | `python -m pyflakes app tools tests config.py prompts.py setup.py` |
| Тесты | `python -m pytest tests` |

Особенности:

- На 2026-12-23 pyflakes выдаёт 15 замечаний и код 1 на чистом дереве. Требование к Таске: новых не добавлять.
- pytest и pyflakes ставятся отдельно: `pip install -r requirements-dev.txt`.
- Тесты идут около 25 секунд, сеть и настоящие модели не нужны: вместо агентов работает `tests/fake_agent.py`.
- Импорт `app.main` в `app.log` не пишет: лог и обработчики процесса открывает `_init_process()`, только при запуске `python -m app.main`. Держит это `tests/test_main_import.py`.
- `python setup.py` сюда не входит: это ручная диагностика звука, моделей и Chrome на живой машине.

### Выкат

**Выката нет.** Стенда нет, проверка руками — локальным запуском: выйти из приложения через трей и запустить заново (`python -m app.main` или `start_windows.vbs`).

Запускать из основного чекаута. В отдельном git worktree нет ни `.env`, ни `data/`, поэтому приложение там откроется без встреч. Второй экземпляр рядом с первым не получает события из Chrome: порт моста уже занят.

### Общие файлы

Две задачи, которые правят один из этих файлов, параллельно не вести.

- `AGENTS.md`, `CLAUDE.md`, `GLOSSARY.md`, `docs/adr/**`
- `app/main.py` — связывает трей, окна, запись и обработку
- `app/processing/pipeline.py` — порядок этапов и статусы
- `app/storage/db.py` — схема БД и миграции
- `config.py`, `prompts.py`
- `requirements-*.txt`

### Карта модулей

| Путь | Что там | Куда класть новое |
|---|---|---|
| `app/main.py` | Точка входа, класс `App`, event loop: ручной на Mac, `mainloop` на Windows | Только связывание частей. Логику — в профильный модуль |
| `app/capture/` | `AudioCapture`: WASAPI loopback (Win), Core Audio Tap (Mac, `mac_tap.py`), фильтр тишины, drift warning; оценка качества чанков — `quality.py` и его worker `quality_worker.py` (Win) | Всё про захват звука |
| `app/diarization/` | `pyannote_diarizer.py` (тонкий фасад), `diarize_worker.py` (отдельный процесс, CUDA) | Код с PyTorch — только в worker |
| `app/transcription/` | `backend.py` (factory), GigaAM, faster-whisper, mlx-whisper и их worker'ы | Новый движок — свой backend плюс свой worker, выбор в `backend.py` |
| `app/processing/` | `pipeline.py` (порядок этапов), `analysis.py`, `followup.py`, `agents.py` (запуск Claude и pi), `worker_control.py` (пауза и остановка ML-процессов) | Этапы обработки. Без tkinter |
| `app/storage/` | `db.py` (SQLite и миграции), `file_manager.py` (чанки, пути документов), `meetings_repo.py` (запросы для окна совещаний) | Новая колонка — `ALTER TABLE` в `init_db()`, старые миграции не править |
| `app/ui/` | Трей, диалоги, спектр, статус-окно, уведомления, окно совещаний, `mac_window.py` (`harden_for_mac`), `user_actions.py` (`log_action`) | Новое окно — отдельный файл |
| `app/extension/` | Расширение Chrome, Native Messaging host, `install_host.py` | Всё про связь с Chrome |
| `config.py` | Пути, константы, выбор движка, модели Claude, поиск Claude и pi, `IS_MAC` / `IS_WINDOWS` | Любая настройка и лимит |
| `prompts.py` | Шаблоны промптов анализа и follow-up | Тексты промптов |
| `tests/` | pytest: `agents.py` с подставным агентом | `test_<модуль>.py` |
| `tools/` | `transcribe_file.py` — разовая транскрипция файла без БД (`docs/TRANSCRIBE_FILE.md`); `legacy/` | Разовые утилиты |
| `research/` | Сравнение движков транскрипции (`research/transcribe_compare/README.md`) | Эксперименты, приложение отсюда ничего не импортирует |
| `vendor/audiotee/` | Swift-CLI для захвата звука на Mac | Чужой код, без нужды не править |

Данные лежат в `data/`, в git не попадают: `documents/` (готовые MD-файлы), `recordings/` (WAV-чанки по сессиям), `meets.db`, `agent_choice.json` (агент и модель последнего запуска).

### Конвенции кода

Наблюдаемое в коде:

- **Рантайм:** Python 3.10 на Windows, 3.11 на Mac. Код должен работать на обоих.
- **Формат:** форматтера нет. Держаться стиля соседнего кода.
- **Типы:** у большинства функций указаны типы аргументов и результата.
- **Язык:** комментарии, docstring и тексты интерфейса на русском, имена на английском. Комментарий объясняет причину.
- **Логи:** `logging` с `%`-подстановкой, не f-строки.
- **Ошибки:** пойманное исключение логируется со стектрейсом (`exc_info=True`) или пробрасывается. В старом коде есть `except: pass`, новых не добавлять; намеренный пропуск объяснять комментарием.
- **UI:** каждое действие пользователя — через `log_action`. Отложенные вызовы — через `App._schedule`, не через `after()`.
- **Коммиты:** `feat|fix|docs|refactor|chore(область): …` на русском, в теле причина изменения.
- **Тесты:** pytest в `tests/`. Проверяют то, что видно снаружи модуля, а не порядок внутренних вызовов.

### Словарь стадий

Конвейер `pack` / `task-pipeline` здесь не используется, поэтому меток стадий нет. Единственная рабочая метка — `ready-for-agent`: спека или задача готова к работе агента. Задачи берутся через `/implement` и закрываются в GitHub Issues.

## Стек
- Python 3.10/3.11, tkinter, pystray, Pillow
- Windows транскрипция: **GigaAM v4_rnnt** (Sber native RU, default; пакет gigaam 1.0.0 из git, на PyPI v4 нет) либо **faster-whisper** (large-v3, CUDA). Switch через `config.TRANSCRIPTION_ENGINE`.
- Mac транскрипция: mlx-whisper (whisper-large-v3-mlx, Apple Silicon)
- Захват: PyAudioWPatch (Win, WASAPI loopback) / `vendor/audiotee` Swift-CLI поверх Core Audio Taps (Mac, macOS 14.4+) + sounddevice (mic); WAV-чанки 10 с на Windows и 30 с на Mac (`config.CHUNK_DURATION_SEC`; mic-driven, mix-on-flush)
- pyannote.audio 4.0.4 (CUDA на Win, CPU на Mac), SQLite (app/storage/db.py)
- PyTorch (Win): **2.8.0+cu128** — ставится отдельно с индекса `cu128` до `requirements-windows.txt`. Ниже 2.8 нельзя (требование pyannote 4.x), выше без нужды не поднимать — torchcodec 0.7 совместим только с 2.8; с PyPI на Windows приезжает сборка без CUDA
- ffmpeg: через `static-ffmpeg` pip-пакет (бандлит бинарь, без admin)
- LLM: Claude Code CLI или pi отдельным процессом, `cwd` = корень проекта. Флаги — в `AgentRunner.command()`
- **Anthropic API намеренно не используется**: корпоративные Google Workspace аккаунты не разрешают подключать сторонние OAuth/API приложения. Используем только CLI.

## Запуск
```bash
# Mac — двойной клик из Finder (без Terminal):
bash create_mac_app.sh   # создаёт MeetDescriber.app
open MeetDescriber.app    # или двойной клик в Finder
# Mac — из терминала:
source .venv/bin/activate && python -m app.main
# логи: tail -f app.log

# Windows
python -m app.main
# логи: Get-Content app.log -Wait
# или двойной клик: start_windows.vbs (лончер кладёт stderr в app.err.log)
```

## Диагностика
```bash
# Проверка всех гипотез (H1–H8): WASAPI, BlackHole, whisper, pyannote, native messaging
python setup.py            # setup.py — это диагностический скрипт, не сборочный

# Mac: пересборка audiotee + .app бандла (требует Xcode CLT для swift)
bash create_mac_app.sh

# Тест аудио-захвата BlackHole (legacy — больше не используется на macOS 14.4+):
python tools/legacy/test_blackhole.py
```

## Переменные окружения (.env)
```
HUGGINGFACE_TOKEN=...        # обязательно — gated pyannote (speaker-diarization-community-1) + GigaAM longform VAD
CLAUDE_CLI=...               # опционально — путь к claude CLI (иначе автодетект)
PI_CLI=...                   # опционально — путь к pi (иначе ~/.pi/agent/bin, затем PATH)
TRANSCRIPTION_ENGINE=gigaam  # опционально: gigaam (default Win) | whisper
GIGAAM_MODEL=v4_rnnt         # опционально: v4_rnnt (default) | v4_ctc | v3_e2e_rnnt | v3_rnnt | v3_e2e_ctc | v3_ctc
```
Автодетект claude CLI: `%APPDATA%\Claude\claude-code\*\claude.exe` (Win), `~/.local/bin/claude` и другие типичные места (Mac), затем `PATH`. Не найден — в окне этапа «Claude не найден».

`HUGGINGFACE_TOKEN` копируется в `HF_TOKEN` (faster-whisper и gigaam читают разные имена).

## Правила разработки
- **Коммитить без запроса подтверждения** — пользователь разрешил
- **Пушить ТОЛЬКО по явному запросу или разрешению пользователя** — `git push` сам по себе не выполнять; каждый пуш требует отдельного «пушни»/«запушь» от пользователя
- **Не создавать ветки** — работаем напрямую в `main`
- Все изменения — напрямую в файлы, без временных скриптов
- Логи пишутся в `app.log` (root проекта). Ротация при старте: если файл >20 МБ, предыдущий уезжает в `app.log.1`. Рядом `app.err.log` — stderr от лончера (в норме пустой, туда падает только то, что не доходит до логгера: например traceback ошибки импорта)
- `.env` содержит секреты — никогда не коммитить (уже в .gitignore)

## Ключевые архитектурные решения

### Subprocess-изоляция тяжёлых ML-этапов (Windows)
ctranslate2 (faster-whisper) и PyTorch (pyannote/gigaam) бандлят **разные** версии `cudnn64_9.dll`. Совместная загрузка в один процесс → stack corruption (0xC0000409, BEX64) через ~8 минут работы, процесс убивается Windows без traceback. Решение — три отдельных worker-процесса:

- `app/diarization/diarize_worker.py` — pyannote + PyTorch на CUDA
- `app/transcription/transcribe_worker.py` — ctranslate2 (faster-whisper), **`sys.modules["torch"] = None`** до `import ctranslate2` (иначе ctranslate2/converters/transformers.py делает `import torch` транзитивно)
- `app/transcription/gigaam_worker.py` — gigaam + PyTorch на CUDA

Все workers стартуются через `subprocess.Popen([sys.executable, "-u", worker.py, ...])` с `PYTHONUNBUFFERED=1`, `bufsize=1`. Stdout = JSON-результат, stderr = логи + `PROGRESS:cur/total` (транскрипция) или `STEP:<шаг pyannote>` (диаризация: статус-окно показывает шаг и таймер этапа, время каждого шага — `step … done in N s` в логе). Parent читает stderr в daemon-треде, stdout — `proc.stdout.read()` (НЕ `communicate()` — она запускает свой stderr-reader и гонится с нашим).

VRAM освобождается автоматически при exit worker'а — `unload_model()` теперь no-op.

**Диаризация: `embedding_batch_size = 4` + лимит VRAM 0.4** (`diarize_worker.EMBEDDING_BATCH_SIZE` / `VRAM_FRACTION`). При батче 8 и 32 cuDNN берёт под свёртку ~8.7 ГБ рабочей памяти — на 12 ГБ карте запаса нет, и когда VRAM занята чем-то ещё, она переливается в системную RAM: GPU 100% при ~60 Вт, диаризация в десятки раз медленнее (29.10; в другие дни батч 32 проходил). Лимит доли VRAM заставляет cuDNN отбросить прожорливый план независимо от батча. Worker пишет `VRAM peak` в лог.

**Диаризация грузит пайплайн из локального кэша HF** (`diarize_worker._load_pipeline`): по имени репозитория `from_pretrained` на каждом запуске ходил на huggingface.co. В сеть — только если кэша нет. Уровень лога worker'а — `INFO`: его stderr целиком уходит в `app.log`.

### Пауза / остановка worker'ов
`app/processing/worker_control.ProcessControl` — один на запуск пайплайна; backend'ы регистрируют свой Popen через `with control.attached(proc)`. Кнопки статус-окна:
- «Пауза» — `NtSuspendProcess` (Win) / `SIGSTOP` (Mac): CPU/GPU свободны, **VRAM и RAM остаются заняты** до продолжения или остановки. Между этапами поток пайплайна ждёт в `check_cancel()`, следующий worker не стартует
- На выходе из приложения `_on_quit` останавливает worker'ы всех идущих пайплайнов: замороженный иначе пережил бы приложение
- «Остановить» — terminate → kill через 5 с, `PipelineCancelledError`; job откатывается в `pending`/`transcribed`/`analyzed` по готовым документам. Продолжение — обычное «Обработать»: кэш `diarization.json` подхватится, прерванная транскрипция пойдёт с начала
- mlx-whisper (Mac) работает in-process — пауза и остановка срабатывают только на границе этапа, до неё транскрипция продолжает идти

### Агенты анализа и follow-up
`app/processing/agents.py`: `AgentRunner` один на приложение, `Run` — один запуск. Окно (`ClaudeManualDialog`) только показывает состояние.

- **Модели:** у Claude короткие имена из `config.CLAUDE_MODELS`, у pi — точные записи `enabledModels` из его настроек. Уровень рассуждений всегда `high`
- **pi подменяет незнакомую модель похожей** (на `zai/glm-5` ответила `glm-5.4`), поэтому перед запуском имя сверяется с `pi --list-models`
- **У pi нет терминала**, только чтение и запись файлов: сказанное на встрече не должно запускать команды. `--no-extensions` нужен отдельно от `--no-mcp`: MCP может прийти из расширения
- **Остановка убивает всё дерево** (`taskkill /T`, на Mac группа процессов): pi на Windows — это `cmd → node → node`, после `terminate()` оба node живут дальше
- **`Run.stop()` только поднимает флаг.** Убивает процессы и удаляет недописанный документ поток `execute()`, в этом порядке. Документ, который был до запуска, не трогается
- **Вывод агента идёт в файлы, не в pipe:** переживший агента потомок держал бы pipe, и чтение не кончилось бы
- **Окно ждут без предела времени.** Раньше после предела обработка падала, а окно оставалось и ни на что не влияло. Один запуск ограничен `AGENT_RUN_TIMEOUT_SEC`
- **Повторный запуск идущей обработки отклоняется** в `App._on_process_job`: статус в БД на этих этапах остаётся `transcribed`/`analyzed` и о работе не говорит

### Транскрипция: переключатель движка
- `config.TRANSCRIPTION_ENGINE = "gigaam"` (default) | `"whisper"`
- `app/transcription/backend.py:get_backend(engine=None)` — factory
- GigaAM: лучше покрытие на сложном аудио, ~25x realtime. v4 — двухголовая модель: `model.transcribe()` возвращает `{"e2e": ..., "raw": ...}`, worker берёт `e2e` (пунктуация, заглавные, числа цифрами; каждый VAD-чанк начинается с заглавной). v3 возвращает один `TranscriptionResult` — worker понимает оба, откат через `GIGAAM_MODEL=v3_e2e_rnnt`. Сравнение на 44-мин встрече (18.12): та же скорость, v4 заметно лучше на IT-терминах («деплой», «ИИшки» вместо «диплом», «яичка»), но изредка путает имена собственные
- faster-whisper: пунктуация + капитализация, ~8x realtime, может терять чанки с длинными внутренними паузами (см. research/transcribe_compare/README.md)

Для faster-whisper жёстко зафиксированы параметры против зависаний:
```python
temperature=(0.0,), compression_ratio_threshold=None, log_prob_threshold=None,
condition_on_previous_text=False, repetition_penalty=1.2, no_repeat_ngram_size=3
```

### Capture: разрушение стримов (Windows)
Loopback читает отдельный поток `lb-reader`, микрофон — основной поток захвата. **Loopback-стрим нельзя трогать снаружи потока захвата**: `stop_stream()`/`close()`/`pa.terminate()` под работающим blocking `read()` дают access violation, которая убивает процесс без traceback (дамп 11.06 в `app.log`). Поэтому:

- `stop()` останавливает только mic-стрим (он держит основной цикл и его надо разблокировать)
- разрушение всех стримов — в одном `finally` внутри `_capture_wasapi`, после `join` потока `lb-reader` (PortAudio блокирует `read()`, пока в системе тишина, поэтому ждём до `LB_READER_JOIN_TIMEOUT_SEC`)
- если reader застрял — стрим намеренно **не** закрывается и `pa.terminate()` не вызывается: утечка стрима на одну сессию дешевле убитого приложения (в лог идёт `ERROR`)
- `self._recording` сбрасывается в том же `finally`: иначе после исключения reader крутится вечно, а `is_recording` остаётся `True` и следующая запись не стартует
- `stop()` блокирует до ~15 с, поэтому `App._stop_capture_async` зовёт его в фоновом потоке `capture-stop`: Tk не замерзает, а спектр показывает «ЗАВЕРШАЮ · <этап> · N с» (этап — `AudioCapture.stop_stage`), потом «✓ завершена» или «⚠ с зависанием». Пока флаг `App._stopping` поднят, новая запись откладывается в `App._pending_start` и стартует по окончании остановки; `_on_quit` дожидается потока `capture-stop`

### Capture: тихий поток вывода (Windows)
WASAPI отдаёт loopback, только пока в устройство что-то играет: в тишине `read()` стоит до первого звука. Поэтому на время записи `_open_silence_stream` играет нули в то же устройство, и loopback идёт непрерывно. До этого 26 остановок записи из 94 кончались зависшим `lb-reader` (5 с ожидания, утёкший стрим), а чанк без единого кадра loopback показывал toast «Микрофон лагает». Замер 24.12 на свободном выходе: остановка 0.06 с вместо 5 с, loopback и mic расходятся на 0.011 с за 23 с записи.

- Код играет чистые нули; шум ±1 (RMS 0.5) в записи под тихим потоком — дизеринг микшера Windows. На порог тишины не влияет
- Выход ищется по точному имени: имя loopback-устройства — имя выхода плюс ` [Loopback]`. По подстроке у двух одинаковых устройств («Динамики (X)» и «2- Динамики (X)») тишина уходила не туда
- Вставка тишины в `_lb_reader` работает только когда поток не открылся: с ним задержавшийся `read()` — это джиттер, и вставка удлиняла loopback на 3%. Вставляется не больше, чем loopback отстал от микрофона в текущем чанке: простой, начавшийся в прошлых чанках, целиком в текущий не ложится
- Не открылся — запись идёт по-старому, в логе `WARNING`; ожидание reader'а и отказ закрывать застрявший стрим остаются страховкой

### Capture: пропавший звук — не молча (Windows)
Запись продолжается на том, что осталось, а пользователь получает toast, один раз за запись:

- **Системный звук** (`on_loopback_problem` → «⚠ Системный звук не записывается»): `lb-reader` получил ошибку чтения — отключили монитор или наушники, перезапустился драйвер; либо loopback отстал от микрофона на `DRIFT_WARN_THRESHOLD_SEC` при открытом тихом потоке. С тихим потоком loopback идёт и в тишине, поэтому его отставание — сбой, а не молчащие собеседники
- **Микрофон** (`on_mic_problem` → «⚠ Микрофон не записывается»): не найден или не открылся. Дальше пишется только системный звук: основной цикл переносит кадры loopback в `mc_raw`, и чанк сохраняется из него

`_capture_wasapi` целиком гоняет `tests/test_capture_wasapi.py` на подставном PyAudio: вся эта логика — замыкания внутри него.

### Capture: в потоке захвата ничего медленного
Чанк сводится и сохраняется в потоке захвата, микрофон в это время не читается, а PortAudio его кадры не держит. Сведение на чистом Python (~0.25 с на чанк) стоило 0.27 с звука на каждом 10-секундном чанке — 2.7% всей записи. Сейчас `_mix_audio` и `_calc_rms` на numpy; время на полном чанке держит `tests/test_audio_capture.py`. По той же причине формат кадров спектр получает колбэком `on_format` до первого кадра: когда App читал его сам через 300 мс и не успевал, буфер спектра рос без предела и копировался в потоке захвата на каждом кадре. Признак возврата проблемы — в `flush:` loopback стабильно длиннее микрофона на десятые доли секунды.

### Capture: предупреждение о плохом звуке
Каждый сохранённый чанк оценивает whisper-tiny на CPU (средняя вероятность слова). На Windows — в отдельном процессе, один `quality_worker.py` на запись (`QualityScorer`): оценка в потоке приложения мешала потоку захвата, и тот терял до 0.1 с микрофона на чанк. `submit()` не блокирует: больше `MAX_PENDING = 6` чанков в очереди — новые пропускаются. Обычный чанк оценивается за секунду, трудный — до десятков секунд, поэтому предупреждение может запаздывать. Модель worker берёт из локального кэша HF, в сеть идёт только когда кэша нет. На Mac оценка осталась в пуле потоков. До 24.12 результат выбрасывался: на `on_quality_low` никто не был подписан. Теперь `AudioCapture._note_quality` зовёт его на `QUALITY_LOW_CHUNKS = 3` чанках подряд с оценкой ниже `QUALITY_LOW_SCORE = 0.40` («подряд» — среди оценённых: пропущенные отставшим worker'ом серию не рвут) → toast «⚠ Плохо слышно», не чаще раза в 5 минут. Порог 0.70 из прежнего кода срабатывал бы на 69% чанков обычной встречи. Оценка ловит шум и рвущийся звук, но **не** тихий звук, клиппинг и тишину. Оценка каждого чанка идёт в лог строкой `quality: chunk N score=…` — по ним порог можно перекалибровать. Пороги и `MAX_PENDING` замерены на 10-секундных чанках Windows. На Mac чанк 30 с и модель другая (mlx-whisper-tiny), там пороги не проверялись: серия из трёх — это полторы минуты.

### Capture: drift warning
В `_flush_chunk` логируем разницу loopback↔mic. Когда mic короче loopback больше чем на `DRIFT_WARN_THRESHOLD_SEC = 5.0`, срабатывает `on_drift_warning(drift_sec)` → toast «⚠ Микрофон лагает». Обратный случай (короче loopback) к микрофону отношения не имеет: без тихого потока это молчавший системный звук и только строка в логе, с тихим потоком — вставший loopback (раздел «пропавший звук»). Throttling 60 сек. Симптом: другое приложение держит mic в exclusive mode, USB-драйвер тормозит.

### Наблюдаемость смерти приложения
Приложение исчезало в простое, не оставляя следов: дампа faulthandler нет (он ловит только fault'ы вроде SIGSEGV/SIGABRT), отчёта WER нет, в `app.log` тишина — парного лога к `=== app start ===` не существовало, а stderr выбрасывался лончером со скрытым окном. Причину нельзя было определить принципиально. Что добавлено в `app/main.py`:

- `atexit` + `finally` в `main()` + отдельные ветки `SystemExit`/`KeyboardInterrupt` (это `BaseException`, они проходили мимо `except Exception`)
- `threading.excepthook` → `log.critical`: падение фонового потока больше не молчит
- `SetConsoleCtrlHandler` (Windows): ловит закрытие консоли. Событие пишется прямо в файл дампа, минуя logging. Logoff и shutdown сюда **не приходят**: у процесса, загрузившего `user32.dll` (tkinter, pystray), Windows консольный обработчик на них не вызывает — за осень 2026 три перезагрузки не оставили ни одной записи
- `App._on_session_ending` (Windows): Tk отдаёт `WM_QUERYENDSESSION` протоколом `WM_SAVE_YOURSELF`, в том числе скрытому root. Это запрос, а не само завершение — сеанс могут отменить, поэтому там только запись в лог
- heartbeat раз в 5 минут (`HEARTBEAT_INTERVAL_MS`) со состоянием потоков трея и моста

Как читать лог при следующем исчезновении:

| Что в логе | Что случилось |
|---|---|
| heartbeat идёт, иконки нет | умер поток pystray → рядом `tray thread died` + traceback потока |
| heartbeat обрывается, затем `run() returned` + `atexit` | штатный выход |
| heartbeat обрывается, перед этим `Windows завершает сеанс` | logoff, выключение или перезагрузка |
| heartbeat обрывается, есть `ConsoleCtrlEvent …` | закрыли консоль процесса |
| heartbeat обрывается, дальше ничего | убит извне (`TerminateProcess`, снятие в диспетчере задач) |
| heartbeat обрывается, есть дамп faulthandler | краш в C-коде |

`ForMeetsTray.is_alive()/restart()`: pystray выходит из своего message loop по `break` без единой записи в лог и в `finally` снимает иконку — процесс жив, иконки нет, снаружи неотличимо от падения. Heartbeat это детектит и поднимает иконку заново (состояние меню живёт в полях `ForMeetsTray`). Рестарт explorer.exe pystray обрабатывает сам (`WM_TASKBARCREATED`), дублировать не надо.

**Ротация только при старте.** В `app.log` пишут два держателя файла — `logging` и `faulthandler`; на Windows переименовать файл с открытым хендлом нельзя, и `RotatingFileHandler` на этом молча ломается. `StreamHandler(sys.stderr)` подключается только когда stderr — терминал (`isatty()`): под лончером он превращал `app.err.log` в полную копию `app.log`.

### Логирование действий пользователя
Каждое UI-действие пишется в app.log через `app.ui.user_actions.log_action(name, **kwargs)`. Префикс логгера — `app.user_action`. Покрыты: tray-меню, контекстные меню в meetings_window, кнопки start/stop, диалоги. При добавлении нового действия — обязательно вызвать `log_action`.

### Pipeline / БД
- pipeline идемпотентен: каждый этап проверяет наличие файла перед запуском
- статусы job: `pending` → `processing` → `transcribed` → `analyzed` → `done` (+ `error`)
- `init_db()` сбрасывает зависшие `processing` → `pending` при старте
- LLM-промпты сохраняются в `*_analysis_prompt.md` / `*_followup_prompt.md` для ручного перезапуска
- `ClaudeManualDialog` показывается **всегда** на этапах анализа и follow-up (не как fallback, а основной путь). Агент и модель — на кнопке «Запустить», во время работы она становится «Остановить». Остальное под «Ещё»: «Скопировать промпт», «Скопировать команду», «Открыть CMD», «Этап выполнен»
- «Закрыть окно» в окне этапа — отмена, а не ошибка: `PipelineCancelledError`, задание остаётся в статусе, с которого его можно продолжить
- `sqlite3.Row` → всегда конвертировать в `dict()` перед `.get()`
- Шаблоны промптов — в `prompts.py` (функции `build_analysis_prompt()` / `build_followup_prompt()`)
- quality-модель (whisper-tiny) на CPU: видеокарта во время записи может быть занята обработкой прошлой встречи

## Модель потоков
- **Main thread:** Tkinter event loop (Win) / ручной NSApp loop (Mac)
- **Native host thread:** daemon, читает сообщения Chrome extension
- **Capture thread:** daemon, audio buffer → WAV chunks
- **Quality assessment:** Windows — отдельный процесс `quality_worker.py` и поток `quality-reader`, читающий его ответы; Mac — ThreadPoolExecutor(2). Только CPU
- **Pipeline:** отдельный background thread, не блокирует UI
- **macOS:** `App._schedule(fn)` кладёт fn в `SimpleQueue`; main loop дренирует между итерациями — единственный безопасный способ вызова tkinter из PyObjC callbacks

## Mac-специфичные решения
- **Event loop**: `root.mainloop()` отпускает GIL в C-коде Tk; PyObjC NSMenu callback → SIGABRT. Используем ручной цикл: `NSApp.nextEventMatchingMask + root.update()`
- **Thread safety**: PyObjC callbacks не могут вызывать `root.after()` напрямую → используем `App._schedule(fn)`
- **Кнопки tkinter**: на Mac Aqua-тема игнорирует `bg`/`fg`/`relief="flat"` — не указывать эти параметры
- **Выход**: `os._exit(0)` после `tray.stop()` — `sys.exit()` и `ns_app.terminate_()` вызывают crash reporter
- **Захват системного звука (Core Audio Tap)**: используем `vendor/audiotee/` — Swift-CLI поверх Apple Core Audio Taps API (macOS 14.4+). Бинарь собирается через `create_mac_app.sh` (нужен `swift` из Xcode CLT) и бандлится в `MeetDescriber.app/Contents/Resources/audiotee`. Запускается subprocess'ом из `app/capture/mac_tap.py`. PCM в stdout (s16le, 48kHz, stereo), JSON-логи в stderr. Permission: macOS показывает диалог "System Audio Recording" при первом запуске — нужно нажать Allow. Бинарь обязан быть запущен из .app бандла с `NSAudioCaptureUsageDescription` в Info.plist, иначе TCC возвращает тишину silently. **BlackHole больше не нужен** (legacy, остаётся `tools/legacy/test_blackhole.py` для диагностики)
- **Native Messaging**: `.sh`-лончер создаётся динамически через `create_sh_launcher()` в `install_host.py`
- **`root.after()` опасен**: TK на macOS регистрирует `_runBackgroundLoop` в CFRunLoop. Когда pystray открывает меню, `NSMenuTrackingSession` запускает вложенный NSApp loop, который дёргает TK background loop, который вытаскивает `after`-таймер и зовёт Python — но GIL уже отпущен → SIGABRT `_Py_FatalError_TstateNULL`. Решение: `App._schedule(fn, delay_ms=0)` — на Mac кладёт fn в `_mac_queue` (через `threading.Timer` для delay>0), main loop дренирует только когда вне NSMenu. Передаётся в `SpectrumWidget`, `ProcessingStatusWindow`, `notifications.set_schedule()`.
- **`WM_DELETE_WINDOW` опасен**: при клике в красный «X» окна `NSControlTrackMouse → NSWindow.close → TKApplication windowShouldClose → Tk WM_DELETE_WINDOW protocol → PythonCmd` → тот же SIGABRT. Решение: `app/ui/mac_window.harden_for_mac(win)` — снимает `NSWindowStyleMaskClosable` и `NSWindowStyleMaskMiniaturizable` с NSWindow. Применяется ко всем Toplevel: `ClaudeManualDialog`, `MeetingsWindow`, `ProcessingStatusWindow`. Закрытие — только через in-app кнопки или ESC.

## Бэклог (docs/BACKLOG.md)
Подробности в docs/BACKLOG.md — там список запланированных улучшений с ID (B1, B2, …).
