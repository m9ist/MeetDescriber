"""
Виджет визуализации аудио-спектра во время записи.

Маленькое плавающее окно без рамки (300×75px), показывает FFT-спектр
в реальном времени (20 fps). Цвет баров: зелёный → жёлтый → красный.

Использование:
    widget = SpectrumWidget(root)
    capture.on_audio_frame = widget.push_frame
    widget.show()
    ...
    widget.begin_stopping(stage_fn); widget.end_stopping(ok)

Остановка записи занимает секунды (ждём поток захвата и lb-reader, см.
AudioCapture.stop). Чтобы это было видно, на это время виджет переходит в
режим «завершаю»: begin_stopping(stage_fn) — серые затухающие бары, этап и
таймер; end_stopping(ok) — короткий итог и закрытие окна.
"""
from __future__ import annotations

import logging
import struct
import threading
import time
import tkinter as tk
import traceback
from typing import Optional

import numpy as np

import config

log = logging.getLogger(__name__)

N_BARS = 40
WIDTH = 300
BAR_H = 52
LABEL_H = 18
HEIGHT = BAR_H + LABEL_H
PAD = 5
UPDATE_MS = 50          # 20 fps
DECAY = 0.78            # плавное затухание баров
BUFFER_FRAMES = 2048    # кол-во PCM-фреймов в кольцевом буфере
DONE_HOLD_MS = 1500     # сколько держать итог остановки перед закрытием


class SpectrumWidget:
    def __init__(self, root: tk.Tk, schedule_fn=None) -> None:
        self._root = root
        self._win: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None

        self._lock = threading.Lock()
        self._buf = bytearray()   # кольцевой буфер PCM int16
        self._rate = 48000
        self._channels = 2

        self._smoothed = [0.0] * N_BARS

        # "rec" | "stopping" | "done_ok" | "done_warn"
        self._state = "rec"
        self._stage_fn = None
        self._stop_t0 = 0.0
        self._stop_elapsed = 0.0
        # Поколение окна: отложенное закрытие после итога не должно снести
        # окно новой записи, если она успела стартовать.
        self._gen = 0

        # На Mac обязателен schedule_fn (App._schedule) — root.after() небезопасен:
        # tick 20Hz вместе с NSMenuTrackingSession → SIGABRT _Py_FatalError_TstateNULL.
        # Подробнее: CLAUDE.md → Mac-специфичные решения.
        if schedule_fn is not None:
            self._schedule = schedule_fn
        else:
            def _default_schedule(fn, delay_ms: int = 0):
                root.after(delay_ms, fn)
            self._schedule = _default_schedule

    # ── Публичный API ────────────────────────────────────────────────────────

    def show(self) -> None:
        self._schedule(self._create_window)

    def begin_stopping(self, stage_fn=None) -> None:
        """Режим «завершаю запись». stage_fn() → строка текущего этапа."""
        def go():
            self._state = "stopping"
            self._stage_fn = stage_fn
            self._stop_t0 = time.monotonic()
        self._schedule(go)

    def end_stopping(self, ok: bool) -> None:
        """Показывает итог остановки и закрывает окно через DONE_HOLD_MS."""
        def go():
            self._stop_elapsed = time.monotonic() - self._stop_t0
            self._state = "done_ok" if ok else "done_warn"
            gen = self._gen

            def close():
                if gen == self._gen:
                    self._destroy_window()
            self._schedule(close, DONE_HOLD_MS)
        self._schedule(go)

    def push_frame(self, raw: bytes) -> None:
        """Вызывается из потока захвата на каждый read (512 фреймов)."""
        with self._lock:
            self._buf.extend(raw)
            # Храним не больше BUFFER_FRAMES фреймов (int16 * channels → 2*ch байт/фрейм)
            max_bytes = BUFFER_FRAMES * self._channels * 2
            if len(self._buf) > max_bytes:
                self._buf = self._buf[-max_bytes:]

    def set_format(self, rate: int, channels: int) -> None:
        """Вызывается из потока захвата перед первым кадром записи."""
        with self._lock:
            self._rate = rate
            self._channels = channels

    # ── Окно ────────────────────────────────────────────────────────────────

    def _create_window(self) -> None:
        self._gen += 1
        self._state = "rec"
        self._stage_fn = None
        with self._lock:
            self._buf = bytearray()
        if self._win and self._win.winfo_exists():
            return

        win = tk.Toplevel(self._root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.88)
        win.configure(bg="#111111")

        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        x = sw - WIDTH - 20
        y = sh - HEIGHT - 60   # чуть выше панели задач
        win.geometry(f"{WIDTH}x{HEIGHT}+{x}+{y}")

        canvas = tk.Canvas(win, width=WIDTH, height=HEIGHT,
                           bg="#111111", highlightthickness=0)
        canvas.pack()

        self._win = win
        self._canvas = canvas
        self._smoothed = [0.0] * N_BARS

        # На Mac «-topmost» работает только внутри Python-приложения.
        # Чтобы спектр был поверх Chrome и других апп — поднимаем NSWindow level.
        if config.IS_MAC:
            self._raise_above_apps_mac(win)

        self._tick()

    def _raise_above_apps_mac(self, win: tk.Toplevel) -> None:
        """Устанавливает NSWindow level в floating — выше окон других приложений."""
        try:
            win.update_idletasks()
            from AppKit import NSApp, NSFloatingWindowLevel
            w = win.winfo_width()
            h = win.winfo_height()
            for nswin in NSApp.windows():
                fr = nswin.frame()
                if int(fr.size.width) == w and int(fr.size.height) == h:
                    nswin.setLevel_(NSFloatingWindowLevel)
                    return
            log.warning("spectrum: NSWindow %dx%d не найден среди NSApp.windows()", w, h)
        except Exception:
            log.error("spectrum NSWindow level error:\n%s", traceback.format_exc())

    def _destroy_window(self) -> None:
        if self._win and self._win.winfo_exists():
            self._win.destroy()
        self._win = None
        self._canvas = None

    # ── Анимация ────────────────────────────────────────────────────────────

    def _tick(self) -> None:
        try:
            if not self._win or not self._win.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            if self._state != "rec":
                # Захват уже не пишет — бары гаснут, звук больше не анализируем.
                self._smoothed = [v * DECAY for v in self._smoothed]
                self._draw(self._smoothed)
                self._schedule(self._tick, UPDATE_MS)
                return
            bars = self._compute_bars()
            if self._compute_rms() < config.SILENCE_THRESHOLD_RMS:
                self._smoothed = [0.0] * N_BARS
            else:
                for i in range(N_BARS):
                    self._smoothed[i] = max(bars[i], self._smoothed[i] * DECAY)
            self._draw(self._smoothed)
        except Exception:
            log.error("spectrum _tick error:\n%s", traceback.format_exc())
        self._schedule(self._tick, UPDATE_MS)

    def _compute_rms(self) -> float:
        with self._lock:
            data = bytes(self._buf[-4096:])
        ch = self._channels
        if not ch:
            return 0.0
        count = len(data) // (2 * ch)
        if count < 16:
            return 0.0
        samples = np.frombuffer(data, dtype=np.int16)[::ch].astype(np.float32)
        return float(np.sqrt(np.mean(samples ** 2)))

    def _compute_bars(self) -> list[float]:
        with self._lock:
            data = bytes(self._buf)

        ch = self._channels
        if not ch:
            return [0.0] * N_BARS
        count = len(data) // (2 * ch)
        if count < 64:
            return [0.0] * N_BARS

        # Распаковываем только первый канал. Буфер не всегда кратен кадру: пока
        # loopback молчит, захват шлёт сюда моно-кадры микрофона, а ch остаётся 2 —
        # неполный хвост отбрасываем, иначе unpack падает с struct.error.
        samples = struct.unpack(f"<{count * ch}h", data[: count * ch * 2])
        mono = np.array(samples[::ch], dtype=np.float32) / 32768.0

        # Берём последние BUFFER_FRAMES семплов
        n = BUFFER_FRAMES
        if len(mono) < n:
            mono = np.pad(mono, (n - len(mono), 0))
        else:
            mono = mono[-n:]

        # Окно Ханна + FFT
        window = np.hanning(n)
        spectrum = np.abs(np.fft.rfft(mono * window))

        # Частотный диапазон: 80 Гц – 8000 Гц (речь + музыка)
        freq_res = self._rate / n
        lo_bin = max(1, int(80 / freq_res))
        hi_bin = min(len(spectrum), int(8000 / freq_res))
        spectrum = spectrum[lo_bin:hi_bin]
        if len(spectrum) == 0:
            return [0.0] * N_BARS

        # Логарифмическое разбиение на N_BARS бинов
        log_lo = np.log10(max(lo_bin, 1))
        log_hi = np.log10(hi_bin)
        edges = np.logspace(log_lo, log_hi, N_BARS + 1, base=10)
        total = len(spectrum)

        bars: list[float] = []
        for i in range(N_BARS):
            a = int(edges[i] - lo_bin)
            b = int(edges[i + 1] - lo_bin) + 1
            a = max(0, min(a, total))
            b = max(a + 1, min(b, total))
            val = float(np.mean(np.abs(spectrum[a:b])))
            bars.append(val)

        # Нормализация (скользящий пик через smoothed даст стабильность)
        peak = max(bars) if max(bars) > 0 else 1.0
        return [min(1.0, v / peak) for v in bars]

    def _draw(self, bars: list[float]) -> None:
        c = self._canvas
        c.delete("all")

        # Фон
        c.create_rectangle(0, 0, WIDTH, HEIGHT, fill="#111111", outline="")

        self._draw_header(c)
        gray = self._state != "rec"

        # Бары
        usable_w = WIDTH - PAD * 2
        bar_slot = usable_w / N_BARS

        for i, v in enumerate(bars):
            x0 = PAD + i * bar_slot + 1
            x1 = PAD + (i + 1) * bar_slot - 1
            h = max(2, int(v * (BAR_H - 4)))
            y_bot = HEIGHT - 2
            y_top = y_bot - h

            # Цвет: зелёный → жёлтый → красный
            if v < 0.5:
                r = int(v * 2 * 220)
                g = 210
            else:
                r = 220
                g = int((1.0 - (v - 0.5) * 2) * 210)
            b = 30
            color = "#555555" if gray else f"#{r:02x}{g:02x}{b:02x}"

            c.create_rectangle(x0, y_top, x1, y_bot, fill=color, outline="")

        # Тонкая рамка; в режиме остановки — цветом состояния
        border = {"stopping": "#ff9900", "done_ok": "#33cc55",
                  "done_warn": "#ffcc00"}.get(self._state, "#333333")
        c.create_rectangle(0, 0, WIDTH - 1, HEIGHT - 1,
                           outline=border, width=1 if self._state == "rec" else 2)

    def _draw_header(self, c: tk.Canvas) -> None:
        font = (config.UI_FONT, 7, "bold")
        if self._state == "rec":
            c.create_oval(5, 5, 13, 13, fill="#ff2222", outline="")
            c.create_text(17, 9, text="REC", fill="#ff5555", anchor="w", font=font)
            return
        if self._state == "stopping":
            elapsed = time.monotonic() - self._stop_t0
            stage = ""
            if self._stage_fn is not None:
                try:
                    stage = self._stage_fn() or ""
                except Exception:
                    log.error("spectrum stage_fn error", exc_info=True)
            # Мигающий квадрат «стоп» — видно, что UI жив и ждёт.
            if int(elapsed * 2) % 2 == 0:
                c.create_rectangle(5, 5, 13, 13, fill="#ff9900", outline="")
            text = f"ЗАВЕРШАЮ · {stage} · {elapsed:.1f} с" if stage \
                else f"ЗАВЕРШАЮ · {elapsed:.1f} с"
            c.create_text(17, 9, text=text, fill="#ffaa33", anchor="w", font=font)
            return
        if self._state == "done_ok":
            text, color = f"✓ ЗАПИСЬ ЗАВЕРШЕНА · {self._stop_elapsed:.1f} с", "#55dd77"
        else:
            text, color = (f"⚠ ЗАВЕРШЕНО НЕШТАТНО · {self._stop_elapsed:.1f} с",
                           "#ffcc33")
        c.create_text(5, 9, text=text, fill=color, anchor="w", font=font)
