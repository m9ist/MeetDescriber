"""
Точка входа приложения for_meets.

Жизненный цикл:
  1. Инициализация БД и конфига
  2. Запуск Native Messaging хоста (слушает Chrome)
  3. Запуск tray-иконки
  4. Главный поток — tkinter mainloop (все диалоги через него)

Встреча (Google Meet):
  Chrome → meet_started → уведомление → AudioCapture.start()
  Chrome → meet_ended   → AudioCapture.stop() → "Обработать сейчас?"

Ручной запуск:
  Tray → "Начать запись" → диалог → AudioCapture.start()
"""
import sys
import atexit
import io
import faulthandler
import json
import logging
import os
import queue
import re
import shutil
import threading
import time
import tkinter as tk
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import config

_LOG_PATH = config.ROOT_DIR / "app.log"
_LOG_MAX_BYTES = 20 * 1024 * 1024


def _rotate_if_big(path: Path) -> None:
    """Ротация при старте, а не по размеру во время работы.

    В app.log пишут ДВА держателя файла — logging и faulthandler (ниже), а на
    Windows переименовать файл с открытым хендлом нельзя: RotatingFileHandler на
    этом молча ломается. В момент старта ни один хендл ещё не открыт.
    """
    if not path.exists() or path.stat().st_size <= _LOG_MAX_BYTES:
        return
    prev = path.with_suffix(path.suffix + ".1")
    try:
        prev.unlink(missing_ok=True)
        path.rename(prev)
    except OSError:
        pass  # файл занят другим инстансом — пишем дальше в тот же


class _FlushFileHandler(logging.FileHandler):
    """FileHandler с немедленным flush — критично когда процесс падает с SIGABRT."""
    def emit(self, record):
        super().emit(record)
        self.flush()


log = logging.getLogger("app")
# Файл дампа faulthandler и консольных событий. Открывается в _init_process().
_fault_log = None


# ── Наблюдаемость выхода ──────────────────────────────────────────────────────
# Приложение умело исчезать, не оставив ни строчки: парного лога к "app start" не
# было, stderr выбрасывается лончером (start_windows.vbs, скрытое окно), а
# faulthandler ловит только fault'ы (SIGSEGV/SIGABRT) — но не штатный выход, не
# CTRL-события Windows и не TerminateProcess. Ниже — минимум, после которого
# каждый вариант смерти оставляет след.
# На Mac выход идёт через os._exit(0) (сознательно, иначе crash reporter), поэтому
# ни atexit, ни finally в main() там не срабатывают — всё это про Windows.

def _thread_excepthook(args) -> None:
    """Необработанное исключение в фоновом потоке.

    По умолчанию Python пишет его в stderr, который у нас уходит в никуда, и поток
    умирает молча. Так, например, теряется смерть потока pystray: иконка исчезает,
    процесс жив, а снаружи это выглядит как падение приложения.
    """
    log.critical(
        "Unhandled exception in thread %s:\n%s",
        args.thread.name if args.thread else "?",
        "".join(traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback)),
    )


if sys.platform == "win32":
    # Процесс консольный (python.exe со скрытым окном), поэтому при закрытии
    # консоли Windows шлёт CTRL_*-событие и гасит его штатно — ни fault'а, ни
    # отчёта WER. Пишем прямо в файл дампа, минуя logging: на этом этапе
    # handler'ы уже могут не отработать.
    # Logoff и shutdown сюда НЕ приходят: у процесса, загрузившего user32.dll
    # (tkinter, pystray), Windows не вызывает консольный обработчик на
    # CTRL_LOGOFF и CTRL_SHUTDOWN. Их ловит App._on_session_ending.
    import ctypes as _ctypes
    from ctypes import wintypes as _wintypes

    _CTRL_EVENT_NAMES = {0: "CTRL_C", 1: "CTRL_BREAK", 2: "CTRL_CLOSE",
                         5: "CTRL_LOGOFF", 6: "CTRL_SHUTDOWN"}

    def _on_console_ctrl(event_type: int) -> bool:
        try:
            _fault_log.write(
                f"\n=== ConsoleCtrlEvent "
                f"{_CTRL_EVENT_NAMES.get(event_type, event_type)} "
                f"pid={os.getpid()} ===\n"
            )
            _fault_log.flush()
        except Exception:
            pass
        return False  # дефолтную обработку не подавляем

    # Ссылку держим в модуле: иначе GC соберёт обёртку, и Windows вызовет
    # освобождённую память.
    _CONSOLE_CTRL_HANDLER = _ctypes.WINFUNCTYPE(
        _wintypes.BOOL, _wintypes.DWORD)(_on_console_ctrl)


def _init_process() -> None:
    """Открывает app.log и вешает на процесс обработчики выхода.

    Вызывается только когда модуль запущен как приложение (python -m app.main).
    Раньше всё это выполнялось при импорте, и любой `import app.main` — проверка
    импорта из Контракта репы, разовый скрипт — дописывал в боевой app.log свои
    «=== app start ===» и «app exit» посреди работающего приложения. Разбор смерти
    приложения по логу на таких ложных стартах врёт.
    """
    global _fault_log

    _rotate_if_big(_LOG_PATH)
    _rotate_if_big(config.ROOT_DIR / "app.err.log")  # stderr от лончера

    # faulthandler пишет напрямую через OS write() — работает даже при SIGABRT.
    # Направляем в app.log чтобы трейсбек был там, а не только в терминале.
    _fault_log = open(_LOG_PATH, "a", buffering=1)
    faulthandler.enable(file=_fault_log)

    handlers: list[logging.Handler] = [_FlushFileHandler(_LOG_PATH, encoding="utf-8")]
    # Дублировать лог в stderr есть смысл только когда там терминал (запуск руками:
    # python -m app.main). Под лончером stderr перенаправлен в app.err.log, и такой
    # handler превращал бы его во вторую полную копию app.log; нужны там только
    # сообщения, до логгера не доходящие — traceback'и уровня интерпретатора.
    try:
        stderr_is_tty = bool(sys.stderr and sys.stderr.isatty())
    except (AttributeError, ValueError):
        stderr_is_tty = False
    if stderr_is_tty:
        handlers.append(logging.StreamHandler(sys.stderr))

    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        handlers=handlers,
    )
    log.info("=== app start ===")  # первая запись сразу при старте

    # Подавляем DEBUG-спам от numba/httpcore — захламляет лог. faster_whisper —
    # это оценка качества чанков: две-три строки на каждый чанк записи, половина
    # всего app.log.
    for noisy in ("numba", "httpcore", "httpx", "urllib3", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    atexit.register(lambda: log.warning("=== app exit (atexit) pid=%s ===", os.getpid()))
    threading.excepthook = _thread_excepthook
    if sys.platform == "win32":
        _ctypes.windll.kernel32.SetConsoleCtrlHandler(_CONSOLE_CTRL_HANDLER, True)


# До тяжёлых импортов ниже: faulthandler должен поймать и падение при импорте.
if __name__ == "__main__":
    _init_process()

from app.storage.db import init_db, get_conn, update_session, update_job_paths
from app.storage.file_manager import rename_session_docs
from app.capture.audio_capture import AudioCapture
from app.extension.native_host import BRIDGE_HOST, BRIDGE_PORT
from app.processing.agents import AgentRunner
from app.ui import notifications, tray as tray_module, dialogs
from app.ui.spectrum import SpectrumWidget
from app.ui.status_window import ProcessingStatusWindow
from app.ui.user_actions import log_action


# Интервал heartbeat'а: раз в 5 минут — достаточно, чтобы датировать смерть
# приложения, и не заваливает лог (288 строк в сутки).
HEARTBEAT_INTERVAL_MS = 5 * 60 * 1000


class App:
    def __init__(self) -> None:
        init_db()

        self._capture: Optional[AudioCapture] = None
        self._current_session_id: Optional[int] = None
        self._current_title: str = ""
        self._skip_tab_ids: set[int] = set()  # встречи помеченные "не записывать"
        self._latest_tabs: list[dict] = []    # последний известный список вкладок Chrome
        self._current_tab_id: Optional[int] = None  # Meet-вкладка активной записи (для meet_title)
        # Идёт остановка захвата в фоне (см. _stop_capture_async): новую запись
        # не стартуем, пока прежние стримы и PortAudio не разрушены, — откладываем
        # её в _pending_start и запускаем, когда остановка закончится.
        self._stopping: bool = False
        self._stop_thread: Optional[threading.Thread] = None
        self._pending_start: Optional[dict] = None
        self._quitting: bool = False  # после _on_quit новые записи не стартуют
        # ProcessControl идущих пайплайнов: на выходе их worker'ы надо убить —
        # замороженный паузой worker иначе переживёт приложение и будет держать VRAM.
        # Значение — job_id: удаление из трея пропускает задания с живым пайплайном.
        self._pipeline_controls: dict = {}
        self._pipeline_lock = threading.Lock()  # запуск приходит и из трея, и из окон
        self._agents = AgentRunner()
        # На Mac: PyObjC callbacks не могут безопасно вызывать tkinter напрямую.
        # Все tkinter-операции передаём через эту очередь и выполняем в main loop.
        self._mac_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._running: bool = True  # флаг выхода для ручного event loop на Mac
        self._bridge_thread: Optional[threading.Thread] = None

        # Tkinter root — главный поток
        self._root = tk.Tk()
        self._root.withdraw()
        self._root.title("for_meets")
        self._root.report_callback_exception = self._on_tk_error
        if config.IS_WINDOWS:
            # Tk отдаёт WM_QUERYENDSESSION этим протоколом, в том числе скрытому root.
            self._root.protocol("WM_SAVE_YOURSELF", self._on_session_ending)
        notifications.set_root(self._root)
        notifications.set_schedule(self._schedule)
        dialogs.set_schedule(self._schedule)

        self._spectrum = SpectrumWidget(self._root, schedule_fn=self._schedule)

        # Tray
        self._tray = tray_module.ForMeetsTray(
            on_start_manual=self._on_start_manual,
            on_stop=self._on_stop_manual,
            on_process_job=self._on_process_job,
            on_quit=self._on_quit,
            on_edit_job=self._on_edit_job,
            on_delete_job=self._on_delete_job,
            on_delete_all_pending=self._on_delete_all_pending,
            on_dismiss_job=self._on_dismiss_job,
            on_open_meetings_window=self._on_open_meetings_window,
        )

        # События от Chrome-расширения приходят через TCP-мост: Chrome запускает
        # standalone-хост (app/extension/native_host.py → for_meets_host.exe),
        # который пересылает meet_started/meet_ended/tabs на 127.0.0.1:BRIDGE_PORT.
        self._bridge_handlers: dict = {
            "meet_started": self._handle_meet_started,
            "meet_ended": self._handle_meet_ended,
            "meet_title": self._handle_meet_title,
            "tabs": self._handle_tabs,
        }

    # ── Запуск ────────────────────────────────────────────────────────────────

    def run(self) -> None:
        self._bridge_thread = threading.Thread(
            target=self._run_bridge_server,
            daemon=True,
            name="ext-bridge",
        )
        self._bridge_thread.start()

        self._refresh_tray_jobs()
        self._schedule(self._heartbeat, HEARTBEAT_INTERVAL_MS)

        if config.IS_MAC:
            # macOS: ручной event loop — единственный безопасный способ совместить
            # tkinter (Aqua/Tk) и pystray (PyObjC/NSStatusItem).
            # root.mainloop() отпускает GIL в C-коде Tk; PyObjC callback из NSMenu
            # в этот момент получает GIL released → SIGABRT.
            # Решение: дренируем NSApp и tkinter по очереди, GIL всегда у нас.
            import AppKit
            import Foundation
            self._tray.start_for_mac()
            ns_app = AppKit.NSApplication.sharedApplication()
            ns_app.finishLaunching()
            while self._running:
                # Обрабатываем NSApp события (меню, иконка)
                event = ns_app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                    AppKit.NSUIntegerMax,
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.01),
                    AppKit.NSDefaultRunLoopMode,
                    True,
                )
                if event:
                    ns_app.sendEvent_(event)
                # Дренируем очередь от PyObjC callbacks → выполняем в main thread
                while not self._mac_queue.empty():
                    try:
                        fn = self._mac_queue.get_nowait()
                        fn()
                    except Exception:
                        log.error("mac_queue callback error", exc_info=True)
                # Обрабатываем tkinter события
                try:
                    self._root.update()
                except tk.TclError:
                    break  # root был уничтожен → выход
            # Корректное завершение: убираем иконку, затем жёсткий выход.
            # ns_app.terminate_() и sys.exit() вызывают зачистку daemon-потоков
            # что приводит к crash-репорту macOS. os._exit() завершает немедленно.
            try:
                self._tray.stop()
            except Exception:
                pass
            import os as _os
            _os._exit(0)
        else:
            # Windows: tkinter занимает main thread, pystray — фоновый поток.
            self._tray.start()
            self._root.mainloop()

    # ── Мост с Chrome-расширением ─────────────────────────────────────────────

    def _run_bridge_server(self) -> None:
        """TCP-сервер для событий от native-host'а (запущенного Chrome'ом).

        Протокол: JSON-объект на строку. Хост переподключается сам при обрыве.
        """
        import socket

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((BRIDGE_HOST, BRIDGE_PORT))
        except OSError:
            # Порт занят — вероятно второй экземпляр приложения. Автостарт
            # будет работать только в первом; логируем и не падаем.
            log.error("bridge: port %d busy — autostart from Chrome disabled "
                      "in this instance", BRIDGE_PORT, exc_info=True)
            return
        srv.listen(2)
        log.info("bridge: listening on %s:%d", BRIDGE_HOST, BRIDGE_PORT)
        while True:
            try:
                conn, addr = srv.accept()
            except OSError:
                log.error("bridge: accept failed", exc_info=True)
                return
            log.info("bridge: host connected from %s", addr)
            threading.Thread(
                target=self._serve_bridge_conn,
                args=(conn,),
                daemon=True,
                name="ext-bridge-conn",
            ).start()

    def _serve_bridge_conn(self, conn) -> None:
        buf = b""
        with conn:
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        log.warning("bridge: bad message %r", line[:200])
                        continue
                    handler = self._bridge_handlers.get(msg.get("type"))
                    if handler:
                        try:
                            handler(msg)
                        except Exception:
                            log.error("bridge: handler %s failed", msg.get("type"),
                                      exc_info=True)
        log.info("bridge: host disconnected")

    # ── Обработчики Chrome ────────────────────────────────────────────────────

    @staticmethod
    def _clean_meet_title(title: str) -> str:
        """Убирает служебный префикс «Meet» из заголовка вкладки.

        "Meet – Weekly Sync" → "Weekly Sync", "Meet – abc-defg-hij" → "abc-defg-hij".

        ВАЖНО: Google Meet разделяет префикс НЕРАЗРЫВНЫМ пробелом (U+00A0),
        а не обычным: заголовок = "Meet\\u00a0– Название". Плюс тире может быть
        любым (– — -). Поэтому матчим регэкспом по классу пробелов+тире, а не
        по фиксированной строке.
        """
        t = (title or "").strip()
        # ^Meet, затем любые пробелы (вкл. NBSP U+00A0), тире (–/—/-), снова пробелы
        t = re.sub(r"^Meet[\s ]*[–—-][\s ]*", "", t)
        return t.strip()

    def _handle_meet_started(self, msg: dict) -> None:
        tab_id = msg.get("tab_id")
        title = self._clean_meet_title(msg.get("title", "")) or "Google Meet"
        self._latest_tabs = msg.get("tabs", [])

        if tab_id in self._skip_tab_ids:
            return

        if self._capture and self._capture.is_recording:
            return  # уже пишем

        def show():
            def skip():
                self._skip_tab_ids.add(tab_id)
                # Запись уже идёт — останавливаем и удаляем сессию целиком.
                # Guard по вкладке: если эта запись уже закончилась и началась
                # другая, чужую сессию не трогаем.
                if self._current_tab_id == tab_id:
                    self._discard_current_session()

            notifications.recording_started(title, on_skip=skip)

            # Начинаем запись (уведомление уже показано — пользователь может нажать "не записывать")
            self._start_session(title=title, source="meet")
            # Запоминаем вкладку: на момент старта заголовок обычно ещё «Meet» —
            # настоящее название приедет следом сообщением meet_title.
            self._current_tab_id = tab_id

        self._schedule(show)

    def _handle_meet_ended(self, msg: dict) -> None:
        tab_id = msg.get("tab_id")
        self._skip_tab_ids.discard(tab_id)
        if self._pending_start is not None and tab_id != self._current_tab_id:
            # Поздний meet_ended прежней встречи, пока новая ждёт старта, —
            # отложенную запись новой встречи он отменять не должен.
            log.info("meet_ended for tab %s ignored: pending start for tab %s",
                     tab_id, self._current_tab_id)
            return
        self._current_tab_id = None
        self._schedule(self._stop_and_offer_processing)

    def _handle_meet_title(self, msg: dict) -> None:
        """Meet выставляет настоящее название вкладки уже после старта записи —
        обновляем название активной сессии вдогонку."""
        tab_id = msg.get("tab_id")
        title = self._clean_meet_title(msg.get("title", ""))
        if not title or title in ("Meet", "Google Meet"):
            return
        pending = self._pending_start  # снимок: главный поток может обнулить его в done()
        if tab_id == self._current_tab_id and pending is not None:
            pending["title"] = title  # захват ещё ждёт остановки прежнего
            return
        if tab_id != self._current_tab_id or self._current_session_id is None:
            return
        if not (self._capture and self._capture.is_recording):
            return
        if title == self._current_title:
            return

        session_id = self._current_session_id
        log.info("meet title update: %r -> %r (session %d)",
                 self._current_title, title, session_id)
        self._current_title = title
        with get_conn() as conn:
            conn.execute(
                "UPDATE sessions SET title=? WHERE id=?",
                (title, session_id),
            )
        self._schedule(lambda: self._tray.set_recording(True, title))

    def _handle_tabs(self, msg: dict) -> None:
        self._latest_tabs = msg.get("tabs", [])

    # ── Ручной запуск ─────────────────────────────────────────────────────────

    def _on_start_manual(self) -> None:
        def show():
            result = dialogs.ask_meeting_info(self._root)
            if result:
                self._start_session(
                    title=result["title"],
                    agenda=result["agenda"],
                    source="manual",
                    device_index=None,
                )
        self._schedule(show)

    def _on_stop_manual(self) -> None:
        log.info("_on_stop_manual called")
        self._schedule(self._stop_and_offer_processing)

    def _heartbeat(self) -> None:
        """Отметка «главный поток жив» + проверка фоновых потоков.

        В простое приложение не писало в лог ничего, поэтому по логу нельзя было
        отличить «умерло сразу после встречи» от «умерло ночью», а смерть потока
        pystray (иконка исчезла при живом процессе) выглядела как падение.
        Одна строка раз в HEARTBEAT_INTERVAL_MS различает эти случаи.
        """
        try:
            tray_alive = self._tray.is_alive()
            log.info(
                "heartbeat  recording=%s  tray_thread=%s  bridge_thread=%s",
                bool(self._capture and self._capture.is_recording),
                "alive" if tray_alive else "DEAD",
                "alive" if (self._bridge_thread and self._bridge_thread.is_alive())
                else "DEAD",
            )
            if not tray_alive:
                self._tray.restart()
        except Exception:
            log.error("heartbeat error", exc_info=True)
        self._schedule(self._heartbeat, HEARTBEAT_INTERVAL_MS)

    def _on_session_ending(self) -> None:
        """Windows спросил, можно ли завершить сеанс: logoff, выключение, перезагрузка.

        Без этой записи такой конец не оставлял следа: консольный обработчик на
        logoff и shutdown не вызывается (см. _on_console_ctrl), atexit не
        срабатывает. Три перезагрузки осени 2026 выглядели в логе как «убит извне».
        Это запрос, а не само завершение — сеанс ещё могут отменить, поэтому
        здесь только запись. Завершили или нет, видно по heartbeat после неё.
        """
        log.warning("=== Windows завершает сеанс (WM_QUERYENDSESSION) pid=%s ===",
                    os.getpid())

    def _schedule(self, fn, delay_ms: int = 0) -> None:
        """Thread-safe планировщик для tkinter-операций с опциональной задержкой.

        На Mac: всё идёт через _mac_queue, который дренируется main loop'ом.
        root.after() небезопасен — Tk регистрирует _runBackgroundLoop, который
        может выстрелить во время NSMenuTrackingSession и сломать GIL state.
        Для delay_ms>0 используем threading.Timer → put в очередь.
        На Windows: root.after(delay_ms, fn) — стандартный путь.
        """
        if config.IS_MAC:
            if delay_ms > 0:
                t = threading.Timer(delay_ms / 1000.0, lambda: self._mac_queue.put(fn))
                t.daemon = True
                t.start()
            else:
                self._mac_queue.put(fn)
        else:
            self._root.after(delay_ms, fn)

    # ── Сессия ────────────────────────────────────────────────────────────────

    def _start_session(
        self,
        title: str,
        agenda: str = "",
        source: str = "meet",
        device_index: Optional[int] = None,
    ) -> None:
        if self._capture and self._capture.is_recording:
            return
        if self._quitting:
            log.info("start_session %r ignored: app is quitting", title)
            return
        if self._stopping:
            if self._pending_start is not None:
                log.warning("pending start %r replaced by %r",
                            self._pending_start["title"], title)
            log.info("start_session %r deferred: previous capture still stopping", title)
            self._pending_start = dict(title=title, agenda=agenda, source=source,
                                       device_index=device_index)
            return

        now = datetime.now(timezone.utc).isoformat()
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO sessions (title, agenda, started_at, source) VALUES (?,?,?,?)",
                (title or "Встреча", agenda, now, source),
            )
            self._current_session_id = cur.lastrowid

        self._current_title = title or "Встреча"
        session_dir = config.RECORDINGS_DIR / f"session_{self._current_session_id}"

        self._capture = AudioCapture(session_dir=session_dir)
        self._capture.on_error = lambda e: log.error("capture error: %s", e, exc_info=e)
        self._capture.on_audio_frame = self._spectrum.push_frame
        # Формат спектру сообщает сам поток захвата. Раньше его читали отсюда через
        # 300 мс после старта: не успел захват открыть PortAudio — спектр получал
        # 0 каналов, молчал всю запись, а его буфер рос без предела и копировался
        # в потоке захвата на каждом кадре.
        self._capture.on_format = self._spectrum.set_format
        self._capture.on_drift_warning = lambda d: notifications.mic_drift_warning(d)
        self._capture.on_mic_problem = notifications.mic_problem
        self._capture.on_loopback_problem = notifications.loopback_problem
        self._capture.on_quality_low = lambda idx, score: notifications.quality_low()
        self._capture.start(device_index=device_index)

        self._spectrum.show()
        self._tray.set_recording(True, self._current_title)

    def _stop_and_offer_processing(self) -> None:
        log.info("_stop_and_offer_processing called")
        if not self._capture or not self._capture.is_recording:
            if self._pending_start is not None:
                # Встреча закончилась раньше, чем успел стартовать отложенный захват.
                log.info("pending start %r cancelled", self._pending_start["title"])
                self._pending_start = None
            log.info("no capture active, returning")
            return

        session_id = self._current_session_id
        title = self._current_title
        self._current_session_id = None
        self._current_title = ""
        self._stop_capture_async(lambda: self._after_capture_stopped(session_id, title))

    def _stop_capture_async(self, then) -> None:
        """Останавливает захват в фоновом потоке, затем then() в главном.

        AudioCapture.stop() блокирует до ~15 с (join потока захвата и lb-reader).
        В главном потоке это замораживало Tk — остановку не было видно. Теперь
        спектр на это время показывает этап и таймер (SpectrumWidget.begin_stopping).
        """
        capture = self._capture

        def worker():
            ok = False
            t0 = time.monotonic()
            try:
                ok = capture.stop()
            except Exception:
                log.error("capture stop failed", exc_info=True)
            log.info("capture stopped in %.1fs (clean=%s)", time.monotonic() - t0, ok)

            def done():
                self._stopping = False
                self._stop_thread = None
                self._spectrum.end_stopping(ok)
                then()
                pending, self._pending_start = self._pending_start, None
                if pending is not None:
                    log.info("starting deferred session %r", pending["title"])
                    self._start_session(**pending)
            self._schedule(done)

        # Поток — до обнуления _capture: _on_quit (поток трея) не должен застать
        # момент, когда записи уже нет, а потока остановки ещё нет.
        self._stop_thread = threading.Thread(target=worker, daemon=True, name="capture-stop")
        self._stop_thread.start()
        self._stopping = True
        log.info("stopping capture...")
        self._capture = None
        self._current_tab_id = None
        self._spectrum.begin_stopping(lambda: capture.stop_stage)
        self._tray.set_recording(False)

    def _after_capture_stopped(self, session_id: Optional[int], title: str) -> None:
        if session_id is None:
            return

        now = datetime.now(timezone.utc).isoformat()
        with get_conn() as conn:
            conn.execute("UPDATE sessions SET ended_at=? WHERE id=?", (now, session_id))

        self._refresh_tray_jobs()

        # Создаём задание сразу (pending), берём его id
        self._create_job(session_id)
        self._refresh_tray_jobs()
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM jobs WHERE session_id=?", (session_id,)
            ).fetchone()
        job_id = row["id"] if row else None

        def process():
            if job_id is not None:
                self._on_process_job(job_id)

        def later():
            pass  # задание видно в трее, запустить можно оттуда

        notifications.process_now(title, on_process=process, on_later=later)

    def _discard_current_session(self) -> None:
        """Останавливает запись и удаляет сессию без следов (БД + аудио).

        Путь «Не записывать эту встречу»: задание ещё не создано (jobs
        появляются только в _stop_and_offer_processing), так что достаточно
        убрать строку sessions и папку с чанками.
        """
        if not self._capture or not self._capture.is_recording:
            if self._pending_start is not None:
                log.info("pending start %r discarded (skip recording)",
                         self._pending_start["title"])
                self._pending_start = None
            return

        log.info("discarding current session (skip recording)")
        session_id = self._current_session_id
        self._current_session_id = None
        self._current_title = ""
        self._stop_capture_async(lambda: self._after_capture_discarded(session_id))

    def _after_capture_discarded(self, session_id: Optional[int]) -> None:
        if session_id is None:
            return

        with get_conn() as conn:
            conn.execute("DELETE FROM jobs WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM speakers WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))

        session_dir = config.RECORDINGS_DIR / f"session_{session_id}"
        shutil.rmtree(session_dir, ignore_errors=True)

        log.info("session %d discarded: db rows and %s removed", session_id, session_dir)
        self._refresh_tray_jobs()

    def _create_job(self, session_id: int) -> None:
        with get_conn() as conn:
            existing = conn.execute(
                "SELECT id FROM jobs WHERE session_id=?", (session_id,)
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO jobs (session_id, status) VALUES (?,?)",
                    (session_id, "pending"),
                )

    # ── Задания ───────────────────────────────────────────────────────────────

    def _make_ask_claude(self) -> "Callable":
        """Возвращает callback, который открывает окно этапа и ждёт его закрытия."""
        import queue as _queue
        from app.ui.dialogs import ClaudeManualDialog

        def ask_claude(stage: str, prompt_path, chat_prompt: str = "", output_path=None):
            result_q = _queue.Queue()

            def show():
                try:
                    ClaudeManualDialog(
                        self._root, stage, prompt_path, self._agents, result_q,
                        chat_prompt=chat_prompt, output_path=output_path,
                    )
                except Exception as e:
                    log.error("окно этапа «%s» не открылось", stage, exc_info=True)
                    result_q.put(e)

            self._schedule(show)
            # Без предела: пока окно открыто, его ответ нужен. С пределом обработка
            # падала, а окно оставалось, и нажатия в нём уже ни на что не влияли.
            result = result_q.get()
            if isinstance(result, Exception):
                raise RuntimeError(f"Окно этапа не открылось: {result}") from result
            return result

        return ask_claude

    def _on_process_job(self, job_id: int) -> None:
        """Запускает пайплайн транскрипции в фоновом потоке."""
        import threading
        from app.processing.pipeline import run_transcription, PipelineCancelledError
        from app.processing.worker_control import ProcessControl

        with get_conn() as conn:
            row = conn.execute(
                "SELECT s.title FROM jobs j JOIN sessions s ON s.id=j.session_id WHERE j.id=?",
                (job_id,),
            ).fetchone()
        title = row["title"] if row else "Встреча"

        control = ProcessControl()
        # Статус в БД не годится: на анализе и follow-up он остаётся transcribed/analyzed.
        with self._pipeline_lock:
            busy = job_id in self._pipeline_controls.values()
            if not busy:
                self._pipeline_controls[control] = job_id
        if busy:
            log.warning("job %d уже обрабатывается, второй запуск отклонён", job_id)
            self._schedule(lambda: dialogs.show_info(
                self._root, "for_meets", f"«{title}» уже обрабатывается."))
            return
        modal = ProcessingStatusWindow(self._root, title, schedule_fn=self._schedule,
                                       control=control)
        modal.show()
        ask_claude = self._make_ask_claude()

        def run():
            try:
                path = run_transcription(job_id, on_progress=modal.update,
                                         ask_claude=ask_claude, control=control)
                log.info("job %d done → %s", job_id, path)
            except PipelineCancelledError:
                log.info("job %d cancelled by user", job_id)
            except Exception as e:
                log.error("job %d error: %s", job_id, e, exc_info=True)
                modal.update("error", str(e)[:60])
            finally:
                self._pipeline_controls.pop(control, None)
                modal.close()
                self._schedule(self._refresh_tray_jobs)

        threading.Thread(target=run, daemon=True, name=f"pipeline-{job_id}").start()

    def _on_edit_job(self, job_id: int) -> None:
        """Открывает диалог редактирования названия/агенды совещания."""
        def show():
            with get_conn() as conn:
                row = conn.execute(
                    """SELECT s.id, s.title, s.agenda, s.started_at
                       FROM jobs j JOIN sessions s ON s.id = j.session_id
                       WHERE j.id=?""",
                    (job_id,),
                ).fetchone()
            if not row:
                return
            session_id = row["id"]
            old_title = row["title"] or ""
            old_agenda = row["agenda"] or ""
            started_at = row["started_at"]

            from app.ui.dialogs import ask_edit_meeting_info
            result = ask_edit_meeting_info(
                self._root,
                title=old_title,
                agenda=old_agenda,
            )
            if result is None:
                return

            new_title = result["title"]
            new_agenda = result["agenda"]

            # Переименовываем файлы если изменилось название
            if new_title != old_title and new_title:
                new_paths = rename_session_docs(session_id, old_title, new_title, started_at)
                update_job_paths(session_id, new_paths)

            update_session(session_id, new_title or old_title, new_agenda)
            self._refresh_tray_jobs()

        self._schedule(show)

    def _delete_job_files(self, conn, job_id: int) -> None:
        """Удаляет файлы задания с диска и записи из БД (job + session)."""
        import shutil
        from app.storage.file_manager import get_doc_paths

        row = conn.execute(
            """SELECT j.session_id, j.transcription_path, j.analysis_path, j.followup_path,
                      s.title, s.started_at
               FROM jobs j JOIN sessions s ON s.id = j.session_id
               WHERE j.id=?""",
            (job_id,),
        ).fetchone()
        if not row:
            return

        # Удаляем документы из jobs-таблицы
        for col in ("transcription_path", "analysis_path", "followup_path"):
            p = row[col]
            if p:
                try:
                    Path(p).unlink(missing_ok=True)
                except OSError:
                    pass

        # Удаляем промпт-файлы (их нет в jobs, выводим из get_doc_paths)
        for key in ("analysis_prompt", "followup_prompt"):
            p = get_doc_paths(row["title"], row["started_at"]).get(key)
            if p:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

        # Удаляем папку с аудиочанками
        session_dir = config.RECORDINGS_DIR / f"session_{row['session_id']}"
        if session_dir.exists():
            try:
                shutil.rmtree(session_dir)
            except OSError:
                pass

        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        conn.execute("DELETE FROM sessions WHERE id=?", (row["session_id"],))

    def _on_delete_job(self, job_id: int) -> None:
        """Удаляет необработанное задание и все его файлы — после подтверждения."""
        def show():
            with get_conn() as conn:
                row = conn.execute(
                    """SELECT s.title FROM jobs j JOIN sessions s ON s.id = j.session_id
                       WHERE j.id=?""",
                    (job_id,),
                ).fetchone()
            if not row:
                return
            title = row["title"] or f"задание {job_id}"
            if not dialogs.ask_confirm(
                self._root,
                "Удалить совещание",
                f'Удалить совещание "{title}"?\n'
                "Аудио, транскрипция и документы будут удалены безвозвратно.",
            ):
                log_action("tray_delete_job_cancel", job_id=job_id)
                return
            log_action("tray_delete_job_confirm", job_id=job_id, title=title)
            with get_conn() as conn:
                # Пока висел вопрос, задание могли запустить в обработку —
                # удалять папку из-под работающего worker'а нельзя.
                if self._still_deletable(conn, [job_id]):
                    self._delete_job_files(conn, job_id)
            self._refresh_tray_jobs()

        self._schedule(show)

    def _on_delete_all_pending(self) -> None:
        """Удаляет все необработанные задания и их файлы — после подтверждения."""
        def show():
            with get_conn() as conn:
                job_ids = [
                    r["id"] for r in conn.execute(
                        "SELECT id FROM jobs WHERE status IN ('pending', 'transcribed', 'analyzed')"
                        " AND dismissed = 0"
                    ).fetchall()
                ]
            if not job_ids:
                return
            if not dialogs.ask_confirm(
                self._root,
                "Удалить все необработанные",
                f"Удалить все необработанные совещания ({len(job_ids)} шт.)?\n"
                "Аудио, транскрипции и документы будут удалены безвозвратно.",
            ):
                log_action("tray_delete_all_pending_cancel", count=len(job_ids))
                return
            log_action("tray_delete_all_pending_confirm", count=len(job_ids))
            with get_conn() as conn:
                for job_id in self._still_deletable(conn, job_ids):
                    self._delete_job_files(conn, job_id)
            self._refresh_tray_jobs()

        self._schedule(show)

    def _still_deletable(self, conn, job_ids: list[int]) -> list[int]:
        """Те из job_ids, что всё ещё не в обработке; остальные — в лог.

        Статуса мало: на этапах анализа и follow-up он остаётся
        transcribed/analyzed, поэтому отсекаем и задания с живым пайплайном.
        """
        running = set(self._pipeline_controls.values())
        marks = ",".join("?" * len(job_ids))
        alive = [
            r["id"] for r in conn.execute(
                f"SELECT id FROM jobs WHERE id IN ({marks})"
                " AND status IN ('pending', 'transcribed', 'analyzed')",
                job_ids,
            ).fetchall()
            if r["id"] not in running
        ]
        skipped = sorted(set(job_ids) - set(alive))
        if skipped:
            log.warning("удаление пропущено, задания ушли в обработку или исчезли: %s", skipped)
        return alive

    def _on_dismiss_job(self, job_id: int) -> None:
        """Скрывает задание из «Необработанных» — устанавливает dismissed=1."""
        from app.storage.meetings_repo import set_dismissed
        set_dismissed(job_id, True)
        log.info("dismissed job %d", job_id)
        self._refresh_tray_jobs()

    def _on_open_meetings_window(self) -> None:
        from app.ui.meetings_window import MeetingsWindow
        self._schedule(lambda: MeetingsWindow(
            self._root,
            on_data_changed=self._refresh_tray_jobs,
        ))

    def _refresh_tray_jobs(self) -> None:
        with get_conn() as conn:
            pending_rows = conn.execute("""
                SELECT j.id, j.status, j.transcription_path, j.analysis_path,
                       s.title, s.started_at
                FROM jobs j JOIN sessions s ON s.id = j.session_id
                WHERE j.status IN ('pending', 'transcribed', 'analyzed') AND j.dismissed = 0
                ORDER BY j.created_at DESC
            """).fetchall()

            done_rows = conn.execute("""
                SELECT j.id, j.status, j.session_id, j.transcription_path, j.analysis_path, j.followup_path,
                       s.title, s.started_at
                FROM jobs j JOIN sessions s ON s.id = j.session_id
                WHERE j.status = 'done' OR j.dismissed = 1
                ORDER BY j.updated_at DESC
                LIMIT 20
            """).fetchall()

        pending_to_dict = lambda r: {
            "id": r["id"],
            "status": r["status"],
            "title": r["title"],
            "started_at": r["started_at"],
            "transcription_path": r["transcription_path"],
            "analysis_path": r["analysis_path"],
        }
        done_to_dict = lambda r: {
            "id": r["id"],
            "status": r["status"],
            "title": r["title"],
            "started_at": r["started_at"],
            "session_id": r["session_id"],
            "transcription_path": r["transcription_path"],
            "analysis_path": r["analysis_path"],
            "followup_path": r["followup_path"],
        }
        self._tray.set_jobs(
            pending=[pending_to_dict(r) for r in pending_rows],
            done=[done_to_dict(r) for r in done_rows],
        )

    # ── Выход ─────────────────────────────────────────────────────────────────

    def _on_tk_error(self, exc_type, exc_val, exc_tb) -> None:
        log.critical("Tkinter callback error:\n%s",
                     "".join(traceback.format_exception(exc_type, exc_val, exc_tb)))

    def _on_quit(self) -> None:
        # Иначе done() фоновой остановки запустит отложенную запись уже после
        # проверки ниже, и её потоки умрут на выходе посреди read()/terminate().
        self._quitting = True
        self._pending_start = None
        for control in list(self._pipeline_controls):
            log.info("quit: stopping pipeline worker")
            control.stop()
        self._agents.stop_all()
        stop_thread = self._stop_thread
        if stop_thread is not None:
            # Фоновая остановка ещё разрушает стримы: daemon-поток, убитый на выходе
            # посреди close()/pa.terminate(), — тот самый краш, от которого защищались.
            log.info("quit: waiting for capture-stop thread")
            stop_thread.join(timeout=20)
        elif self._capture and self._capture.is_recording:
            self._capture.stop()
        self._running = False
        self._schedule(self._root.quit)


def main() -> None:
    # SystemExit и KeyboardInterrupt — это BaseException: до этой правки они
    # проходили мимо except Exception и гасили процесс без единой записи.
    try:
        App().run()
    except SystemExit as exc:
        log.critical("exit via SystemExit code=%s", exc.code)
        raise
    except KeyboardInterrupt:
        log.critical("exit via KeyboardInterrupt")
        raise
    except Exception:
        log.critical("Unhandled exception:\n%s", traceback.format_exc())
        raise
    finally:
        # Штатный возврат mainloop() (например root.quit()) раньше не оставлял
        # следа — процесс просто исчезал с кодом 0.
        log.warning("=== run() returned, main() exiting ===")


if __name__ == "__main__":
    main()
