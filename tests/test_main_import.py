"""Импорт app.main не должен трогать процесс: лог и обработчики — только при запуске."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBE = """
import faulthandler, logging, sys, threading
import app.main
print(len(logging.getLogger().handlers),
      faulthandler.is_enabled(),
      threading.excepthook is threading.__excepthook__,
      sys.stdout is sys.__stdout__ and sys.stderr is sys.__stderr__)
"""


def test_import_does_not_open_log_or_hook_the_process():
    """Раньше `import app.main` открывал боевой app.log, писал туда «=== app start ===»
    и на выходе «app exit». Проверка импорта из Контракта репы и разовые скрипты
    оставляли эти строки посреди работающего приложения — ложные старты и выходы
    в логе, по которому разбирают, отчего приложение исчезло."""
    result = subprocess.run(
        [sys.executable, "-c", PROBE], cwd=ROOT,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["0", "False", "True", "True"]
