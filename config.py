"""
Загрузка конфигурации из .env файла.
"""
import os
import sys
import site
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# На Windows Python 3.8+ DLL-поиск не включает site-packages автоматически.
# Регистрируем все nvidia/*/bin директории чтобы ctranslate2 нашёл cublas/cudnn.
if sys.platform == "win32":
    _all_site = site.getsitepackages() + [site.getusersitepackages()]
    _extra_paths = []
    for _sp in _all_site:
        _nvidia = os.path.join(_sp, "nvidia")
        if os.path.isdir(_nvidia):
            for _pkg in os.listdir(_nvidia):
                _bin = os.path.join(_nvidia, _pkg, "bin")
                if os.path.isdir(_bin):
                    _extra_paths.append(_bin)
                    os.add_dll_directory(_bin)
    if _extra_paths:
        os.environ["PATH"] = os.pathsep.join(_extra_paths) + os.pathsep + os.environ.get("PATH", "")

ROOT_DIR = Path(__file__).parent
DATA_DIR = ROOT_DIR / "data"
RECORDINGS_DIR = DATA_DIR / "recordings"
DOCUMENTS_DIR = DATA_DIR / "documents"
DB_PATH = DATA_DIR / "meets.db"
AGENT_CHOICE_PATH = DATA_DIR / "agent_choice.json"  # агент и модель последнего запуска

load_dotenv(ROOT_DIR / ".env", override=True)

HUGGINGFACE_TOKEN = os.getenv("HUGGINGFACE_TOKEN", "")

# Anthropic API намеренно не используется: корпоративные Google-аккаунты
# не позволяют подключать сторонние приложения через API.
# LLM вызывается через claude CLI (claude -p), который работает через
# подписку Claude.ai.

# faster-whisper и huggingface_hub читают HF_TOKEN из окружения напрямую
if HUGGINGFACE_TOKEN and not os.getenv("HF_TOKEN"):
    os.environ["HF_TOKEN"] = HUGGINGFACE_TOKEN

# Платформа
IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# На Mac добавляем Homebrew в PATH — нужен ffmpeg для mlx-whisper
if IS_MAC:
    for _brew_bin in ("/opt/homebrew/bin", "/usr/local/bin"):
        if _brew_bin not in os.environ.get("PATH", ""):
            os.environ["PATH"] = _brew_bin + os.pathsep + os.environ.get("PATH", "")

# UI
UI_FONT = "Segoe UI" if IS_WINDOWS else "Helvetica"

# Настройки захвата
# Длина одного чанка. На Windows 10 с: на них замерены пороги оценки качества ниже
# и предел очереди QualityScorer. До 24.12 здесь стояло 30 для обеих платформ, но
# на Windows чанк по ошибке счёта выходил 10 с, и только на гарнитуре с микрофоном
# 48 кГц и выходом 16 кГц. На Mac остаётся 30 с: оценки на таких чанках не замерены.
CHUNK_DURATION_SEC = 10 if IS_WINDOWS else 30
SILENCE_THRESHOLD_RMS = 100      # ниже — считается тишиной
QUALITY_THRESHOLD = 0.70         # confidence сегмента ниже этого → пометка ⚠ в транскрипции
# Оценка качества чанка на лету (whisper-tiny, средняя вероятность слова). Замер 24.12
# на 220 чанках обычных встреч: медиана 0.63, ниже 0.40 — 7%. Тот же звук с шумом
# вровень с речью или рвущийся по 100 мс — медиана 0.31–0.34. Одиночный чанк ничего
# не значит, поэтому тревога — только на несколько плохих подряд.
QUALITY_LOW_SCORE = 0.40         # чанк с оценкой ниже этого считается плохим
QUALITY_LOW_CHUNKS = 3           # столько плохих чанков подряд → toast «Плохо слышно»

# Whisper
WHISPER_MODEL = "large-v3"
WHISPER_LANGUAGE = "ru"

# Транскрипционный движок (Windows; на Mac всегда mlx-whisper):
#   "whisper" — faster-whisper (чистая пунктуация, может терять
#               сегменты с длинными паузами, см. research/transcribe_compare)
#   "gigaam"  — Sber GigaAM v4_rnnt (default; полнее по покрытию; ставит пунктуацию и пишет
#               числа цифрами, лучше v3 на IT-терминах; v3_e2e_rnnt — для отката)
TRANSCRIPTION_ENGINE = os.getenv("TRANSCRIPTION_ENGINE", "gigaam")
GIGAAM_MODEL = os.getenv("GIGAAM_MODEL", "v4_rnnt")  # v4_rnnt | v4_ctc | v3_e2e_rnnt | v3_rnnt | v3_e2e_ctc | v3_ctc

# Агенты анализа и follow-up (app/processing/agents.py)
# Длинные встречи анализируются десятки минут: 5 мин (прежнее значение)
# убивало claude на середине.
AGENT_RUN_TIMEOUT_SEC = 3600       # предел одного запуска, одинаковый для Claude и pi
# Короткие имена Claude Code сам разворачивает в свежие версии. Первая — по умолчанию.
CLAUDE_MODELS = ["opus", "sonnet", "fable", "haiku"]

# Claude CLI — путь к исполняемому файлу
# Задаётся через CLAUDE_CLI в .env (например C:/Users/Oleg/.local/bin/claude.exe).
# Фолбек: платформо-зависимые типичные пути, затем PATH.
import glob as _glob
import shutil as _shutil


def _find_claude_cli() -> Optional[str]:
    """Возвращает путь к claude CLI или None, если он не найден.

    Приоритет:
    1. CLAUDE_CLI в .env — явный путь
    2. Типичные пути установки для текущей платформы
    3. PATH (shutil.which)
    """
    if _env := os.getenv("CLAUDE_CLI"):
        if os.path.isfile(_env):
            return _env

    if IS_WINDOWS:
        # Claude Code на Windows устанавливается в %APPDATA%\Claude\claude-code\<version>\
        _appdata = os.environ.get("APPDATA", "")
        for _p in _glob.glob(os.path.join(_appdata, "Claude", "claude-code", "*", "claude.exe")):
            if os.path.isfile(_p):
                return _p
    elif IS_MAC:
        # ВНИМАНИЕ: ~/Library/Application Support/Claude/claude-code-vm/<v>/claude —
        # это Linux ARM ELF (VM-binary), не Mac-исполняемый. НЕ используем.
        # Реальный Mac CLI обычно: ~/.local/bin/claude (npm install -g)
        # или /opt/homebrew/bin/claude (brew install claude-code).
        _mac_candidates = [
            os.path.expanduser("~/.local/bin/claude"),
            os.path.expanduser("~/.claude/local/claude"),
            "/opt/homebrew/bin/claude",
            "/usr/local/bin/claude",
        ]
        for _p in _mac_candidates:
            if os.path.isfile(_p):
                return _p

    return _shutil.which("claude")


def _find_pi_cli() -> Optional[str]:
    """Путь к pi или None: PI_CLI в .env → стандартное место установки → PATH."""
    if _env := os.getenv("PI_CLI"):
        if os.path.isfile(_env):
            return _env
    _p = os.path.expanduser(os.path.join("~", ".pi", "agent", "bin", "pi.cmd" if IS_WINDOWS else "pi"))
    if os.path.isfile(_p):
        return _p
    return _shutil.which("pi")


def _pi_settings_path() -> Path:
    """Настройки pi: оттуда берётся короткий список моделей (enabledModels)."""
    _dir = os.getenv("PI_CODING_AGENT_DIR") or os.path.join("~", ".pi", "agent")
    return Path(_dir).expanduser() / "settings.json"


def ensure_dirs() -> None:
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
