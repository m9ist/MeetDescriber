"""Оценка качества чанков в worker-процессе: оценки, остановка, сбои worker'а."""
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.capture.quality import QualityScorer  # noqa: E402

FAKE = Path(__file__).with_name("fake_quality_worker.py")


@pytest.fixture
def scorer_factory():
    """Создаёт QualityScorer с подставным worker'ом и гасит его после теста."""
    made = []

    def make(mode: str):
        scores: list[tuple[int, float]] = []
        scorer = QualityScorer(lambda idx, score: scores.append((idx, score)),
                               command=[sys.executable, "-u", str(FAKE), mode])
        made.append(scorer)
        return scorer, scores

    yield make
    for scorer in made:
        scorer.close()


def wait_for(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_scores_come_back_with_their_chunk_numbers(scorer_factory):
    scorer, scores = scorer_factory("echo")

    scorer.submit(0, Path("0.30.wav"))
    scorer.submit(1, Path("0.63.wav"))

    assert wait_for(lambda: len(scores) == 2)
    assert scores == [(0, 0.30), (1, 0.63)]


def test_failed_chunk_does_not_stop_the_next_ones(scorer_factory):
    scorer, scores = scorer_factory("echo")

    scorer.submit(0, Path("bad.wav"))
    scorer.submit(1, Path("0.50.wav"))

    assert wait_for(lambda: scores == [(1, 0.50)])


def test_close_stops_the_worker_process(scorer_factory):
    scorer, _ = scorer_factory("echo")
    proc = scorer._proc

    scorer.close()

    assert proc.wait(timeout=10) is not None
    scorer.submit(0, Path("0.30.wav"))      # после остановки — молча ничего


def test_submit_never_holds_the_capture_thread(scorer_factory):
    """Worker завис и не читает stdin. Поток захвата не должен встать на записи в pipe:
    это стоило бы кадров микрофона — того, ради чего оценку вынесли в процесс."""
    scorer, _ = scorer_factory("stuck")

    t0 = time.monotonic()
    for idx in range(2000):
        scorer.submit(idx, Path(f"chunk_{idx:04d}.wav"))

    assert time.monotonic() - t0 < 2.0


def test_recording_survives_a_worker_that_died(scorer_factory):
    scorer, scores = scorer_factory("die")
    assert scorer._proc.wait(timeout=10) == 3

    for idx in range(20):
        scorer.submit(idx, Path("0.30.wav"))

    assert scores == []


def test_recording_survives_a_worker_that_does_not_start():
    scorer = QualityScorer(lambda idx, score: None,
                           command=[str(FAKE.with_name("нет_такой_программы.exe"))])

    scorer.submit(0, Path("0.30.wav"))
    scorer.close()
