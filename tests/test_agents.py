"""Модуль запуска агентов снаружи: результат, документ, запомненный выбор, процессы."""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.processing import agents  # noqa: E402
from app.processing.agents import AgentRunner, Choice  # noqa: E402

CLAUDE = Choice("claude", "opus")
PI = Choice("pi", "zai/glm-5.4")
FAKE = Path(__file__).with_name("fake_agent.py")


def alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: ещё работает
    finally:
        kernel32.CloseHandle(handle)


class Env:
    """Приложение с подставным агентом: всё лежит во временной папке."""

    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.tmp = tmp
        self.monkeypatch = monkeypatch
        if sys.platform == "win32":
            self.cli = tmp / "fake.cmd"  # настоящий pi на Windows тоже .cmd
            self.cli.write_text(f'@"{sys.executable}" "{FAKE}" %*\r\n')
        else:
            self.cli = tmp / "fake"
            self.cli.write_text(f'#!/bin/sh\n"{sys.executable}" "{FAKE}" "$@"\n')
            self.cli.chmod(0o755)
        self.document = tmp / "2026-12-23_Встреча_analysis.md"
        self.prompt = tmp / "prompt.md"
        self.prompt.write_text(f"Проанализируй встречу\n{self.document}", encoding="utf-8")
        self.settings = tmp / "settings.json"
        self.choices = tmp / "choice.json"
        monkeypatch.setenv("FAKE_LOG", str(tmp / "log.json"))
        monkeypatch.setenv("FAKE_PIDS", str(tmp / "pids"))
        self.runner = self.new_runner()

    def new_runner(self, claude=True, pi=True) -> AgentRunner:
        return AgentRunner(
            choice_path=self.choices,
            find_claude=lambda: str(self.cli) if claude else None,
            find_pi=lambda: str(self.cli) if pi else None,
            pi_settings_path=lambda: self.settings,
        )

    def start(self, mode: str, choice: Choice = CLAUDE, timeout: float = 30):
        self.monkeypatch.setenv("FAKE_AGENT", mode)
        return self.runner.start("анализ", choice, self.prompt, self.document, timeout)

    def start_hanging(self, choice: Choice = CLAUDE, timeout: float = 30):
        """Запуск в фоне; возвращается, когда агент начал документ и завёл потомка."""
        run = self.start("hang", choice, timeout)
        results = []
        thread = threading.Thread(target=lambda: results.append(run.execute()))
        thread.start()
        pids = self.tmp / "pids"
        deadline = time.monotonic() + 20
        while not (pids.exists() and len(pids.read_text().split()) == 2):
            assert time.monotonic() < deadline, "подставной агент не запустился"
            time.sleep(0.05)

        def finish():
            thread.join(20)
            assert not thread.is_alive()
            return results[0]
        return run, finish

    def assert_no_processes(self) -> None:
        pids = [int(p) for p in (self.tmp / "pids").read_text().split()]
        deadline = time.monotonic() + 3
        while any(alive(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert [p for p in pids if alive(p)] == []

    def pi_models(self, settings) -> agents.AgentModels:
        text = settings if isinstance(settings, str) else json.dumps(settings)
        self.settings.write_text(text, encoding="utf-8")
        return self.runner.catalog()["pi"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


# ── Список моделей ────────────────────────────────────────────────────────────

def test_pi_models_keep_order_and_skip_patterns(env):
    section = env.pi_models({"enabledModels": [
        "zai/glm-5.4", "openrouter/deepseek/flash", "ollama/*", "sonnet", "zai/glm-5.4:high", 5]})
    assert section.models == ("zai/glm-5.4", "openrouter/deepseek/flash")
    assert section.problem == ""


def test_pi_model_label_is_like_in_pi():
    assert Choice("pi", "openrouter/deepseek/flash").label == "pi · deepseek/flash [openrouter]"
    assert CLAUDE.label == "Claude · opus"


@pytest.mark.parametrize("settings, problem", [
    ({}, "в pi нет списка моделей"),
    ({"enabledModels": []}, "в pi нет списка моделей"),
    ({"enabledModels": ["ollama/*"]}, "в pi нет списка моделей"),
    ("{не json", "настройки pi не читаются"),
    ("[]", "настройки pi не читаются"),
    ({"enabledModels": "zai/glm-5.4"}, "настройки pi не читаются"),
])
def test_pi_without_usable_models(env, settings, problem):
    assert env.pi_models(settings) == agents.AgentModels(problem=problem)


def test_missing_agents_are_reported(env):
    catalog = env.new_runner(claude=False, pi=False).catalog()
    assert catalog["claude"].problem == "Claude не найден"
    assert catalog["pi"].problem == "pi не найден"
    assert AgentRunner.unavailable(CLAUDE, catalog) == "Claude не найден"
    assert AgentRunner.unavailable(PI, catalog) == "pi не найден"


def test_vanished_model_is_unavailable(env):
    env.pi_models({"enabledModels": ["zai/glm-6"]})
    catalog = env.runner.catalog()
    assert "glm-5.4 [zai]" in AgentRunner.unavailable(PI, catalog)
    assert AgentRunner.unavailable(CLAUDE, catalog) == ""


# ── Запомненный выбор ─────────────────────────────────────────────────────────

def test_first_run_is_claude_opus(env):
    assert env.runner.load_choice("анализ") == CLAUDE


def test_choice_is_remembered_per_stage(env):
    other_window = env.new_runner()
    env.runner.save_choice("анализ", PI)
    other_window.save_choice("follow-up", Choice("claude", "sonnet"))
    restarted = env.new_runner()
    assert restarted.load_choice("анализ") == PI
    assert restarted.load_choice("follow-up") == Choice("claude", "sonnet")


@pytest.mark.parametrize("content", [
    "{не json", "[]", '{"analysis": 5}', '{"analysis": {"agent": "gpt", "model": "x"}}',
    '{"analysis": {"agent": "pi"}}', '{"analysis": {"agent": [], "model": "x"}}'])
def test_broken_choice_file_is_like_first_run(env, content):
    env.choices.write_text(content, encoding="utf-8")
    assert env.runner.load_choice("анализ") == CLAUDE
    env.runner.save_choice("анализ", PI)
    assert env.runner.load_choice("анализ") == PI


# ── Результат запуска ─────────────────────────────────────────────────────────

def test_document_written(env):
    assert env.start("write").execute() == agents.Result(agents.OK)
    assert env.document.read_text(encoding="utf-8") == "готовый документ"


@pytest.mark.parametrize("choice, expected", [
    (CLAUDE, ["--model opus", "--effort high", "--allowedTools Write Edit"]),
    (PI, ["--model zai/glm-5.4", "--thinking high", "--tools read,write", "--no-extensions"]),
])
def test_agent_gets_prompt_model_and_rights(env, choice, expected):
    assert env.start("write", choice).execute().status == agents.OK
    call = json.loads((env.tmp / "log.json").read_text(encoding="utf-8"))
    assert call["prompt"].encode("utf-8") == env.prompt.read_bytes()
    args = " ".join(call["args"])
    for part in expected:
        assert part in args


@pytest.mark.parametrize("shell", ["cmd", "bash"])
def test_copied_command_works_in_terminal(env, shell):
    """Команду вставляют и в cmd («Открыть CMD»), и в Git Bash; в путях кириллица и пробелы."""
    if shell == "cmd" and sys.platform != "win32":
        pytest.skip("cmd есть только на Windows")
    env.monkeypatch.setenv("FAKE_AGENT", "write")
    prompt = env.prompt.rename(env.tmp / "2026-12-23_Моя встреча_prompt.md")
    command = env.runner.shell_command(CLAUDE, prompt)
    if shell == "cmd":
        script = env.tmp / "run.cmd"
        script.write_bytes(f"@chcp 65001 >nul\r\n{command}\r\n".encode("utf-8"))
        subprocess.run(["cmd", "/c", str(script)], check=True, timeout=20)
    else:
        bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
        if sys.platform == "win32" and not Path(bash).exists():
            pytest.skip("нет Git Bash")
        subprocess.run([bash, "-c", command], check=True, timeout=20)
    assert env.document.exists()


def test_no_document_is_error_with_agent_answer(env):
    result = env.start("silent").execute()
    assert result.status == agents.NO_DOCUMENT
    assert "Документ не записан" in result.error
    assert "Я всё сделал, честно" in result.error


def test_empty_document_is_error_and_removed(env):
    assert env.start("empty").execute().status == agents.NO_DOCUMENT
    assert not env.document.exists()


def test_failure_shows_reason_and_removes_unfinished(env):
    result = env.start("fail", PI).execute()
    assert result.status == agents.ERROR
    assert result.error == "модель не ответила"
    assert not env.document.exists()


def test_failure_keeps_document_that_was_there_before(env):
    env.document.write_text("сделан вручную", encoding="utf-8")
    assert env.start("fail").execute().status == agents.ERROR
    assert env.document.exists()


def test_process_did_not_start(env):
    env.cli.unlink()
    result = env.start("write").execute()
    assert result.status == agents.ERROR
    assert "Не удалось запустить" in result.error


def test_model_unknown_to_pi_is_not_started(env):
    result = env.start("write", Choice("pi", "zai/glm-5")).execute()
    assert result.status == agents.ERROR
    assert "glm-5 [zai]" in result.error
    assert not (env.tmp / "log.json").exists()


# ── Остановка ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("choice", [CLAUDE, PI])
def test_stop_kills_tree_and_removes_unfinished(env, choice):
    run, finish = env.start_hanging(choice)
    run.stop()
    assert finish() == agents.Result(agents.STOPPED)
    env.assert_no_processes()
    assert not env.document.exists()


def test_timeout_kills_tree_and_removes_unfinished(env):
    _, finish = env.start_hanging(timeout=4)
    result = finish()
    assert result.status == agents.TIMEOUT
    assert result.error
    env.assert_no_processes()
    assert not env.document.exists()


def test_stop_keeps_ready_document(env):
    run, finish = env.start_hanging()
    run.stop(keep_document=True)
    assert finish().status == agents.STOPPED
    env.assert_no_processes()
    assert env.document.exists()


def test_exit_does_not_drop_accepted_document(env):
    run, finish = env.start_hanging()
    run.stop(keep_document=True)  # «Этап выполнен»
    env.runner.stop_all()         # и сразу выход из приложения
    finish()
    assert env.document.exists()


def test_stop_before_process_appeared(env):
    run = env.start("write")
    run.stop()
    assert run.execute().status == agents.STOPPED
    assert not (env.tmp / "log.json").exists()


def test_exit_stops_agents_and_refuses_new_ones(env):
    _, finish = env.start_hanging()
    env.runner.stop_all()
    env.assert_no_processes()
    assert not env.document.exists()
    assert finish().status == agents.STOPPED
    assert env.start("write").execute().status == agents.STOPPED
