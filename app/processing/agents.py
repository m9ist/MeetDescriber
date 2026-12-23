"""
Запуск агентов (Claude, pi) для этапов анализа и follow-up.

Модуль без tkinter: список агентов и моделей, запомненный выбор, запуск с ожиданием
результата, остановка. Окно этапа только показывает состояние.

Запуском владеет один поток — тот, что вызвал Run.execute(). stop() лишь поднимает флаг,
а дерево процессов убивает и недописанный документ удаляет сам execute(): так удаление
всегда идёт после смерти процессов, и гонок между окном и агентом нет.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import config

log = logging.getLogger("app")

TITLES = {"claude": "Claude", "pi": "pi"}
STAGE_KEYS = {"анализ": "analysis", "follow-up": "followup"}
EFFORT = "high"

POLL_SEC = 0.1
ERROR_LIMIT = 300  # знаков ошибки в окне, полностью — в логе

# Модель попадает в командную строку, а pi на Windows — это .cmd: спецсимволы cmd
# здесь не нужны ни одной настоящей модели. Заодно отсекает шаблоны (*) и записи
# с уровнем рассуждений (provider/id:high).
_PI_MODEL_RE = re.compile(r"[\w.+@-]+/[\w.+@/-]+")

# Итог запуска
OK = "ok"
NO_DOCUMENT = "no_document"
ERROR = "error"
TIMEOUT = "timeout"
STOPPED = "stopped"


@dataclass(frozen=True)
class Choice:
    agent: str
    model: str

    @property
    def model_label(self) -> str:
        """Модель pi подписана как в самом pi: «id [provider]»."""
        if self.agent == "pi" and "/" in self.model:
            provider, model_id = self.model.split("/", 1)
            return f"{model_id} [{provider}]"
        return self.model

    @property
    def label(self) -> str:
        return f"{TITLES[self.agent]} · {self.model_label}"


DEFAULT_CHOICE = Choice("claude", config.CLAUDE_MODELS[0])


@dataclass(frozen=True)
class AgentModels:
    """Раздел меню: модели агента либо причина, почему их нет."""
    models: tuple[str, ...] = ()
    problem: str = ""


@dataclass(frozen=True)
class Result:
    status: str
    error: str = ""


class AgentRunner:
    """Один на приложение: знает все идущие запуски и останавливает их на выходе."""

    def __init__(
        self,
        choice_path: Path = config.AGENT_CHOICE_PATH,
        find_claude: Callable[[], Optional[str]] = config._find_claude_cli,
        find_pi: Callable[[], Optional[str]] = config._find_pi_cli,
        pi_settings_path: Callable[[], Path] = config._pi_settings_path,
    ) -> None:
        self._choice_path = choice_path
        self._find = {"claude": find_claude, "pi": find_pi}
        self._pi_settings_path = pi_settings_path
        self._lock = threading.Lock()
        self._runs: set[Run] = set()
        self._closed = False

    # ── Агенты и модели ───────────────────────────────────────────────────────

    def catalog(self) -> dict[str, AgentModels]:
        return {
            "claude": (AgentModels(tuple(config.CLAUDE_MODELS)) if self._find["claude"]()
                       else AgentModels(problem="Claude не найден")),
            "pi": self._pi_models() if self._find["pi"]() else AgentModels(problem="pi не найден"),
        }

    def _pi_models(self) -> AgentModels:
        path = self._pi_settings_path()
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            entries = settings.get("enabledModels") or []
            if not isinstance(entries, list):
                raise TypeError(f"enabledModels: {type(entries).__name__} вместо списка")
        except FileNotFoundError:
            entries = []  # pi стоит, но не настроен — это не ошибка
        except (OSError, ValueError, AttributeError, TypeError):
            log.error("настройки pi не читаются: %s", path, exc_info=True)
            return AgentModels(problem="настройки pi не читаются")
        models = []
        for entry in entries:
            if isinstance(entry, str) and _PI_MODEL_RE.fullmatch(entry):
                models.append(entry)
            else:
                log.info("pi: запись enabledModels пропущена, нужна точная provider/id: %r", entry)
        if not models:
            return AgentModels(problem="в pi нет списка моделей")
        return AgentModels(tuple(dict.fromkeys(models)))

    @staticmethod
    def unavailable(choice: Choice, catalog: dict[str, AgentModels]) -> str:
        """Почему выбор нельзя запустить; пустая строка — можно."""
        section = catalog[choice.agent]
        if section.problem:
            return section.problem
        if choice.model not in section.models:
            return f"Модели {choice.model_label} больше нет в списке. Выбери другую."
        return ""

    # ── Запомненный выбор ─────────────────────────────────────────────────────

    def load_choice(self, stage: str) -> Choice:
        entry = self._read_choices().get(STAGE_KEYS[stage])
        if entry is None:
            return DEFAULT_CHOICE
        try:
            agent, model = entry["agent"], entry["model"]
            if agent not in TITLES or not isinstance(model, str) or not model:
                raise ValueError(f"неизвестный выбор: {entry!r}")
            return Choice(agent, model)
        except (KeyError, TypeError, ValueError):
            log.error("запомненный выбор испорчен: %s", self._choice_path, exc_info=True)
            return DEFAULT_CHOICE

    def save_choice(self, stage: str, choice: Choice) -> None:
        """Меняет только свой этап. Не удалось записать — лог, запуску это не мешает."""
        try:
            with self._lock:
                data = self._read_choices()
                data[STAGE_KEYS[stage]] = {"agent": choice.agent, "model": choice.model}
                self._choice_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._choice_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, self._choice_path)
        except OSError:
            log.error("не удалось запомнить выбор: %s", self._choice_path, exc_info=True)

    def _read_choices(self) -> dict:
        try:
            data = json.loads(self._choice_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"{type(data).__name__} вместо объекта")
            return data
        except FileNotFoundError:
            return {}  # первый запуск
        except (OSError, ValueError):
            log.error("запомненный выбор не читается: %s", self._choice_path, exc_info=True)
            return {}

    # ── Запуск ────────────────────────────────────────────────────────────────

    def command(self, choice: Choice) -> list[str]:
        cli = self._find[choice.agent]()
        if not cli:
            raise FileNotFoundError(f"{TITLES[choice.agent]} не найден")
        if choice.agent == "claude":
            return [cli, "-p", "-", "--model", choice.model, "--effort", EFFORT,
                    "--allowedTools", "Write", "Edit"]
        # Терминала у pi нет: текст встречи не должен приводить к запуску команд.
        # --no-extensions нужен отдельно: --no-mcp не действует на MCP из расширения.
        return [cli, "-p", "--model", choice.model, "--thinking", EFFORT,
                "--tools", "read,write", "--no-session", "--no-extensions", "--no-mcp",
                "--no-skills", "--no-context-files"]

    def shell_command(self, choice: Choice, prompt_path: Path) -> str:
        """Та же команда строкой: работает и в cmd («Открыть CMD»), и в bash.

        Поэтому пути в двойных кавычках: одинарные из shlex.quote cmd не понимает.
        """
        def quoted(path) -> str:
            return '"{}"'.format(str(path).replace("\\", "/"))
        cli, *args = self.command(choice)
        return f"cd {quoted(config.ROOT_DIR)} && {quoted(cli)} {' '.join(args)} < {quoted(prompt_path)}"

    def start(self, stage: str, choice: Choice, prompt_path: Path, output_path: Path,
              timeout: float = config.AGENT_RUN_TIMEOUT_SEC) -> Run:
        """Регистрирует запуск. Сам агент стартует в Run.execute()."""
        run = Run(self, stage, choice, prompt_path, output_path, timeout)
        with self._lock:
            if self._closed:
                run.stop()  # приложение выходит: execute() сразу вернёт STOPPED
            self._runs.add(run)
        return run

    def stop_all(self, timeout: float = 8.0) -> None:
        """На выходе из приложения: останавливает всех и больше никого не запускает."""
        with self._lock:
            self._closed = True
            runs = list(self._runs)
        for run in runs:
            log.info("выход: останавливаю агента %s", run.choice.label)
            run.stop()
        deadline = time.monotonic() + timeout
        for run in runs:
            if not run.wait_done(max(0.0, deadline - time.monotonic())):
                log.error("агент %s не остановился за %.0f с", run.choice.label, timeout)

    def _forget(self, run: Run) -> None:
        with self._lock:
            self._runs.discard(run)


class Run:
    """Один запуск агента. execute() — из фонового потока, stop() — из любого."""

    def __init__(self, runner: AgentRunner, stage: str, choice: Choice,
                 prompt_path: Path, output_path: Path, timeout: float) -> None:
        self.choice = choice
        self._runner = runner
        self._stage = stage
        self._prompt_path = prompt_path
        self._output_path = output_path
        self._timeout = timeout
        self._stop = threading.Event()
        self._done = threading.Event()
        self._keep_document = False

    def stop(self, keep_document: bool = False) -> None:
        """Не блокирует. keep_document — документ готов, хотя агент ещё работает."""
        # Не сбрасывать: после «Этап выполнен» остановить может ещё и выход из приложения.
        self._keep_document = self._keep_document or keep_document
        self._stop.set()

    def wait_done(self, timeout: float) -> bool:
        return self._done.wait(timeout)

    def execute(self) -> Result:
        """Запускает агента и ждёт. Когда возвращается, процессов агента уже нет."""
        t0 = time.monotonic()
        existed = self._output_path.exists()
        try:
            log.info("агент [%s] %s: старт", self._stage, self.choice.label)
            try:
                result = self._execute(t0 + self._timeout)
            except Exception as e:
                log.error("агент [%s] %s: сбой запуска", self._stage, self.choice.label,
                          exc_info=True)
                result = Result(ERROR, _short(f"Не удалось запустить: {e}"))
            if self._stop.is_set() and result.status != STOPPED:
                result = Result(STOPPED)  # успел закончить сам, но остановку уже попросили
            if result.status != OK and not existed and not self._keep_document:
                result = self._remove_unfinished(result)
            log.info("агент [%s] %s: %s за %.0f с", self._stage, self.choice.label,
                     result.status, time.monotonic() - t0)
            return result
        finally:
            self._runner._forget(self)
            self._done.set()

    def _execute(self, deadline: float) -> Result:
        command = self._runner.command(self.choice)
        if self.choice.agent == "pi":
            # Незнакомую модель pi молча заменяет похожей: на zai/glm-5 ответила glm-5.4.
            status, rc, out, err = self._call(
                [command[0], "--list-models", "--no-extensions", "--no-mcp"], None, deadline)
            if status:
                return status
            if rc != 0:
                return self._failed(rc, out, err)
            known = {"/".join(line.split()[:2]) for line in out.splitlines()}
            if self.choice.model not in known:
                log.error("pi не знает модель %s", self.choice.model)
                return Result(ERROR, f"pi не знает модель {self.choice.model_label}. Выбери другую.")

        status, rc, out, err = self._call(command, self._prompt_path, deadline)
        if status:
            return status
        if rc != 0:
            return self._failed(rc, out, err)
        if out:
            log.info("агент [%s] stdout:\n%s", self._stage, out)
        if not self._output_path.exists() or self._output_path.stat().st_size == 0:
            log.error("агент [%s] %s завершился без документа %s\nstderr: %s",
                      self._stage, self.choice.label, self._output_path, err)
            return Result(NO_DOCUMENT, _short(f"Документ не записан. Ответ агента: {out or err or 'пусто'}"))
        return Result(OK)

    def _failed(self, rc: int, out: str, err: str) -> Result:
        log.error("агент [%s] %s rc=%d\nstdout: %s\nstderr: %s",
                  self._stage, self.choice.label, rc, out, err)
        if self.choice.agent == "claude":
            detail = out or err  # claude -p кладёт текст ошибки в stdout
            if "authenticate" in detail.lower() or "oauth" in detail.lower():
                return Result(ERROR, "Claude CLI не авторизован (сессия истекла).\n"
                                     "Выполни вход: claude → /login, затем повтори.")
        else:
            detail = err or out
        return Result(ERROR, _short(detail or f"код завершения {rc}"))

    def _call(self, args: list[str], stdin: Optional[Path],
              deadline: float) -> tuple[Optional[Result], int, str, str]:
        """Процесс до конца, остановки или предела времени.

        Вывод идёт в файлы, а не в pipe: чтение pipe до EOF зависло бы, если внук
        агента пережил его и держит дескриптор.
        """
        if self._stop.is_set():
            return Result(STOPPED), -1, "", ""
        with tempfile.TemporaryDirectory(prefix="for_meets_", ignore_cleanup_errors=True) as tmp:
            out_path, err_path = Path(tmp, "out"), Path(tmp, "err")
            with open(stdin or os.devnull, "rb") as fin, \
                    open(out_path, "wb") as fout, open(err_path, "wb") as ferr:
                proc = subprocess.Popen(
                    args, stdin=fin, stdout=fout, stderr=ferr, cwd=str(config.ROOT_DIR),
                    creationflags=subprocess.CREATE_NO_WINDOW if config.IS_WINDOWS else 0,
                    start_new_session=not config.IS_WINDOWS,
                )
            interrupted = None
            try:
                while proc.poll() is None and interrupted is None:
                    if self._stop.wait(POLL_SEC):
                        interrupted = Result(STOPPED)
                    elif time.monotonic() > deadline:
                        interrupted = Result(
                            TIMEOUT, f"Агент не уложился в {self._timeout / 60:.0f} мин и остановлен.")
            finally:
                if proc.poll() is None:
                    _kill_tree(proc)
            out = out_path.read_text(encoding="utf-8", errors="replace").strip()
            err = err_path.read_text(encoding="utf-8", errors="replace").strip()
        if interrupted is not None and interrupted.status == TIMEOUT:
            log.error("агент [%s] %s: превышено время\nstdout: %s\nstderr: %s",
                      self._stage, self.choice.label, out, err)
        return interrupted, proc.returncode if proc.returncode is not None else -1, out, err

    def _remove_unfinished(self, result: Result) -> Result:
        try:
            self._output_path.unlink()
            log.info("недописанный документ удалён: %s", self._output_path)
        except FileNotFoundError:
            pass  # агент не успел ничего записать
        except OSError:
            log.error("недописанный документ не удалён: %s", self._output_path, exc_info=True)
            note = f"Недописанный документ не удалён: {self._output_path.name}"
            return Result(result.status, f"{result.error}\n{note}".strip())
        return result


def _kill_tree(proc: subprocess.Popen) -> None:
    """Убивает процесс со всеми потомками: pi на Windows — это cmd → node → node."""
    if config.IS_WINDOWS:
        try:
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                               timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            if r.returncode != 0:
                log.warning("taskkill pid=%d rc=%d: %s", proc.pid, r.returncode,
                            r.stderr.decode("cp866", errors="replace").strip())
        except (OSError, subprocess.TimeoutExpired):
            log.error("taskkill pid=%d не сработал, потомки агента могли остаться", proc.pid,
                      exc_info=True)
            proc.kill()
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)  # start_new_session: pid агента = id группы
            except (ProcessLookupError, PermissionError):
                break  # группа пуста; macOS отвечает EPERM, если в ней остались одни зомби
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # не отреагировал на SIGTERM, следующий — SIGKILL
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        log.error("агент pid=%d не завершился после остановки", proc.pid)


def _short(text: str) -> str:
    return text if len(text) <= ERROR_LIMIT else text[:ERROR_LIMIT - 1] + "…"
