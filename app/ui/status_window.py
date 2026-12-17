"""
Модальное окно статуса обработки задания.

Показывается при запуске пайплайна, обновляется по мере прохождения этапов,
закрывается автоматически после завершения. Нельзя закрыть вручную.
Кнопки «Пауза»/«Продолжить» замораживают worker-процесс, «Остановить» убивает его.
"""
from __future__ import annotations

import time
import tkinter as tk
import tkinter.ttk as ttk
from typing import Optional

import config
from app.processing.worker_control import ProcessControl
from app.ui.user_actions import log_action

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_STAGE_LABELS: dict[str, str] = {
    "transcribing": "Транскрипция",
    "diarizing":    "Диаризация",
    "aligning":     "Выравнивание...",
    "analysis":     "Смысловой анализ (LLM)...",
    "followup":     "Follow-up (LLM)...",
    "done":         "Готово ✓",
    "error":        "Ошибка",
    "cancelling":   "Остановка...",
}


def _fmt(sec: float) -> str:
    """Секунды → MM:SS."""
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"


class ProcessingStatusWindow:
    """
    Потокобезопасное окно прогресса.
    Все методы можно вызывать из фонового потока — они маршалируются в UI через after().
    """

    def __init__(self, root: tk.Tk, title: str, schedule_fn=None,
                 control: Optional[ProcessControl] = None) -> None:
        self._root = root
        self._meeting_title = title
        # На Mac root.after() из фонового потока падает с "main thread is not in main loop".
        # Передаём thread-safe schedule_fn (app._schedule) если есть, иначе root.after.
        # schedule_fn принимает (fn, delay_ms=0) для отложенных вызовов.
        if schedule_fn is not None:
            self._schedule = schedule_fn
        else:
            def _default_schedule(fn, delay_ms: int = 0):
                root.after(delay_ms, fn)
            self._schedule = _default_schedule
        self._control = control
        self._stage = ""
        # Таймер этапа: время на паузе не считается.
        self._stage_t0 = 0.0
        self._paused_total = 0.0
        self._pause_t0: Optional[float] = None
        self._diar_step = ""
        self._pause_btn: Optional[tk.Button] = None
        self._stop_btn: Optional[tk.Button] = None
        self._win: Optional[tk.Toplevel] = None
        self._stage_var: Optional[tk.StringVar] = None
        self._detail_var: Optional[tk.StringVar] = None
        self._spinner_var: Optional[tk.StringVar] = None
        self._progress_var: Optional[tk.DoubleVar] = None
        self._progressbar: Optional[ttk.Progressbar] = None
        self._spinner_idx = 0
        self._spinning = False

    # ── Публичный API ─────────────────────────────────────────────────────────

    def show(self) -> None:
        self._schedule(self._create)

    def update(self, stage: str, detail: str = "") -> None:
        self._schedule(lambda: self._update(stage, detail))

    def close(self) -> None:
        self._schedule(self._destroy)

    # ── Внутреннее ────────────────────────────────────────────────────────────

    def _create(self) -> None:
        if self._win and self._win.winfo_exists():
            return

        win = tk.Toplevel(self._root)
        win.title("for_meets — обработка")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        # На Mac WM_DELETE_WINDOW зовётся из NSControlTrackMouse → SIGABRT.
        # На Win/Linux запрещаем закрытие через no-op. На Mac убираем кнопку X.
        if not config.IS_MAC:
            win.protocol("WM_DELETE_WINDOW", lambda: None)

        w, h = 380, 140
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        win.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")

        frame = tk.Frame(win, bg="#1a1a2e", padx=18, pady=14)
        frame.pack(fill="both", expand=True)

        tk.Label(
            frame,
            text=f"Обработка: {self._meeting_title}",
            bg="#1a1a2e", fg="#7777aa",
            font=(config.UI_FONT, 9),
            anchor="w",
        ).pack(fill="x")

        # Строка: "Транскрипция  25:44 / 38:12  ⠹"
        row = tk.Frame(frame, bg="#1a1a2e")
        row.pack(fill="x", pady=(8, 0))

        self._stage_var = tk.StringVar(value="Запуск...")
        tk.Label(
            row, textvariable=self._stage_var,
            bg="#1a1a2e", fg="#ffffff",
            font=(config.UI_FONT, 11, "bold"),
            anchor="w",
        ).pack(side="left")

        self._detail_var = tk.StringVar(value="")
        tk.Label(
            row, textvariable=self._detail_var,
            bg="#1a1a2e", fg="#aaaacc",
            font=(config.UI_FONT, 10),
            anchor="w",
        ).pack(side="left", padx=(8, 0))

        self._spinner_var = tk.StringVar(value="")
        tk.Label(
            row, textvariable=self._spinner_var,
            bg="#1a1a2e", fg="#5566cc",
            font=(config.UI_FONT, 13),
            anchor="e",
        ).pack(side="right")

        # Прогресс-бар
        style = ttk.Style(win)
        style.theme_use("default")
        style.configure(
            "meets.Horizontal.TProgressbar",
            troughcolor="#2a2a4e",
            background="#5566cc",
            bordercolor="#1a1a2e",
            lightcolor="#5566cc",
            darkcolor="#4455bb",
        )
        self._progress_var = tk.DoubleVar(value=0.0)
        self._progressbar = ttk.Progressbar(
            frame,
            variable=self._progress_var,
            maximum=100.0,
            mode="indeterminate",
            style="meets.Horizontal.TProgressbar",
            length=344,
        )
        self._progressbar.pack(fill="x", pady=(6, 0))
        self._progressbar.start(50)  # indeterminate по умолчанию

        if self._control is not None:
            buttons = tk.Frame(frame, bg="#1a1a2e")
            buttons.pack(anchor="e", pady=(6, 0))
            self._pause_btn = tk.Button(
                buttons,
                text="Пауза",
                command=self._on_pause_toggle,
                font=(config.UI_FONT, 9),
                relief="flat",
                bg="#2a2a4e", fg="#aaaacc",
                activebackground="#3a3a5e", activeforeground="#ffffff",
                padx=8, pady=2,
            )
            self._pause_btn.pack(side="left", padx=(0, 6))
            self._stop_btn = tk.Button(
                buttons,
                text="Остановить",
                command=self._on_cancel,
                font=(config.UI_FONT, 9),
                relief="flat",
                bg="#3a2a2e", fg="#cc7777",
                activebackground="#4a2a2e", activeforeground="#ff9999",
                padx=8, pady=2,
            )
            self._stop_btn.pack(side="left")

        self._win = win
        self._spinning = True

        # На Mac убираем кнопку закрытия (X) — закрытие только программно через _destroy.
        if config.IS_MAC:
            from app.ui.mac_window import harden_for_mac
            harden_for_mac(win)

        self._tick()

    def _update(self, stage: str, detail: str) -> None:
        if not self._win or not self._win.winfo_exists():
            return

        # На стадиях LLM пользователь работает с ClaudeManualDialog —
        # статус-окно дублирует его и мешает. Прячем его на время.
        if stage in ("analysis", "followup"):
            self._win.withdraw()
            return
        else:
            self._win.deiconify()

        # После «Остановить» умирающий пайплайн ещё может прислать прогресс —
        # не даём ему перетереть «Остановка...».
        if self._stage == "cancelling" and stage not in ("done", "error"):
            return
        if stage != self._stage:
            self._stage_t0 = time.monotonic()
            self._paused_total = 0.0
            if self._pause_t0 is not None:
                self._pause_t0 = self._stage_t0
        self._stage = stage
        self._update_stage_label()

        if stage == "transcribing" and "/" in detail:
            # detail = "1544/2292" — секунды
            try:
                cur, total = detail.split("/")
                cur_f, total_f = float(cur), float(total)
                pct = min(cur_f / total_f * 100, 100.0) if total_f > 0 else 0.0

                self._detail_var.set(f"{_fmt(cur_f)} / {_fmt(total_f)}")
                self._progress_var.set(pct)

                # Переключаем в determinate режим при первом реальном прогрессе
                if self._progressbar and self._progressbar["mode"] == "indeterminate":
                    self._progressbar.stop()
                    self._progressbar.configure(mode="determinate")
            except ValueError:
                pass
        elif stage == "diarizing":
            # detail = текущий шаг pyannote («эмбеддинги 45%»), время тикает в _tick
            if detail:
                self._diar_step = detail
            self._render_diarizing()
        elif stage in ("done", "error"):
            self._detail_var.set(detail if detail else "")
            if self._progressbar:
                self._progressbar.stop()
                self._progressbar.configure(mode="determinate")
                self._progress_var.set(100.0 if stage == "done" else 0.0)
            self._spinner_var.set("")
        else:
            self._detail_var.set("")
            # Возвращаем indeterminate для стадий без прогресса
            if self._progressbar and self._progressbar["mode"] == "determinate":
                self._progressbar.configure(mode="indeterminate")
                self._progressbar.start(50)

    def _tick(self) -> None:
        try:
            if not self._win or not self._win.winfo_exists():
                return
        except tk.TclError:
            return
        if self._spinning and self._spinner_var:
            self._spinner_var.set(SPINNER[self._spinner_idx % len(SPINNER)])
            self._spinner_idx += 1
        if self._stage == "diarizing":
            self._render_diarizing()
        self._schedule(self._tick, 100)

    def _stage_elapsed(self) -> float:
        now = time.monotonic()
        paused = self._paused_total
        if self._pause_t0 is not None:
            paused += now - self._pause_t0
        return max(0.0, now - self._stage_t0 - paused)

    def _render_diarizing(self) -> None:
        if not self._detail_var:
            return
        elapsed = _fmt(self._stage_elapsed())
        self._detail_var.set(f"{self._diar_step} · {elapsed}" if self._diar_step else elapsed)

    def _on_pause_toggle(self) -> None:
        if self._control is None or self._control.cancelled:
            return
        if self._control.paused:
            log_action("status_window_resume", meeting_title=self._meeting_title, stage=self._stage)
            self._control.resume()
            if self._pause_t0 is not None:
                self._paused_total += time.monotonic() - self._pause_t0
                self._pause_t0 = None
            self._pause_btn.configure(text="Пауза")
        else:
            log_action("status_window_pause", meeting_title=self._meeting_title, stage=self._stage)
            self._control.pause()
            self._pause_t0 = time.monotonic()
            self._pause_btn.configure(text="Продолжить")
        self._update_stage_label()
        if self._progressbar and self._progressbar["mode"] == "indeterminate":
            if self._control.paused:
                self._progressbar.stop()
            else:
                self._progressbar.start(50)

    def _update_stage_label(self) -> None:
        if not self._stage_var:
            return
        label = _STAGE_LABELS.get(self._stage, self._stage or "Запуск...")
        paused = (self._control is not None and self._control.paused
                  and self._stage not in ("done", "error", "cancelling"))
        self._stage_var.set(f"⏸ Пауза · {label}" if paused else label)
        self._spinning = not paused and self._stage not in ("done", "error")

    def _on_cancel(self) -> None:
        log_action("status_window_stop", meeting_title=self._meeting_title, stage=self._stage)
        self._update("cancelling", "")
        for btn in (self._pause_btn, self._stop_btn):
            if btn:
                btn.configure(state="disabled")
        # Пауза могла остановить анимацию — «Остановка...» не должна выглядеть зависшей.
        if self._progressbar and self._progressbar["mode"] == "indeterminate":
            self._progressbar.start(50)
        if self._control:
            # Убивает текущий worker (terminate → kill по таймауту); пайплайн
            # получает PipelineCancelledError и закрывает окно сам.
            self._control.stop()

    def _destroy(self) -> None:
        if self._win and self._win.winfo_exists():
            self._win.destroy()
        self._win = None
