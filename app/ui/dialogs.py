"""
Диалоговые окна.

- MeetingStartDialog: название совещания + агенда (+ выбор источника при ручном запуске)
- SourceSelectorDialog: выбор аудиоустройства или вкладки браузера
- ClaudeManualDialog: окно этапа — запуск анализа и follow-up через Claude или pi
"""
import logging
import queue
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import scrolledtext, ttk
from typing import Optional

import config
from app.processing.agents import EFFORT, OK, STOPPED, TITLES, AgentRunner, Choice, Result, Run
from app.ui.mac_window import harden_for_mac
from app.ui.user_actions import log_action

log = logging.getLogger(__name__)


# Thread-safe планировщик: App._schedule(fn, delay_ms=0). На Mac обязателен,
# иначе вызовы tkinter из worker-потоков (subprocess.run и т.д.) проваливаются
# без ошибки — диалог замирает.
_schedule_app: Optional[callable] = None


def set_schedule(schedule_fn) -> None:
    """Регистрирует App._schedule. Вызывать из App.__init__()."""
    global _schedule_app
    _schedule_app = schedule_fn


def _safe_after(win: tk.Toplevel, delay_ms: int, fn: callable) -> None:
    """Безопасный замен win.after для worker-потоков на Mac."""
    if _schedule_app is not None:
        _schedule_app(fn, delay_ms)
    else:
        win.after(delay_ms, fn)


# Virtual Key Codes (Windows-стиль, но tk.event.keycode совпадает на Win + Linux).
# Используем для биндингов Ctrl+C/V/X/A независимо от раскладки клавиатуры —
# на русской раскладке `<Control-c>` не срабатывает (keysym = «с», не «c»).
_VK_A, _VK_C, _VK_V, _VK_X = 65, 67, 86, 88


def _bind_clipboard_shortcuts(widget: tk.Widget) -> None:
    """Биндит Ctrl+C/V/X/A на Entry/Text независимо от раскладки клавиатуры."""
    def handler(event: tk.Event):
        # state bit 0x4 = Control. На некоторых раскладках Ctrl приходит как mod1.
        if not (event.state & 0x4):
            return None
        kc = event.keycode
        if kc == _VK_C:
            widget.event_generate("<<Copy>>")
            return "break"
        if kc == _VK_V:
            widget.event_generate("<<Paste>>")
            return "break"
        if kc == _VK_X:
            widget.event_generate("<<Cut>>")
            return "break"
        if kc == _VK_A:
            if isinstance(widget, (tk.Entry, ttk.Entry)):
                widget.select_range(0, "end")
                widget.icursor("end")
            else:  # tk.Text / ScrolledText
                widget.tag_add("sel", "1.0", "end-1c")
                widget.mark_set("insert", "end-1c")
            return "break"
        return None
    widget.bind("<KeyPress>", handler)


class MeetingStartDialog:
    """
    Диалог заполнения метаданных перед записью.

    Результат:
        dialog.title   — строка или None
        dialog.agenda  — строка или None
        dialog.ok      — True если пользователь нажал OK
    """

    def __init__(
        self,
        parent: tk.Tk,
        default_title: str = "",
    ) -> None:
        self.ok = False
        self.title_value = default_title
        self.agenda_value = ""

        win = tk.Toplevel(parent)
        win.title("Начать запись")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.grab_set()

        self._win = win
        pad = {"padx": 12, "pady": 4}

        # Название
        tk.Label(win, text="Название совещания:", anchor="w").pack(fill="x", **pad)
        self._title_var = tk.StringVar(value=default_title)
        title_entry = tk.Entry(win, textvariable=self._title_var, width=45)
        title_entry.pack(fill="x", **pad)
        _bind_clipboard_shortcuts(title_entry)

        # Агенда
        tk.Label(win, text="Агенда (необязательно):", anchor="w").pack(fill="x", **pad)
        self._agenda_text = scrolledtext.ScrolledText(win, height=4, width=45)
        self._agenda_text.pack(fill="x", **pad)
        _bind_clipboard_shortcuts(self._agenda_text)

        # Кнопки
        btn_frame = tk.Frame(win)
        btn_frame.pack(fill="x", padx=12, pady=(8, 12))

        _btn_kw = {"padx": 10, "pady": 6} if config.IS_WINDOWS else {"padx": 10}

        tk.Button(
            btn_frame, text="Начать запись",
            command=self._on_ok,
            font=(config.UI_FONT, 9, "bold"),
            **_btn_kw,
        ).pack(side="right", padx=(6, 0))

        tk.Button(
            btn_frame, text="Отмена",
            command=win.destroy,
            **_btn_kw,
        ).pack(side="right")

        # Enter в поле названия = начать запись
        title_entry.bind("<Return>", lambda e: self._on_ok())

        # Центрируем окно
        win.update_idletasks()
        sw = parent.winfo_screenwidth()
        sh = parent.winfo_screenheight()
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")

        # Автофокус на поле названия + выделение default-текста,
        # чтобы можно было сразу набирать поверх. focus_force нужен потому
        # что окно с -topmost не всегда получает focus автоматически.
        title_entry.focus_force()
        if default_title:
            title_entry.select_range(0, "end")
            title_entry.icursor("end")

        parent.wait_window(win)

    def _on_ok(self) -> None:
        self.ok = True
        self.title_value = self._title_var.get().strip()
        self.agenda_value = self._agenda_text.get("1.0", "end").strip()
        log_action("dialog_meeting_start_ok", title=self.title_value,
                   agenda_len=len(self.agenda_value))
        self._win.destroy()


class ClaudeManualDialog:
    """
    Окно этапа: запуск анализа или follow-up через Claude либо pi.

    Агент и модель написаны на кнопке запуска, стрелка рядом меняет выбор. Запуск,
    остановка и запомненный выбор — в app/processing/agents.py, окно только показывает.

    result_queue получает STAGE_DONE (документ готов) или None (окно закрыли).
    Во время работы результат уходит только после того, как агент остановлен.
    """

    # Sentinel: документ уже на диске, pipeline пропускает запись
    STAGE_DONE = "__STAGE_DONE__"

    _BUTTON_CHARS = 48  # ширина постоянная: длинное имя модели режется, окно не прыгает

    def __init__(
        self,
        parent: tk.Tk,
        stage: str,
        prompt_path: Optional[Path],
        runner: AgentRunner,
        result_queue: queue.Queue,
        chat_prompt: str = "",
        output_path: Optional[Path] = None,
    ) -> None:
        self._stage = stage
        self._prompt_path = prompt_path
        self._runner = runner
        self._queue = result_queue
        self._chat_prompt = chat_prompt
        self._output_path = output_path

        self._catalog = runner.catalog()
        self._choice = runner.load_choice(stage)
        self._run: Optional[Run] = None      # идёт запуск
        self._run_t0 = 0.0
        self._after_stop: Optional[callable] = None  # что сделать, когда агент остановится
        self._message, self._is_error = "", False
        self._more_open = False
        self._closed = False

        self._win = tk.Toplevel(parent)
        try:
            self._build(parent)
        except Exception:
            self._win.destroy()  # полуживое окно хуже, чем никакого
            raise

    def _build(self, parent: tk.Tk) -> None:
        win = self._win
        win.title(f"for_meets — {self._stage}")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        # На Mac WM_DELETE_WINDOW callback зовётся из NSControlTrackMouse →
        # SIGABRT _Py_FatalError_TstateNULL. Прячем кнопку закрытия.
        if not config.IS_MAC:
            win.protocol("WM_DELETE_WINDOW", self._on_skip)

        _btn_kw = {"padx": 10, "pady": 5} if config.IS_WINDOWS else {"padx": 10}
        body = tk.Frame(win, padx=14, pady=10)
        body.pack(fill="both", expand=True)

        tk.Label(body, text=f"Этап: {self._stage}", anchor="w",
                 font=(config.UI_FONT, 10, "bold")).pack(fill="x", pady=(0, 8))

        row = tk.Frame(body)
        row.pack(fill="x")
        self._run_btn = tk.Button(row, width=self._BUTTON_CHARS, command=self._on_run_or_stop,
                                  font=(config.UI_FONT, 9, "bold"), **_btn_kw)
        self._run_btn.pack(side="left")
        self._menu_btn = tk.Menubutton(row, text="▾", relief="raised", padx=8, pady=5)
        self._menu_btn.pack(side="left", fill="y", padx=(2, 0))
        self._menu = tk.Menu(self._menu_btn, tearoff=False)
        self._menu_btn.config(menu=self._menu)
        tk.Button(row, text="Закрыть окно", command=self._on_skip,
                  **_btn_kw).pack(side="right", padx=(24, 0))

        win.update_idletasks()
        self._status_lbl = tk.Label(body, anchor="w", justify="left",
                                    wraplength=row.winfo_reqwidth())
        self._status_lbl.pack(fill="x", pady=(6, 2))

        self._more_link = tk.Label(body, fg="#555", cursor="hand2", anchor="w")
        self._more_link.pack(fill="x", pady=(4, 0))
        self._more_link.bind("<Button-1>", lambda e: self._toggle_more())
        self._more_box = tk.Frame(body)
        for i, (text, command) in enumerate((
            ("Скопировать промпт", self._on_copy_prompt),
            ("Скопировать команду", self._on_copy_cmd),
            ("Открыть CMD", self._on_open_cmd),
            ("Этап выполнен", self._on_stage_done),
        )):
            tk.Button(self._more_box, text=text, command=command, **_btn_kw).grid(
                row=i // 2, column=i % 2, sticky="ew", padx=(0, 6), pady=2)

        self._check_choice()
        self._refresh()

        # Центрируем
        win.update_idletasks()
        sw = parent.winfo_screenwidth()
        sh = parent.winfo_screenheight()
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")

        # На Mac убираем кнопку закрытия (WM_DELETE_WINDOW → SIGABRT)
        harden_for_mac(win)

    # ── Отображение ──────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        running = self._run is not None
        if running:
            text = "Останавливаю…" if self._after_stop else "Остановить"
        else:
            text = f"Запустить  {self._choice.label}"
        if len(text) > self._BUTTON_CHARS:
            text = text[:self._BUTTON_CHARS - 1] + "…"
        blocked = bool(self._after_stop) if running else bool(self._unavailable())
        self._run_btn.config(text=text, state="disabled" if blocked else "normal")
        self._menu_btn.config(state="disabled" if running else "normal")
        self._fill_menu()
        self._more_link.config(text=("▾ " if self._more_open else "▸ ") + "Ещё")
        self._show_status()

    def _show_status(self) -> None:
        lines = [self._message] if self._message else []
        if self._run is not None:
            # Таймер — своей строкой, чтобы не затирать сообщения кнопок.
            sec = int(time.monotonic() - self._run_t0)
            lines.insert(0, f"{self._choice.label} · {EFFORT} — {sec // 60:02d}:{sec % 60:02d}")
        self._status_lbl.config(text="\n".join(lines), fg="#c0392b" if self._is_error else "#2d6a2d")

    def _set_status(self, msg: str, error: bool = False) -> None:
        self._message, self._is_error = msg, error
        self._show_status()

    def _tick(self, run: Run) -> None:
        if self._closed or self._run is not run:
            return
        self._show_status()
        _safe_after(self._win, 1000, lambda: self._tick(run))

    def _fill_menu(self) -> None:
        self._menu.delete(0, "end")
        for i, (agent, section) in enumerate(self._catalog.items()):
            if i:
                self._menu.add_separator()
            self._menu.add_command(label=TITLES[agent], state="disabled")
            if section.problem:
                self._menu.add_command(label=f"    {section.problem}", state="disabled")
            for model in section.models:
                choice = Choice(agent, model)
                mark = "✓ " if choice == self._choice else "    "
                # Через планировщик: на Mac команда меню приходит из NSMenu, и трогать
                # оттуда tkinter нельзя.
                self._menu.add_command(
                    label=mark + choice.model_label,
                    command=lambda c=choice: _safe_after(self._win, 0, lambda: self._on_pick(c)))

    def _toggle_more(self) -> None:
        self._log("dialog_claude_toggle_more")
        self._more_open = not self._more_open
        if self._more_open:
            self._more_box.pack(fill="x", pady=(4, 0))
        else:
            self._more_box.pack_forget()
        self._refresh()

    # ── Выбор агента и модели ────────────────────────────────────────────────

    def _unavailable(self) -> str:
        return self._runner.unavailable(self._choice, self._catalog)

    def _check_choice(self) -> None:
        problem = self._unavailable()
        self._message, self._is_error = problem, bool(problem)

    def _on_pick(self, choice: Choice) -> None:
        if self._closed or self._run is not None:
            return
        self._log("dialog_claude_pick_model", choice=choice)
        self._choice = choice
        self._check_choice()
        self._refresh()

    # ── Запуск и остановка ───────────────────────────────────────────────────

    def _on_run_or_stop(self) -> None:
        if self._run is not None:
            self._log("dialog_claude_stop")
            self._stop_then(self._show_stopped)
            return
        self._log("dialog_claude_run")
        if self._prompt_path is None or self._output_path is None:
            self._set_status("Промпт не найден", error=True)
            return
        self._runner.save_choice(self._stage, self._choice)
        run = self._runner.start(self._stage, self._choice, self._prompt_path, self._output_path)
        self._run, self._run_t0 = run, time.monotonic()
        self._message, self._is_error = "", False
        self._refresh()
        self._tick(run)

        def worker() -> None:
            result = run.execute()
            _safe_after(self._win, 0, lambda: self._on_finished(result))

        threading.Thread(target=worker, daemon=True, name="agent-run").start()

    def _stop_then(self, action: callable, keep_document: bool = False) -> None:
        """Останавливает агента; action(result) — когда его процессов уже нет."""
        self._after_stop = action
        self._run.stop(keep_document=keep_document)
        self._refresh()

    def _on_finished(self, result: Result) -> None:
        self._run = None
        action, self._after_stop = self._after_stop, None
        if action is not None:
            action(result)
        elif result.status == OK:
            self._close(self.STAGE_DONE)
        elif result.status == STOPPED:  # остановил выход из приложения
            self._show_stopped(result)
        else:
            self._message, self._is_error = f"Ошибка: {result.error}", True
            self._refresh()

    def _show_stopped(self, result: Result) -> None:
        self._message = result.error or "Остановлено. Можно выбрать другую модель."
        self._is_error = bool(result.error)
        self._refresh()

    def _close(self, answer: Optional[str]) -> None:
        self._closed = True
        self._queue.put(answer)
        self._win.destroy()

    # ── Остальные кнопки ─────────────────────────────────────────────────────

    def _log(self, action: str, choice: Optional[Choice] = None) -> None:
        choice = choice or self._choice
        log_action(action, stage=self._stage, agent=choice.agent, model=choice.model)

    def _on_copy_cmd(self) -> None:
        self._log("dialog_claude_copy_cmd")
        if self._prompt_path is None:
            self._set_status("Промпт не найден", error=True)
            return
        problem = self._unavailable()
        if problem:
            self._set_status(problem, error=True)
            return
        self._win.clipboard_clear()
        self._win.clipboard_append(self._runner.shell_command(self._choice, self._prompt_path))
        self._set_status("Команда скопирована в буфер обмена")

    def _on_copy_prompt(self) -> None:
        self._log("dialog_claude_copy_prompt")
        if not self._chat_prompt:
            self._set_status("Промпт не сформирован", error=True)
            return
        self._win.clipboard_clear()
        self._win.clipboard_append(self._chat_prompt)
        self._set_status("Промпт скопирован в буфер обмена")

    def _on_open_cmd(self) -> None:
        self._log("dialog_claude_open_cmd")
        cwd = str(config.ROOT_DIR)
        try:
            if config.IS_WINDOWS:
                subprocess.Popen(["cmd.exe"], cwd=cwd,
                                 creationflags=subprocess.CREATE_NEW_CONSOLE)
            else:
                subprocess.Popen(["open", "-a", "Terminal", cwd])
        except Exception as e:
            log.error("не удалось открыть терминал", exc_info=True)
            self._set_status(f"Не удалось открыть терминал: {e}", error=True)

    def _on_stage_done(self) -> None:
        self._log("dialog_claude_stage_done")
        if self._output_path is None:
            self._set_status("Путь к выходному файлу не задан", error=True)
            return
        if not self._output_path.exists():
            self._set_status(f"Файл не найден: {self._output_path}", error=True)
            return
        if self._run is not None:
            self._win.withdraw()
            self._stop_then(self._finish_stage, keep_document=True)
        else:
            self._close(self.STAGE_DONE)

    def _finish_stage(self, result: Result) -> None:
        # Перед «Этап выполнен» могли успеть нажать «Остановить» — тогда документ удалён.
        if self._output_path.exists():
            self._close(self.STAGE_DONE)
            return
        self._win.deiconify()
        self._refresh()
        self._set_status(f"Файл не найден: {self._output_path}", error=True)

    def _on_skip(self) -> None:
        self._log("dialog_claude_skip")
        if self._run is not None:
            self._win.withdraw()  # остановка занимает доли секунды, ждать её незачем
            self._stop_then(lambda result: self._close(None))
        else:
            self._close(None)


class MeetingEditDialog:
    """
    Диалог редактирования информации о совещании.
    Поля: название, агенда. При смене названия — файлы переименовываются.
    """

    def __init__(
        self,
        parent: tk.Tk,
        title: str = "",
        agenda: str = "",
    ) -> None:
        self.ok = False
        self.title_value = title
        self.agenda_value = agenda

        win = tk.Toplevel(parent)
        win.title("Информация о совещании")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.grab_set()
        self._win = win

        pad = {"padx": 12, "pady": 4}

        tk.Label(win, text="Название совещания:", anchor="w").pack(fill="x", **pad)
        self._title_var = tk.StringVar(value=title)
        title_entry = tk.Entry(win, textvariable=self._title_var, width=45)
        title_entry.pack(fill="x", **pad)
        _bind_clipboard_shortcuts(title_entry)

        tk.Label(win, text="Агенда (необязательно):", anchor="w").pack(fill="x", **pad)
        self._agenda_text = scrolledtext.ScrolledText(win, height=4, width=45)
        self._agenda_text.pack(fill="x", **pad)
        _bind_clipboard_shortcuts(self._agenda_text)
        if agenda:
            self._agenda_text.insert("1.0", agenda)

        btn_frame = tk.Frame(win)
        btn_frame.pack(fill="x", padx=12, pady=(8, 12))

        _btn_kw = {"padx": 10, "pady": 6} if config.IS_WINDOWS else {"padx": 10}

        tk.Button(
            btn_frame, text="Сохранить",
            command=self._on_ok,
            font=(config.UI_FONT, 9, "bold"),
            **_btn_kw,
        ).pack(side="right", padx=(6, 0))

        tk.Button(
            btn_frame, text="Отмена",
            command=win.destroy,
            **_btn_kw,
        ).pack(side="right")

        win.update_idletasks()
        sw = parent.winfo_screenwidth()
        sh = parent.winfo_screenheight()
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")

        # На Mac WM_DELETE_WINDOW (клик по X) → SIGABRT. Прячем кнопку закрытия,
        # закрытие — кнопками «Сохранить»/«Отмена» или Escape.
        harden_for_mac(win)
        if config.IS_MAC:
            win.bind("<Escape>", lambda e: win.destroy())

        title_entry.focus_force()
        if title:
            title_entry.select_range(0, "end")
            title_entry.icursor("end")

        parent.wait_window(win)

    def _on_ok(self) -> None:
        self.ok = True
        self.title_value = self._title_var.get().strip()
        self.agenda_value = self._agenda_text.get("1.0", "end").strip()
        log_action("dialog_meeting_edit_ok", title=self.title_value)
        self._win.destroy()


def ask_edit_meeting_info(
    parent: tk.Tk,
    title: str = "",
    agenda: str = "",
) -> Optional[dict]:
    """Показывает диалог редактирования и возвращает dict или None если отменено."""
    d = MeetingEditDialog(parent, title=title, agenda=agenda)
    if not d.ok:
        return None
    return {"title": d.title_value, "agenda": d.agenda_value}


def ask_confirm(parent: tk.Tk, title: str, message: str) -> bool:
    """Да/Нет с фокусом на «Нет». Вызывать из главного потока Tk."""
    from tkinter import messagebox
    return _over_all_windows(parent, lambda **kw: messagebox.askyesno(
        title, message, icon="warning", default="no", **kw))


def show_info(parent: tk.Tk, title: str, message: str) -> None:
    """Сообщение с одной кнопкой. Вызывать из главного потока Tk."""
    from tkinter import messagebox
    _over_all_windows(parent, lambda **kw: messagebox.showinfo(title, message, **kw))


def _over_all_windows(parent: tk.Tk, show: callable):
    """Показывает messagebox поверх других окон.

    Корень приложения скрыт, и messagebox с ним родителем открывается за
    другими окнами — поэтому родитель временный topmost-Toplevel.
    На Mac родителя не передаём: с -parent Tk делает из messagebox sheet
    к окну, а у скрытого окна sheet не показывается — runModal висел бы
    невидимым и блокировал главный цикл. Без -parent это обычный
    app-modal алерт.
    """
    if config.IS_MAC:
        return show()
    holder = tk.Toplevel(parent)
    holder.withdraw()
    holder.attributes("-topmost", True)
    try:
        return show(parent=holder)
    finally:
        holder.destroy()


def ask_meeting_info(parent: tk.Tk, default_title: str = "") -> Optional[dict]:
    """
    Показывает диалог и возвращает dict или None если отменено.

    Returns:
        {"title": str, "agenda": str} | None
    """
    d = MeetingStartDialog(parent, default_title=default_title)
    if not d.ok:
        return None
    return {"title": d.title_value, "agenda": d.agenda_value}
