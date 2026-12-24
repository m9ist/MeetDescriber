"""Оценка качества чанков в worker-процессе: оценки, остановка, сбои worker'а."""
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.capture import quality  # noqa: E402
from app.capture.quality import QualityScorer  # noqa: E402

FAKE = Path(__file__).with_name("fake_quality_worker.py")


@pytest.fixture
def scorer_factory(monkeypatch):
    """Создаёт QualityScorer с подставным worker'ом и гасит его после теста.

    Процесс worker'а тест получает отсюда, а не из scorer._proc: то поле поток
    чтения обнуляет, как только worker умер.
    """
    made = []
    real_popen = subprocess.Popen

    def make(mode: str):
        started = []

        def popen(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        monkeypatch.setattr(quality.subprocess, "Popen", popen)
        scores: list[tuple[int, float]] = []
        scorer = QualityScorer(lambda idx, score: scores.append((idx, score)),
                               command=[sys.executable, "-u", str(FAKE), mode])
        made.append((scorer, started[0]))
        return scorer, scores, started[0]

    yield make
    for scorer, proc in made:
        proc.kill()         # сначала процесс: вставшая на pipe запись держит замок close()
        scorer.close()


def wait_for(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_scores_come_back_with_their_chunk_numbers(scorer_factory):
    scorer, scores, _ = scorer_factory("echo")

    scorer.submit(0, Path("0.30.wav"))
    scorer.submit(1, Path("0.63.wav"))

    assert wait_for(lambda: len(scores) == 2)
    assert scores == [(0, 0.30), (1, 0.63)]


def test_failed_chunk_does_not_stop_the_next_ones(scorer_factory):
    scorer, scores, _ = scorer_factory("echo")

    scorer.submit(0, Path("bad.wav"))
    scorer.submit(1, Path("0.50.wav"))

    assert wait_for(lambda: scores == [(1, 0.50)])


def test_whole_recording_is_scored_not_only_its_first_chunks(scorer_factory):
    """Место в очереди освобождает каждый ответ worker'а — и оценка, и сбой.
    Иначе оценку получили бы только первые MAX_PENDING чанков записи."""
    scorer, scores, _ = scorer_factory("echo")
    chunks = quality.MAX_PENDING * 4

    for idx in range(chunks):
        if idx % 2 == 0:
            scorer.submit(idx, Path("bad.wav"))         # worker ответит сбоем
        else:
            scorer.submit(idx, Path("0.50.wav"))
            assert wait_for(lambda: scores and scores[-1][0] == idx), f"чанк {idx} не оценён"

    assert len(scores) == chunks // 2


def test_close_stops_the_worker_process(scorer_factory):
    scorer, _, proc = scorer_factory("echo")

    scorer.close()

    # close() сам дожидается выхода: сразу за ним каталог записи могут удалять.
    assert proc.poll() is not None
    scorer.submit(0, Path("0.30.wav"))      # после остановки — молча ничего


def test_submit_never_holds_the_capture_thread(scorer_factory):
    """Worker завис и не читает stdin. Поток захвата не должен встать на записи в pipe:
    это стоило бы кадров микрофона — того, ради чего оценку вынесли в процесс."""
    scorer, _, proc = scorer_factory("stuck")
    # Длинные имена: 2000 строк переполняют pipe на любой платформе
    # (4 КБ на Windows, 64 КБ на Mac).
    long_name = "chunk_" + "0" * 200

    def flood() -> None:
        for idx in range(2000):
            scorer.submit(idx, Path(f"{long_name}{idx}.wav"))

    thread = threading.Thread(target=flood, daemon=True)
    thread.start()
    thread.join(timeout=5)
    stuck = thread.is_alive()
    proc.kill()             # отпускает запись, если она всё-таки встала

    assert not stuck


def test_recording_survives_a_worker_that_died(scorer_factory):
    scorer, scores, proc = scorer_factory("die")
    assert proc.wait(timeout=10) == 3

    for idx in range(20):
        scorer.submit(idx, Path("0.30.wav"))

    assert scores == []


def test_recording_survives_a_worker_that_does_not_start():
    scorer = QualityScorer(lambda idx, score: None,
                           command=[str(FAKE.with_name("нет_такой_программы.exe"))])

    scorer.submit(0, Path("0.30.wav"))
    scorer.close()
