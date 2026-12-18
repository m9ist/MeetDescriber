"""
Диаризация спикеров через pyannote.audio 4.x.

pyannote (PyTorch) и faster-whisper (ctranslate2) оба бандлят cudnn64_9.dll.
При совместной загрузке в одном адресном пространстве — stack corruption
(0xc0000409, BEX64). Решение: diarize_worker.py запускается отдельным
subprocess-ом; pyannote живёт только в нём и умирает вместе с процессом.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app.processing.worker_control import ProcessControl

log = logging.getLogger("app")

_WORKER = Path(__file__).parent / "diarize_worker.py"
_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class DiarizationSegment:
    start: float     # секунды
    end: float
    speaker: str     # SPEAKER_00, SPEAKER_01, ...


def unload() -> None:
    """No-op: модели живут в subprocess, выгружаются вместе с ним."""


class PyannoteDiarizer:

    def diarize(
        self, audio_path: Path, control: Optional[ProcessControl] = None,
        on_step: Optional[Callable[[str], None]] = None,
    ) -> list[DiarizationSegment]:
        control = control or ProcessControl()
        # Пауза/стоп, нажатые до старта, — не поднимаем worker зря.
        control.check_cancel()
        # -u + PYTHONUNBUFFERED=1: stderr child-процесса в pipe иначе
        # буферизуется и логи приходят пачкой только при завершении worker'а.
        proc = subprocess.Popen(
            [sys.executable, "-u", str(_WORKER), str(audio_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # STEP:-строки на кириллице: без явного UTF-8 с обеих сторон worker
            # кодирует stderr в ANSI-кодировку локали, и на cp1252 падает на первом шаге.
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(_REPO_ROOT),
            # pyannote 4.x по умолчанию шлёт телеметрию (длительности файлов) на otel.pyannote.ai
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                 "PYANNOTE_METRICS_ENABLED": "false"},
        )

        # Форвардим stderr worker'а в app.log в реальном времени,
        # строки STEP:<текст> — текущий шаг для статус-окна.
        def _pipe_stderr() -> None:
            for line in proc.stderr:
                line = line.rstrip()
                if line.startswith("STEP:") and on_step:
                    # Исключение из UI-колбэка убило бы reader: pipe переполнится,
                    # worker встанет на записи в stderr, а stdout.read() — навсегда.
                    try:
                        on_step(line[5:])
                    except Exception:
                        log.exception("on_step failed")
                else:
                    log.debug("[diarize_worker] %s", line)

        t = threading.Thread(target=_pipe_stderr, daemon=True)
        t.start()

        # НЕ через communicate() — она запускает свой stderr-reader и гонится
        # с нашим _pipe_stderr. Читаем stdout вручную.
        with control.attached(proc):
            stdout = proc.stdout.read()
            proc.wait()
            t.join()
        control.check_cancel()

        if proc.returncode != 0:
            raise RuntimeError(
                f"diarize_worker завершился с кодом {proc.returncode}"
            )

        data = json.loads(stdout)
        return [DiarizationSegment(**d) for d in data]
