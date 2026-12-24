"""Захват на Windows целиком, с подставным PyAudio: что попадает в файлы и о чём
узнаёт пользователь, когда пропадает микрофон или системный звук."""
import sys
import threading
import time
import types
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
from app.capture import audio_capture  # noqa: E402
from app.capture.audio_capture import AudioCapture  # noqa: E402

RATE = 16000
READ = 512                      # кадров за одно чтение — как в захвате
CHUNK_SEC = 0.5
THRESHOLD_SEC = 0.3             # порог расхождения loopback и микрофона; меньше чанка,
                                # иначе расхождению неоткуда взяться
LOUD = b"\x00\x10"              # отсчёт 4096: чанк не отбрасывается как тишина

OUT = {"index": 0, "name": "Динамики (Тест)", "hostApi": 2,
       "maxOutputChannels": 2, "maxInputChannels": 0, "defaultSampleRate": float(RATE)}
LOOPBACK = {"index": 1, "name": "Динамики (Тест) [Loopback]", "hostApi": 2,
            "maxOutputChannels": 0, "maxInputChannels": 2,
            "defaultSampleRate": float(RATE), "isLoopbackDevice": True}
MIC = {"index": 2, "name": "Микрофон (Тест)", "hostApi": 2,
       "maxOutputChannels": 0, "maxInputChannels": 1, "defaultSampleRate": float(RATE)}


class FakeStream:
    """Отдаёт громкий звук в темпе настоящего устройства.

    dies_at   — номер чтения, с которого read() бросает OSError (устройство пропало)
    hangs_at  — номер чтения, на котором read() встаёт до конца теста
    stalls_at — номер чтения, которое длится stall_sec; пропущенное время не
                навёрстывается, как у настоящего устройства
    """

    def __init__(self, channels: int, rate: int, released: threading.Event, dies_at=None,
                 hangs_at=None, stalls_at=None, stall_sec: float = 0.0) -> None:
        self._channels = channels
        self._rate = rate
        self._released = released
        self._dies_at, self._hangs_at = dies_at, hangs_at
        self._stalls_at, self._stall_sec = stalls_at, stall_sec
        self._reads = 0
        self._next = None

    def read(self, frames: int, exception_on_overflow: bool = False) -> bytes:
        self._reads += 1
        if self._dies_at is not None and self._reads >= self._dies_at:
            raise OSError("устройство отключено")
        if self._reads == self._hangs_at:
            self._released.wait()
        now = time.monotonic()
        if self._next is None:
            self._next = now
        if self._reads == self._stalls_at:
            self._next = now + self._stall_sec
        self._next += frames / self._rate
        if self._next > now:
            time.sleep(self._next - now)
        return LOUD * frames * self._channels

    def stop_stream(self) -> None:
        pass

    def close(self) -> None:
        pass


class FakePortAudio:
    def __init__(self, setup: dict, released: threading.Event) -> None:
        self._setup = setup
        self._released = released
        mic = {**MIC, "defaultSampleRate": float(setup.get("mic_rate", RATE))}
        self._devices = [OUT, LOOPBACK] + ([mic] if setup.get("mic", True) else [])

    def get_device_count(self) -> int:
        return len(self._devices)

    def get_device_info_by_index(self, i: int) -> dict:
        return self._devices[i]

    def get_host_api_info_by_type(self, _type) -> dict:
        return {"defaultOutputDevice": 0,
                "defaultInputDevice": 2 if len(self._devices) > 2 else -1}

    def open(self, **kwargs):
        if kwargs.get("output"):
            if self._setup.get("silence_fails"):
                raise OSError("выход занят")
            return FakeStream(kwargs["channels"], kwargs["rate"], self._released)
        if kwargs["input_device_index"] == MIC["index"]:
            # Как WASAPI в shared-режиме: устройство открывается только на родной частоте.
            if self._setup.get("mic_fails") or kwargs["rate"] != self._setup.get("mic_rate", RATE):
                raise OSError("микрофон не открылся")
            return FakeStream(kwargs["channels"], kwargs["rate"], self._released,
                              **self._setup.get("mic_stream", {}))
        return FakeStream(kwargs["channels"], kwargs["rate"], self._released,
                          **self._setup.get("loopback", {}))

    def terminate(self) -> None:
        pass


class FakeScorer:
    """Вместо QualityScorer: помнит, какие чанки ему отдали."""

    def __init__(self, on_score) -> None:
        self.submitted: list[int] = []
        self.closed = False

    def submit(self, idx: int, path: Path) -> None:
        self.submitted.append(idx)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def record(tmp_path, monkeypatch):
    """record(секунд, **условия) → запись на подставных устройствах и её итог."""
    released = threading.Event()
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(config, "IS_MAC", False)
    monkeypatch.setattr(config, "CHUNK_DURATION_SEC", CHUNK_SEC)
    monkeypatch.setattr(audio_capture, "DRIFT_WARN_THRESHOLD_SEC", THRESHOLD_SEC)
    monkeypatch.setattr(audio_capture, "LB_READER_JOIN_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(audio_capture, "QualityScorer", FakeScorer)

    def run(seconds: float, **setup) -> types.SimpleNamespace:
        monkeypatch.setitem(sys.modules, "pyaudiowpatch", types.SimpleNamespace(
            PyAudio=lambda: FakePortAudio(setup, released),
            paInt16=8, paWASAPI=13, paContinue=0))
        cap = AudioCapture(session_dir=tmp_path)
        result = types.SimpleNamespace(mic_problems=[], loopback_problems=[],
                                       drift_warnings=[], errors=[])
        cap.on_mic_problem = result.mic_problems.append
        cap.on_loopback_problem = result.loopback_problems.append
        cap.on_drift_warning = result.drift_warnings.append
        cap.on_error = result.errors.append
        result.events = []
        cap.on_format = lambda rate, channels: result.events.append(("format", rate, channels))
        cap.on_audio_frame = lambda raw: result.events.append("frame")
        cap.start()
        time.sleep(seconds)
        cap.stop()
        chunks = sorted(tmp_path.glob("chunk_*.wav"))
        result.chunk_secs = [wave.open(str(f)).getnframes() / RATE for f in chunks]
        result.saved_sec = sum(result.chunk_secs)
        result.chunks = len(chunks)
        result.scorer = cap._quality
        return result

    yield run
    released.set()          # отпускаем чтение, которое тест оставил висеть


def test_recording_with_mic_and_system_sound_raises_no_alarms(record):
    result = record(1.2)

    assert result.errors == []
    assert result.saved_sec > 0.8
    assert (result.mic_problems, result.loopback_problems, result.drift_warnings) == ([], [], [])


def test_frame_format_is_announced_before_the_first_frame(record):
    # Спектр разбирает кадры по этому формату; узнай он его позже кадров —
    # копил бы их без предела (см. App: on_format).
    result = record(0.3)

    assert result.events[0] == ("format", RATE, 2)
    assert result.events.count(("format", RATE, 2)) == 1
    assert "frame" in result.events


def test_chunk_length_does_not_depend_on_the_mic_sample_rate(record):
    # Микрофон на 48 кГц при выходе на 16 кГц — гарнитура, на которой чанк годами
    # выходил втрое короче заданного: кадры считались до ресемплинга.
    result = record(1.3, mic_rate=48000)

    assert result.mic_problems == []
    assert result.chunk_secs[0] == pytest.approx(CHUNK_SEC, abs=0.05)
    assert result.chunk_secs[1] == pytest.approx(CHUNK_SEC, abs=0.05)


def test_saved_chunks_go_to_quality_scoring(record):
    result = record(1.2)

    assert result.chunks >= 2
    assert result.scorer.submitted == list(range(result.chunks))
    assert result.scorer.closed


def test_recording_without_a_mic_keeps_the_system_sound(record):
    result = record(1.2, mic=False)

    assert result.errors == []
    assert result.saved_sec > 0.8
    assert len(result.mic_problems) == 1


def test_mic_that_does_not_open_is_reported_and_system_sound_is_kept(record):
    result = record(1.2, mic_fails=True)

    assert result.saved_sec > 0.8
    assert len(result.mic_problems) == 1
    assert "Микрофон (Тест)" in result.mic_problems[0]


def test_output_device_lost_mid_recording_is_reported_once(record):
    result = record(1.2, loopback={"dies_at": 5})

    assert len(result.loopback_problems) == 1
    assert result.drift_warnings == []          # микрофон ни при чём
    assert result.saved_sec > 0.8               # микрофон пишется дальше


def test_loopback_that_stops_while_silence_plays_is_reported(record):
    # Тихий поток открыт, значит loopback обязан идти и в тишине: раз он встал,
    # это сбой захвата, а не молчащие собеседники.
    result = record(1.2, loopback={"hangs_at": 5})

    assert len(result.loopback_problems) == 1
    assert result.drift_warnings == []


def test_silent_system_is_not_an_alarm_when_silence_stream_did_not_open(record):
    # Без тихого потока loopback стоит, пока в системе тишина, — это норма.
    result = record(1.2, silence_fails=True, loopback={"hangs_at": 5})

    assert (result.loopback_problems, result.drift_warnings) == ([], [])
    assert result.saved_sec > 0.8


def test_lagging_mic_warns_about_the_mic(record):
    result = record(1.8, mic_stream={"stalls_at": 5, "stall_sec": 0.8})

    assert len(result.drift_warnings) == 1
    assert result.drift_warnings[0] > THRESHOLD_SEC
    assert result.loopback_problems == []


def test_sound_returning_after_silence_is_not_taken_for_a_lagging_mic(record):
    # Тихий поток не открылся, в системе тишина больше секунды, потом звук вернулся.
    # Тишину за весь простой нельзя вставлять в текущий чанк: он короче простоя.
    result = record(2.2, silence_fails=True, loopback={"stalls_at": 5, "stall_sec": 1.2})

    assert result.drift_warnings == []
    assert result.loopback_problems == []
