"""
Worker-процесс оценки качества чанков (subprocess, Windows).

Живёт всю запись. Запускается из app/capture/quality.py.

Вход:  argv[1] = язык; в stdin строки «<idx>\\t<путь к WAV>», по одной на чанк
Выход: в stdout на каждую строку «SCORE\\t<idx>\\t<оценка>» или «FAIL\\t<idx>»;
       первой строкой «READY», когда модель загружена
Логи:  в stderr (родитель сводит его со stdout и пишет в app.log)

Оценка — средняя вероятность слова по whisper-tiny.

Отдельный процесс, а не поток: оценка в процессе приложения мешала потоку
захвата — тот не успевал читать микрофон, и PortAudio терял кадры, до 0.1 с
на 10-секундный чанк (замер 24.12: период чанков 10.02–10.11 с с оценкой в
потоке и 10.00–10.01 с без неё).
"""
import sys

# ctranslate2 тянет torch транзитивно, а здесь он не нужен: только секунды
# старта и сотни мегабайт памяти. Как в transcribe_worker.
sys.modules["torch"] = None  # type: ignore[assignment]

import logging  # noqa: E402
import traceback  # noqa: E402

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)-8s %(message)s",
    stream=sys.stderr,
)


def _score(model, path: str, language: str) -> float:
    segments, _ = model.transcribe(path, language=language, word_timestamps=True)
    probabilities = [w.probability for seg in segments if seg.words for w in seg.words]
    # Слов нет — оценивать нечего; чанк плохим не считаем.
    return sum(probabilities) / len(probabilities) if probabilities else 1.0


def main() -> None:
    language = sys.argv[1]
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")

    from faster_whisper import WhisperModel
    # CPU: tiny-модель быстрая, а видеокарта во время записи может быть занята
    # обработкой прошлой встречи.
    # Сначала из локального кэша: по имени модели faster-whisper на каждом старте
    # сверяется с huggingface.co, а worker стартует на каждую запись.
    try:
        model = WhisperModel("tiny", device="cpu", compute_type="int8",
                             local_files_only=True)
    except Exception:
        logging.warning("whisper-tiny нет в локальном кэше — качаю", exc_info=True)
        model = WhisperModel("tiny", device="cpu", compute_type="int8")
    print("READY", flush=True)

    for line in sys.stdin:
        idx, _, path = line.rstrip("\n").partition("\t")
        if not path:
            continue
        try:
            print(f"SCORE\t{idx}\t{_score(model, path, language):.4f}", flush=True)
        except Exception:
            # Один битый чанк не должен останавливать оценку остальных.
            traceback.print_exc()
            print(f"FAIL\t{idx}", flush=True)


if __name__ == "__main__":
    main()
