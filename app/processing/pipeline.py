"""
Post-processing пайплайн.

Этап 4:
  1. Слить чанки в merged.wav
  2. Транскрипция (faster-whisper / mlx-whisper)
  3. Диаризация (pyannote.audio)
  4. Выравнивание по временным меткам
  5. Детекция имён спикеров
  6. Сохранение спикеров в БД
  7. Генерация _transcription.md

Этап 5 (LLM) — вызывается следующим шагом после Этапа 4.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Callable, Optional

import config

log = logging.getLogger("app")

from app.storage.db import get_conn
from app.storage import file_manager
from app.transcription.backend import get_backend, TranscriptionResult
from app.diarization.pyannote_diarizer import PyannoteDiarizer, DiarizationSegment
from app.processing.worker_control import PipelineCancelledError, ProcessControl


# ── Приоритет потока ──────────────────────────────────────────────────────────

def _set_thread_priority_below_normal() -> int:
    """Выставляет приоритет текущего потока на BELOW_NORMAL (Windows).
    Возвращает предыдущий приоритет для последующего восстановления.
    На не-Windows платформах — no-op, возвращает 0.
    """
    if not config.IS_WINDOWS:
        return 0
    import ctypes
    THREAD_PRIORITY_BELOW_NORMAL = -1
    kernel32 = ctypes.windll.kernel32
    h = kernel32.GetCurrentThread()
    prev = kernel32.GetThreadPriority(h)
    kernel32.SetThreadPriority(h, THREAD_PRIORITY_BELOW_NORMAL)
    return prev


def _restore_thread_priority(prev: int) -> None:
    if not config.IS_WINDOWS:
        return
    import ctypes
    ctypes.windll.kernel32.SetThreadPriority(
        ctypes.windll.kernel32.GetCurrentThread(), prev
    )


# ── Выравнивание транскрипции и диаризации ────────────────────────────────────

def _assign_speakers(
    transcription: TranscriptionResult,
    diarization: list[DiarizationSegment],
) -> list[dict]:
    """
    Для каждого транскрипционного сегмента находит спикера по максимальному перекрытию.

    Returns:
        list[dict] с ключами: start, end, text, confidence, speaker
    """
    result = []
    for seg in transcription.segments:
        best_speaker = ""
        best_overlap = 0.0
        for d in diarization:
            overlap = min(seg.end, d.end) - max(seg.start, d.start)
            if overlap > best_overlap:
                best_overlap = overlap
                best_speaker = d.speaker
        result.append({
            "start":      seg.start,
            "end":        seg.end,
            "text":       seg.text,
            "confidence": seg.confidence,
            "speaker":    best_speaker,
        })
    return result


# ── Детекция имён спикеров ────────────────────────────────────────────────────

# Регистр важен: имя опознаётся по заглавной букве, поэтому IGNORECASE — только
# на ключевых словах. С флагом на весь паттерн «я не …» давало спикера «Не».
# Без пунктуации (gigaam v3_rnnt/ctc) срабатывает только «меня зовут».
_NAME = r"([А-ЯЁA-Z][а-яёa-z]+)"
_CLAUSE_START = r"(?:^|(?<=[.,!?])\s*)"      # «Привет, это Денис.», но не «команды это Джаггер»
_SURNAME = r"(?:\s+[А-ЯЁA-Z][а-яёa-z]+)?"       # «это Денис Иванов.» → Денис
_NAME_END = _SURNAME + r"(?=\s*(?:[,.!?]|$))"  # «я Денис.», но не «я Антону написал»

_NAME_PATTERNS = [
    r"(?i:меня зовут)\s+([А-ЯЁа-яёA-Za-z][а-яёa-z]+)",
    _CLAUSE_START + r"(?i:я)\s+" + _NAME + _NAME_END,
    _CLAUSE_START + r"(?i:это)\s+" + _NAME + _NAME_END,
    r"\b(?i:говорит)\s+" + _NAME + _NAME_END,  # \b: не «заговорит»
]


def _detect_names(aligned: list[dict]) -> dict[str, str]:
    """
    Сканирует текст сегментов и пытается сопоставить спикеров с именами.

    Returns:
        dict speaker_label → name (только найденные)
    """
    found: dict[str, str] = {}
    for seg in aligned:
        speaker = seg.get("speaker")
        if not speaker or speaker in found:
            continue
        text = seg.get("text", "")
        for pattern in _NAME_PATTERNS:
            m = re.search(pattern, text)
            if m:
                found[speaker] = m.group(1).capitalize()
                break
    return found


def _build_speaker_map(
    aligned: list[dict],
    detected_names: dict[str, str],
    saved_names: dict[str, str],
) -> dict[str, str]:
    """
    Строит итоговый словарь speaker_label → отображаемое имя.
    Приоритет: сохранённые в БД > только что обнаруженные > Спикер N.
    """
    all_labels = sorted({seg["speaker"] for seg in aligned if seg.get("speaker")})
    speaker_map: dict[str, str] = {}
    for i, label in enumerate(all_labels, start=1):
        if label in saved_names:
            speaker_map[label] = saved_names[label]
        elif label in detected_names:
            speaker_map[label] = detected_names[label]
        else:
            speaker_map[label] = f"Спикер {i}"
    return speaker_map


# ── БД: спикеры ───────────────────────────────────────────────────────────────

def _load_saved_speakers(session_id: int) -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT label, name FROM speakers WHERE session_id=? AND name IS NOT NULL",
            (session_id,),
        ).fetchall()
    return {r["label"]: r["name"] for r in rows}


def _save_speakers(session_id: int, speaker_map: dict[str, str]) -> None:
    with get_conn() as conn:
        for label, name in speaker_map.items():
            existing = conn.execute(
                "SELECT id FROM speakers WHERE session_id=? AND label=?",
                (session_id, label),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE speakers SET name=? WHERE id=?",
                    (name, existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO speakers (label, name, session_id) VALUES (?,?,?)",
                    (label, name, session_id),
                )


# ── Главная функция ───────────────────────────────────────────────────────────

def _load_diarization_cache(path: Path) -> Optional[list[DiarizationSegment]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [DiarizationSegment(**d) for d in data]
    except Exception:
        return None


def _save_diarization_cache(path: Path, segments: list[DiarizationSegment]) -> None:
    path.write_text(
        json.dumps([{"speaker": s.speaker, "start": s.start, "end": s.end} for s in segments],
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def run_transcription(
    job_id: int,
    on_progress: Optional[Callable[[str, str], None]] = None,
    ask_claude: Optional[Callable] = None,
    control: Optional[ProcessControl] = None,
) -> Optional[Path]:
    """
    Запускает полный пайплайн Этапа 4 для задания job_id.

    control — пауза/остановка из UI. При остановке job возвращается в статус,
    с которого обработку можно продолжить (повторный запуск подхватит готовые
    документы и кэш диаризации), и бросается PipelineCancelledError.
    """
    try:
        return _run_transcription(job_id, on_progress, ask_claude, control)
    except PipelineCancelledError:
        _reset_cancelled_job(job_id)
        raise


def _reset_cancelled_job(job_id: int) -> None:
    with get_conn() as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    if job.get("analysis_path") and Path(job["analysis_path"]).exists():
        status = "analyzed"
    elif job.get("transcription_path") and Path(job["transcription_path"]).exists():
        status = "transcribed"
    else:
        status = "pending"
    _set_job_status(job_id, status)
    log.info("pipeline stopped by user  job=%d → %s", job_id, status)


def _run_transcription(
    job_id: int,
    on_progress: Optional[Callable[[str, str], None]] = None,
    ask_claude: Optional[Callable] = None,
    control: Optional[ProcessControl] = None,
) -> Optional[Path]:
    """
    Returns:
        Path к transcription.md или None при ошибке.
    """
    # Загружаем задание и сессию
    with get_conn() as conn:
        job = conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if not job:
            raise ValueError(f"Job {job_id} not found")

        session = conn.execute(
            "SELECT * FROM sessions WHERE id=?", (job["session_id"],)
        ).fetchone()
        if not session:
            raise ValueError(f"Session {job['session_id']} not found")

    session_id = session["id"]
    title = session["title"] or "Встреча"
    agenda = session["agenda"] or ""
    started_at = session["started_at"] or ""

    # Путь к записям
    session_dir = config.RECORDINGS_DIR / f"session_{session_id}"
    doc_paths = file_manager.get_doc_paths(title, started_at)

    def _progress(stage: str, detail: str = "") -> None:
        if on_progress:
            on_progress(stage, detail)

    control = control or ProcessControl()
    _check_cancel = control.check_cancel

    diar_cache_path = session_dir / "diarization.json"

    log.info("pipeline start  job=%d session=%d title=%r", job_id, session_id, title)

    # ── Этап 2: транскрипция + диаризация ────────────────────────────────────
    job = dict(job)  # sqlite3.Row → dict для .get()

    if job.get("transcription_path") and Path(job["transcription_path"]).exists():
        log.info("pipeline skip transcription — already done")
    else:
        _set_job_status(job_id, "processing")
        t0 = time.monotonic()
        merged = file_manager.merge_chunks(session_dir)
        if not merged:
            _set_job_status(job_id, "error", "Нет аудиофайлов в сессии")
            _progress("error", "Нет аудиофайлов")
            return None
        log.info("pipeline merge  %.1f s  → %s", time.monotonic() - t0, merged)

        # Диаризация идёт ПЕРВОЙ пока VRAM свободна — pyannote грузится на CUDA.
        # Потом whisper загружается следом и они сосуществуют в VRAM (~8 ГБ суммарно).
        # Попытка выгрузить ctranslate2 (whisper) вручную вызывает SIGABRT:
        # его CUDA-деструктор несовместим с живым PyTorch-контекстом.
        cached = _load_diarization_cache(diar_cache_path)
        if cached is not None:
            log.info("pipeline diarize — cache hit (%d segments)", len(cached))
            diarization = cached
        else:
            _progress("diarizing")
            t0 = time.monotonic()
            log.info("pipeline diarize start")
            _prev_priority = _set_thread_priority_below_normal()
            try:
                diarizer = PyannoteDiarizer()
                diarization = diarizer.diarize(
                    merged, control=control,
                    on_step=lambda step: _progress("diarizing", step),
                )
            finally:
                _restore_thread_priority(_prev_priority)
            _save_diarization_cache(diar_cache_path, diarization)
            _diarize_sec = time.monotonic() - t0
            log.info("pipeline diarize done  %.1f s  %d segments", _diarize_sec, len(diarization))
            with get_conn() as conn:
                conn.execute(
                    "UPDATE jobs SET diarize_duration_sec=? WHERE id=?",
                    (_diarize_sec, job_id),
                )
        _check_cancel()

        _progress("transcribing")
        t0 = time.monotonic()
        log.info("pipeline transcribe start")
        backend = get_backend()

        def _on_transcribe_progress(current: float, total: float) -> None:
            _progress("transcribing", f"{current:.0f}/{total:.0f}")

        _prev_priority = _set_thread_priority_below_normal()
        try:
            transcription = backend.transcribe(merged, on_progress=_on_transcribe_progress,
                                               control=control)
        finally:
            _restore_thread_priority(_prev_priority)
        _transcribe_sec = time.monotonic() - t0
        log.info("pipeline transcribe done  %.1f s  duration=%.1f s  %d segments",
                 _transcribe_sec, transcription.duration, len(transcription.segments))
        _check_cancel()

        _progress("aligning")
        t0 = time.monotonic()
        aligned = _assign_speakers(transcription, diarization)
        log.info("pipeline align done  %.1f s", time.monotonic() - t0)

        saved_names = _load_saved_speakers(session_id)
        detected_names = _detect_names(aligned)
        speaker_map = _build_speaker_map(aligned, detected_names, saved_names)
        log.info("pipeline speakers  detected=%s  saved=%s  final=%s",
                 list(detected_names.values()), list(saved_names.values()), list(speaker_map.values()))
        _save_speakers(session_id, speaker_map)

        file_manager.write_transcription_md(
            path=doc_paths["transcription"],
            title=title,
            started_at=started_at,
            agenda=agenda,
            duration=transcription.duration,
            speaker_map=speaker_map,
            segments=aligned,
        )
        with get_conn() as conn:
            conn.execute(
                "UPDATE jobs SET transcription_path=?, status='transcribed', "
                "transcribe_duration_sec=?, updated_at=datetime('now') WHERE id=?",
                (str(doc_paths["transcription"]), _transcribe_sec, job_id),
            )
        log.info("pipeline transcription saved  → %s", doc_paths["transcription"])

    # ── Этап 5а: анализ ───────────────────────────────────────────────────────
    _check_cancel()
    if job.get("analysis_path") and Path(job["analysis_path"]).exists():
        log.info("pipeline skip analysis — already done")
    else:
        _progress("analysis")
        t0 = time.monotonic()
        log.info("pipeline analysis start")
        from app.processing.analysis import write_analysis_md
        write_analysis_md(
            path=doc_paths["analysis"],
            title=title,
            started_at=started_at,
            agenda=agenda,
            transcription_path=doc_paths["transcription"],
            prompt_path=doc_paths["analysis_prompt"],
            ask_claude=ask_claude,
        )
        _analyze_sec = time.monotonic() - t0
        with get_conn() as conn:
            conn.execute(
                "UPDATE jobs SET analysis_path=?, status='analyzed', "
                "analyze_duration_sec=?, updated_at=datetime('now') WHERE id=?",
                (str(doc_paths["analysis"]), _analyze_sec, job_id),
            )
        log.info("pipeline analysis done  %.1f s  → %s", _analyze_sec, doc_paths["analysis"])

    # ── Этап 5б: follow-up ────────────────────────────────────────────────────
    _check_cancel()
    if job.get("followup_path") and Path(job["followup_path"]).exists():
        log.info("pipeline skip followup — already done")
    else:
        _progress("followup")
        t0 = time.monotonic()
        log.info("pipeline followup start")
        from app.processing.followup import write_followup_md
        write_followup_md(
            path=doc_paths["followup"],
            title=title,
            started_at=started_at,
            analysis_path=doc_paths["analysis"],
            prompt_path=doc_paths["followup_prompt"],
            ask_claude=ask_claude,
        )
        _followup_sec = time.monotonic() - t0
        with get_conn() as conn:
            conn.execute(
                "UPDATE jobs SET followup_path=?, followup_duration_sec=?, "
                "updated_at=datetime('now') WHERE id=?",
                (str(doc_paths["followup"]), _followup_sec, job_id),
            )
        log.info("pipeline followup done  %.1f s  → %s", _followup_sec, doc_paths["followup"])

    _set_job_status(job_id, "done")
    _progress("done")
    log.info("pipeline done  job=%d", job_id)

    # Whisper и pyannote оба работают в subprocess — VRAM освобождается
    # автоматически при завершении дочернего процесса, unload не нужен.

    return doc_paths["transcription"]


def _set_job_status(job_id: int, status: str, error: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status=?, error=?, updated_at=datetime('now') WHERE id=?",
            (status, error or None, job_id),
        )
