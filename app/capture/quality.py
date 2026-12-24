"""
Оценка качества чанков в отдельном процессе (Windows).

QualityScorer держит один worker на запись (quality_worker.py), отдаёт ему
чанки и возвращает оценки колбэком. Почему процесс, а не поток — в шапке worker'а.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

import config

log = logging.getLogger(__name__)

_WORKER = Path(__file__).with_name("quality_worker.py")

# Сколько чанков может ждать оценки. Больше — новые пропускаются: оценка только
# советует, а запись в переполненный pipe остановила бы поток захвата.
MAX_PENDING = 6

# Сколько close() ждёт выхода worker'а после terminate().
WORKER_EXIT_TIMEOUT_SEC = 2.0


class QualityScorer:
    """Оценивает чанки записи в worker-процессе.

    submit() зовётся из потока захвата и никогда его не задерживает: это одна
    короткая запись в pipe. Оценки приходят в on_score(idx, score) из потока
    чтения. Сбой worker'а запись не трогает — оценки просто прекращаются.
    """

    def __init__(self, on_score: Callable[[int, float], None],
                 command: Optional[list[str]] = None) -> None:
        self._on_score = on_score
        self._lock = threading.Lock()
        self._pending = 0
        self._closed = False
        self._proc: Optional[subprocess.Popen] = None
        try:
            self._proc = subprocess.Popen(
                command or [sys.executable, "-u", str(_WORKER), config.WHISPER_LANGUAGE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(config.ROOT_DIR),
                env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                # Ниже обычного: оценка не должна отбирать процессор у записи и Meet.
                creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
            )
        except OSError:
            log.warning("worker оценки качества не запустился — запись идёт без оценки",
                        exc_info=True)
            return
        threading.Thread(target=self._read, args=(self._proc,),
                         daemon=True, name="quality-reader").start()

    def submit(self, idx: int, path: Path) -> None:
        """Ставит чанк в очередь на оценку. Не блокирует и не бросает."""
        with self._lock:
            proc = self._proc
            if proc is None or self._closed:
                return
            if self._pending >= MAX_PENDING:
                log.debug("quality: чанк %d пропущен — worker отстал на %d чанков",
                          idx, self._pending)
                return
            try:
                proc.stdin.write(f"{idx}\t{path}\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                # Worker уже умер, pipe закрыт. О причине скажет поток чтения.
                self._proc = None
                return
            self._pending += 1

    def close(self) -> None:
        """Останавливает worker. Чанки, не оценённые к этому моменту, бросаем:
        запись кончилась, предупреждать уже не о чем."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
                # Дожидаемся выхода: worker мог держать открытым файл чанка, а сразу
                # за остановкой каталог записи могут удалять («Не записывать эту
                # встречу») — занятый файл остался бы на диске.
                proc.wait(timeout=WORKER_EXIT_TIMEOUT_SEC)
            except OSError:
                pass  # уже завершился сам — этого и добивались
            except subprocess.TimeoutExpired:
                log.warning("worker оценки качества не вышел за %.0f с после terminate()",
                            WORKER_EXIT_TIMEOUT_SEC)

    def _read(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            kind, _, rest = line.rstrip("\n").partition("\t")
            if kind not in ("SCORE", "FAIL"):
                log.debug("[quality_worker] %s", line.rstrip())
                continue
            with self._lock:
                self._pending -= 1
            if kind == "FAIL":
                log.warning("оценка качества чанка %s не удалась — трейсбек в строках "
                            "[quality_worker] выше", rest)
                continue
            try:
                idx, _, score = rest.partition("\t")
                self._on_score(int(idx), float(score))
            except Exception:
                log.exception("оценка качества: не обработан ответ worker'а %r", line)
        code = proc.wait()
        with self._lock:
            closed = self._closed
            self._proc = None
        if not closed:
            log.warning("worker оценки качества завершился сам (код %s) — до конца записи "
                        "оценок не будет; его вывод в строках [quality_worker] выше", code)
