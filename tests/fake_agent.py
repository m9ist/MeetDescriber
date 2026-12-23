"""Подставной агент для тестов: ведёт себя так, как велит FAKE_AGENT.

Путь к документу берёт из последней строки промпта — как настоящие агенты.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

if "--list-models" in sys.argv:
    print("provider  model  context")
    print("zai  glm-5.4  1M")
    print("openrouter  deepseek/flash  1M")
    sys.exit()

mode = os.environ["FAKE_AGENT"]
prompt = sys.stdin.buffer.read().decode("utf-8")
document = Path(prompt.splitlines()[-1])
Path(os.environ["FAKE_LOG"]).write_text(
    json.dumps({"args": sys.argv[1:], "prompt": prompt}), encoding="utf-8")

if mode == "write":
    document.write_text("готовый документ", encoding="utf-8")
elif mode == "empty":
    document.write_text("", encoding="utf-8")
elif mode == "silent":
    print("Я всё сделал, честно")
elif mode == "fail":
    document.write_text("половина", encoding="utf-8")
    print("модель не ответила", file=sys.stderr)
    sys.exit(1)
elif mode == "hang":
    # Документ начат, работа не закончена, рядом живёт дочерний процесс.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    document.write_text("половина", encoding="utf-8")
    Path(os.environ["FAKE_PIDS"]).write_text(f"{os.getpid()} {child.pid}")
    time.sleep(60)
