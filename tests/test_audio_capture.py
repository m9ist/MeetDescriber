"""Сведение loopback с микрофоном и RMS: результат и время на полном чанке."""
import struct
import sys
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
from app.capture import audio_capture  # noqa: E402
from app.capture.audio_capture import AudioCapture, _calc_rms, _mix_audio  # noqa: E402


def pcm(samples) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def unpcm(raw: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def test_mix_stereo_loopback_with_mono_mic_adds_mic_to_both_channels():
    lb = pcm([100, 200, 300, 400])      # 2 кадра стерео
    mc = pcm([10, 20])                  # 2 кадра моно
    assert unpcm(_mix_audio(lb, mc, 2, 1)) == [110, 210, 320, 420]


def test_mix_stereo_with_stereo_adds_channel_to_channel():
    lb = pcm([100, 200, 300, 400])
    mc = pcm([1, 2, 3, 4])
    assert unpcm(_mix_audio(lb, mc, 2, 2)) == [101, 202, 303, 404]


def test_mix_mono_loopback_takes_first_mic_channel():
    lb = pcm([100, 200])
    mc = pcm([1, 2, 3, 4])              # 2 кадра стерео
    assert unpcm(_mix_audio(lb, mc, 1, 2)) == [101, 203]


def test_mix_pads_shorter_stream_with_silence():
    # Микрофон длиннее: хвост идёт без loopback, и наоборот.
    assert unpcm(_mix_audio(pcm([100]), pcm([1, 2, 3]), 1, 1)) == [101, 2, 3]
    assert unpcm(_mix_audio(pcm([100, 200, 300]), pcm([1]), 1, 1)) == [101, 200, 300]


def test_mix_clips_instead_of_wrapping():
    lb = pcm([30000, -30000])
    mc = pcm([30000, -30000])
    assert unpcm(_mix_audio(lb, mc, 1, 1)) == [32767, -32768]


def test_mix_of_nothing_is_empty():
    assert _mix_audio(b"", b"", 2, 1) == b""


def test_mix_without_loopback_keeps_mic_in_loopback_layout():
    # Системный звук молчал весь чанк: на выходе микрофон, разложенный по каналам loopback.
    assert unpcm(_mix_audio(b"", pcm([5, 6]), 2, 1)) == [5, 5, 6, 6]


def test_rms():
    assert _calc_rms(b"") == 0.0
    assert _calc_rms(pcm([3, -4, 3, -4])) == pytest.approx((12.5) ** 0.5)
    assert _calc_rms(pcm([-32768] * 8)) == pytest.approx(32768.0)


def test_full_chunk_is_mixed_in_milliseconds():
    """Чанк сводится в потоке захвата, и микрофон в это время не читается.

    На чистом Python сведение 10 секунд шло ~0.2 с — кадры микрофона за это время
    PortAudio терял, и каждый чанк выходил на 0.27 с короче настоящего времени.
    На numpy — около 4 мс, меньше одного read микрофона (10.7 мс). Порог — два
    чтения: запас на занятую машину, а возврат к циклу на Python он ловит с
    десятикратным разрывом.
    """
    rng = np.random.default_rng(0)
    frames = 160_000                    # 10 с при 16 кГц
    lb = rng.integers(-20000, 20000, frames * 2, dtype=np.int16).tobytes()
    mc = rng.integers(-20000, 20000, frames, dtype=np.int16).tobytes()

    best = float("inf")
    for _ in range(5):
        t0 = time.perf_counter()
        _calc_rms(_mix_audio(lb, mc, 2, 1))
        best = min(best, time.perf_counter() - t0)

    assert best < 0.02


# ── Предупреждение о плохом звуке ────────────────────────────────────────────

GOOD = 0.63     # медиана обычной встречи
BAD = 0.30      # шум вровень с речью или рвущийся звук


@pytest.fixture
def recording(tmp_path):
    """Идущая запись, которая копит срабатывания on_quality_low."""
    cap = AudioCapture(session_dir=tmp_path)
    cap._recording = True
    cap.warned = []
    cap.on_quality_low = lambda idx, score: cap.warned.append(idx)
    yield cap
    cap._executor.shutdown(wait=False)


def test_single_bad_chunks_do_not_warn(recording):
    # На обычной встрече плохой каждый четырнадцатый чанк — это не повод для тревоги.
    for idx, score in enumerate([BAD, GOOD, BAD, BAD, GOOD, BAD]):
        recording._note_quality(idx, score)
    assert recording.warned == []


def test_bad_chunks_in_a_row_warn_once(recording):
    assert config.QUALITY_LOW_CHUNKS == 3
    for idx in range(6):
        recording._note_quality(idx, BAD)
    # Предупреждение на третьем подряд; дальше молчим, пока не пройдёт пауза.
    assert recording.warned == [2]


def test_warns_again_after_cooldown(recording, monkeypatch):
    for idx in range(3):
        recording._note_quality(idx, BAD)
    monkeypatch.setattr(audio_capture, "QUALITY_WARN_COOLDOWN_SEC", 0.0)
    recording._note_quality(3, BAD)
    assert recording.warned == [2, 3]


def test_series_is_found_when_scores_arrive_out_of_order(recording):
    # Оценку считают два потока: чанк 1 может досчитаться позже чанка 2.
    for idx in (0, 2, 1):
        recording._note_quality(idx, BAD)
    assert recording.warned == [1]


def test_series_survives_chunks_that_were_never_scored(recording):
    # Worker отстал, и часть чанков оценку не получила: пропуски серию не рвут.
    for idx in (0, 3, 7):
        recording._note_quality(idx, BAD)
    assert recording.warned == [7]


def test_good_chunk_between_bad_ones_breaks_the_series(recording):
    for idx, score in ((0, BAD), (3, BAD), (5, GOOD), (7, BAD), (9, BAD)):
        recording._note_quality(idx, score)
    assert recording.warned == []


def test_no_warning_after_recording_stopped(recording):
    recording._recording = False
    for idx in range(3):
        recording._note_quality(idx, BAD)
    assert recording.warned == []


# ── Тихий поток вывода (Windows) ─────────────────────────────────────────────

WASAPI = 2
DEVICES = [
    {"index": 0, "hostApi": 0, "name": "Динамики (HyperX Amp Game)",
     "maxOutputChannels": 2, "defaultSampleRate": 44100.0},          # тот же выход, но MME
    {"index": 1, "hostApi": WASAPI, "name": "Наушники гарнитуры (HyperX Amp Chat)",
     "maxOutputChannels": 2, "defaultSampleRate": 16000.0},
    {"index": 2, "hostApi": WASAPI, "name": "Динамики (HyperX Amp Game)",
     "maxOutputChannels": 2, "defaultSampleRate": 48000.0},
    {"index": 3, "hostApi": WASAPI, "name": "Динамики (HyperX Amp Game) [Loopback]",
     "maxOutputChannels": 0, "maxInputChannels": 2, "defaultSampleRate": 48000.0},
]


class FakePortAudio:
    def __init__(self, fail: bool = False, devices: list = DEVICES) -> None:
        self.fail = fail
        self.devices = devices
        self.opened = None

    def get_device_count(self) -> int:
        return len(self.devices)

    def get_device_info_by_index(self, i: int) -> dict:
        return self.devices[i]

    def open(self, **kwargs):
        if self.fail:
            raise OSError("устройство занято")
        self.opened = kwargs
        return "stream"


def test_silence_plays_into_the_output_whose_loopback_is_recorded(tmp_path):
    pyaudio = pytest.importorskip("pyaudiowpatch")
    pa = FakePortAudio()

    stream = AudioCapture(session_dir=tmp_path)._open_silence_stream(pa, DEVICES[3])

    assert stream == "stream"
    assert pa.opened["output_device_index"] == 2    # WASAPI-выход с тем же именем
    assert pa.opened["rate"] == 48000               # shared-режим берёт только родную частоту
    data, flag = pa.opened["stream_callback"](None, 480, None, None)
    assert data == bytes(480 * 2 * 2)               # 480 кадров стерео int16 — одни нули
    assert flag == pyaudio.paContinue


def test_silence_does_not_go_to_an_output_with_a_similar_name(tmp_path):
    pytest.importorskip("pyaudiowpatch")
    # Два одинаковых устройства: Windows даёт второму приставку «2- ».
    devices = [
        {"index": 0, "hostApi": WASAPI, "name": "Динамики (HyperX Amp Game)",
         "maxOutputChannels": 2, "defaultSampleRate": 48000.0},
        {"index": 1, "hostApi": WASAPI, "name": "2- Динамики (HyperX Amp Game)",
         "maxOutputChannels": 2, "defaultSampleRate": 48000.0},
        {"index": 2, "hostApi": WASAPI, "name": "2- Динамики (HyperX Amp Game) [Loopback]",
         "maxOutputChannels": 0, "maxInputChannels": 2, "defaultSampleRate": 48000.0},
    ]
    pa = FakePortAudio(devices=devices)

    AudioCapture(session_dir=tmp_path)._open_silence_stream(pa, devices[2])

    assert pa.opened["output_device_index"] == 1


def test_recording_goes_on_when_silence_stream_does_not_open(tmp_path):
    pytest.importorskip("pyaudiowpatch")

    stream = AudioCapture(session_dir=tmp_path)._open_silence_stream(
        FakePortAudio(fail=True), DEVICES[3])

    assert stream is None
