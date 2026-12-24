"""Подставной worker оценки качества: ведёт себя так, как велит argv[1].

echo  — оценка берётся из имени файла: «0.30.wav» → 0.30, «bad.wav» → FAIL
stuck — запущен, но stdin не читает и ничего не отвечает
die   — пишет строку и сразу выходит с кодом 3
"""
import sys
import time
from pathlib import Path

mode = sys.argv[1]

if mode == "die":
    print("не смог загрузить модель")
    sys.exit(3)

if mode == "stuck":
    time.sleep(60)
    sys.exit()

print("READY", flush=True)
for line in sys.stdin:
    idx, _, path = line.rstrip("\n").partition("\t")
    try:
        print(f"SCORE\t{idx}\t{float(Path(path).stem):.4f}", flush=True)
    except ValueError:
        print(f"FAIL\t{idx}", flush=True)
