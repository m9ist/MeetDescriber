"""
Захват системного аудио + микрофона.

Windows: PyAudioWPatch WASAPI loopback + микрофон (микс)
Mac:     Core Audio Tap (через audiotee) + микрофон (микс)
         Раньше использовался BlackHole — больше не нужен (macOS 14.4+).

Работает в фоновом потоке. Буферизует аудио чанками по CHUNK_DURATION_SEC секунд.
Для каждого чанка:
  - Считает RMS (silence detection)
  - Сохраняет на диск если не тишина
  - Асинхронно оценивает качество транскрипции
  - Вызывает коллбэки о событиях
"""
from __future__ import annotations

import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

import numpy as np

import config
from app.capture.quality import QualityScorer

OnChunkSaved = Callable[[Path, int], None]
OnQualityLow = Callable[[int, float], None]
OnAudioStarted = Callable[[], None]
OnAudioStopped = Callable[[], None]
OnError = Callable[[Exception], None]

# Порог дрейфа mic↔loopback (сек), после которого пользователю показываем алерт.
# В норме diff — сотые доли секунды; при mic-stuck — 50-120 сек.
DRIFT_WARN_THRESHOLD_SEC = 5.0
DRIFT_WARN_COOLDOWN_SEC = 60.0   # throttling, чтобы не спамить
# Не чаще одного предупреждения о плохом звуке за это время: плохой звук длится
# минутами, а сделать с ним можно одно и то же.
QUALITY_WARN_COOLDOWN_SEC = 300.0

# Сколько секунд mic может молчать (нет кадров или цифровая тишина), прежде чем
# предупредить пользователя. Порог RMS ниже любого живого шума: у AirPods в
# тихой комнате RMS ~17-115, а 0 даёт только выключенный/отвалившийся mic.
MIC_SILENT_WARN_SEC = 60.0
MIC_SILENT_RMS = 1.0
# Провал в данных mic длиннее этого дополняется тишиной (сек). Обычный разброс
# времени захвата между блоками ~0.02 с — порог с большим запасом.
MIC_GAP_PAD_SEC = 0.25

# Сколько mic-стримов sounddevice сейчас открыто (Mac). stop() ждёт поток захвата
# 10 с, а его finally может идти дольше — тогда следующая запись стартует, пока
# mic прошлой ещё открыт, и Pa_Terminate под ним — undefined behavior.
_live_mic_streams = 0
_live_mic_lock = threading.Lock()


def _refresh_portaudio(sd, log) -> None:
    """Переинициализирует PortAudio, чтобы увидеть переподключённые устройства.

    PortAudio читает список устройств один раз при инициализации. Приложение
    живёт днями: после переподключения AirPods/USB-микрофона старый индекс
    указывает на мёртвое устройство → InputStream падает с -9986 и запись идёт
    без микрофона. Любой сбой здесь не должен ронять запись — в худшем случае
    остаёмся со старым списком устройств.

    Безопасно, только пока sounddevice в процессе трогает лишь захват на Mac
    (list_audio_sources() сейчас не вызывается): Pa_Terminate параллельно с
    любым другим обращением к PortAudio — undefined behavior.
    """
    with _live_mic_lock:
        if _live_mic_streams:
            log.warning("PortAudio не переинициализирую: ещё открыт mic прошлой записи")
            return
        alive = False
        try:
            if sd._initialized:
                sd._terminate()
        except Exception:
            log.warning("Pa_Terminate не удался", exc_info=True)
            # sounddevice не уменьшает _initialized, если Pa_Terminate бросил, а
            # PortAudio мог уже закрыться. Проверяем вживую: живой — остаёмся со
            # старым списком (лишний Pa_Initialize навсегда сломал бы refresh:
            # refcount 2, terminate больше не закрывал бы PortAudio).
            try:
                sd.query_devices()
                alive = True
            except Exception:
                alive = False
        if not alive:
            try:
                sd._initialize()
            except Exception:
                log.warning("Pa_Initialize не удался", exc_info=True)

# Сколько ждать выхода lb-reader'а из loopback_stream.read() перед закрытием стрима.
# PortAudio блокирует read() пока в системе тишина, поэтому ждать приходится не
# «мгновение», а до нескольких секунд.
LB_READER_JOIN_TIMEOUT_SEC = 5.0


class AudioCapture:
    """
    Захватывает системный звук и нарезает его на чанки.

    Использование:
        cap = AudioCapture(session_dir=Path("data/recordings/my_session"))
        cap.on_chunk_saved = lambda path, idx: print(f"Chunk {idx}: {path}")
        cap.on_quality_low = lambda idx, score: notify_user(idx, score)
        cap.start()
        ...
        cap.stop()
    """

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)

        self.on_chunk_saved: Optional[OnChunkSaved] = None
        self.on_quality_low: Optional[OnQualityLow] = None
        self.on_audio_started: Optional[OnAudioStarted] = None
        self.on_audio_stopped: Optional[OnAudioStopped] = None
        self.on_error: Optional[OnError] = None
        self.on_audio_frame: Optional[Callable[[bytes], None]] = None
        # on_format(rate, channels): формат кадров on_audio_frame; зовётся из потока
        # захвата до первого кадра, как только формат известен.
        self.on_format: Optional[Callable[[int, int], None]] = None
        # on_drift_warning(drift_seconds): срабатывает когда mic отстаёт от
        # loopback больше чем DRIFT_WARN_THRESHOLD_SEC. Симптом hyper-блокирующего
        # mic_stream.read() — другое приложение держит mic exclusive, либо
        # USB-драйвер сваливается в throttling.
        self.on_drift_warning: Optional[Callable[[float], None]] = None
        self._last_drift_warn_t: float = 0.0  # для throttling уведомлений
        # Оценки приходят из двух потоков пула и не по порядку чанков.
        self._quality_lock = threading.Lock()
        self._quality_scores: dict[int, float] = {}
        self._last_quality_warn_t: Optional[float] = None
        # on_mic_problem(text): микрофон не пишется (не найден / не открылся /
        # замолчал). Каждый вид проблемы — не больше одного раза за запись.
        self.on_mic_problem: Optional[Callable[[str], None]] = None
        self._mic_problems_reported: set[str] = set()
        # on_loopback_problem(text): посреди записи перестал записываться системный
        # звук (Windows). Не больше одного раза за запись.
        self.on_loopback_problem: Optional[Callable[[str], None]] = None
        self._loopback_problem_reported = False

        self._recording = False
        self._audio_active = False
        self._chunk_index = 0
        self._thread: Optional[threading.Thread] = None
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="quality")
        # Windows: оценка качества в отдельном процессе, один worker на запись.
        # На Mac остаётся в пуле потоков выше.
        self._quality: Optional[QualityScorer] = None

        self._rate: int = 0
        self._channels: int = 0
        self._sample_width: int = 2
        self._loopback_stream = None
        self._mic_stream = None

        # Текущий этап остановки — для индикации на спектре (пишется потоками
        # захвата и stop(), читается UI; присваивание str атомарно).
        self.stop_stage: str = ""
        self.lb_stuck: bool = False

    def start(self, device_index: Optional[int] = None) -> None:
        """Запускает захват в фоновом потоке."""
        if self._recording:
            return
        self._recording = True
        self._audio_active = False
        self._chunk_index = 0
        self._mic_problems_reported.clear()
        self._loopback_problem_reported = False
        self._thread = threading.Thread(
            target=self._capture_loop,
            args=(device_index,),
            daemon=True,
            name="audio-capture",
        )
        self._thread.start()

    def stop(self) -> bool:
        """Останавливает захват. Блокирует до завершения потока.

        Возвращает True, если поток захвата и lb-reader вышли штатно.
        """
        self.stop_stage = "останавливаю микрофон"
        self._recording = False
        # Только микрофон: его read() держит основной цикл захвата, и его надо
        # разблокировать. Loopback-стрим отсюда НЕ трогаем — его читает поток
        # lb-reader, и stop_stream() под работающим read() даёт access violation
        # (дамп 11.06 в app.log). Loopback закрывает сам поток захвата, дождавшись
        # выхода reader'а из read().
        if self._mic_stream is not None:
            try:
                self._mic_stream.stop_stream()
            except Exception:
                pass
        thread_stuck = False
        if self._thread:
            if self.stop_stage == "останавливаю микрофон":
                self.stop_stage = "жду поток захвата"
            self._thread.join(timeout=10)
            thread_stuck = self._thread.is_alive()
            self._thread = None
        # Пул оценки качества создаётся на каждую сессию и живёт не-демон
        # потоками до конца процесса, если его не закрыть.
        self._executor.shutdown(wait=False)
        if self._quality is not None:
            self._quality.close()
        return not (thread_stuck or self.lb_stuck)

    @property
    def is_recording(self) -> bool:
        return self._recording

    def _report_mic_problem(self, kind: str, text: str) -> None:
        """Сообщает о проблеме с микрофоном — один раз на `kind` за запись."""
        import logging
        log = logging.getLogger(__name__)
        if kind in self._mic_problems_reported:
            return
        self._mic_problems_reported.add(kind)
        log.warning("mic problem [%s]: %s", kind, text)
        if self.on_mic_problem:
            try:
                self.on_mic_problem(text)
            except Exception:
                log.exception("on_mic_problem callback failed")

    def _report_loopback_problem(self) -> None:
        """Сообщает, что системный звук перестал записываться — один раз за запись."""
        import logging
        log = logging.getLogger(__name__)
        if self._loopback_problem_reported:
            return
        self._loopback_problem_reported = True
        log.warning("loopback problem: системный звук перестал записываться")
        if self.on_loopback_problem:
            try:
                self.on_loopback_problem(
                    "Звук собеседников перестал записываться — дальше пишется только "
                    "микрофон. Проверь устройство вывода и перезапусти запись."
                )
            except Exception:
                log.exception("on_loopback_problem callback failed")

    def _capture_loop(self, device_index: Optional[int]) -> None:
        try:
            if config.IS_WINDOWS:
                self._capture_wasapi(device_index)
            elif config.IS_MAC:
                self._capture_mac(device_index)
            else:
                raise RuntimeError("Unsupported platform")
        except Exception as exc:
            if self.on_error:
                self.on_error(exc)

    def _capture_wasapi(self, device_index: Optional[int]) -> None:
        import audioop
        import logging
        import time
        import pyaudiowpatch as pyaudio

        log = logging.getLogger(__name__)
        log.setLevel(logging.DEBUG)
        pa = pyaudio.PyAudio()
        lb_thread: Optional[threading.Thread] = None
        loopback_stream = None
        silence_stream = None
        mic_stream = None
        try:
            device = self._find_wasapi_loopback(pa, device_index)
            self._rate = int(device["defaultSampleRate"])
            self._channels = min(int(device["maxInputChannels"]), 2)
            if self.on_format:
                self.on_format(self._rate, self._channels)
            # До открытия стримов: запуск процесса в середине записи задержал бы
            # поток захвата, а к первому чанку worker успевает загрузить модель.
            self._quality = QualityScorer(self._note_quality)
            frames_per_chunk = int(self._rate * config.CHUNK_DURATION_SEC)
            frames_per_read = 512
            # Таймаут ожидания loopback-данных: 2 периода чтения.
            # При тишине (нет системного звука) loopback блокируется;
            # таймаут позволяет основному циклу всё равно записывать mic.
            lb_timeout = (frames_per_read / self._rate) * 2  # ~21ms при 48kHz (для loopback-only режима)

            loopback_stream = pa.open(
                format=pyaudio.paInt16,
                channels=self._channels,
                rate=self._rate,
                input=True,
                input_device_index=int(device["index"]),
                frames_per_buffer=frames_per_read,
            )
            self._loopback_stream = loopback_stream
            silence_stream = self._open_silence_stream(pa, device)

            # Loopback и mic пишутся в отдельные сырые буферы независимо.
            # Микс происходит только при сохранении чанка — никакой синхронизации фреймов.
            lb_raw = bytearray()
            lb_lock = threading.Lock()
            # Заводятся до старта reader'а: он сверяется с ними при вставке тишины.
            mc_raw = bytearray()   # сырые байты mic за текущий чанк
            mic_channels = self._channels

            def _lb_reader():
                import time
                frame_period = frames_per_read / self._rate  # ожидаемое время одного read (~10.67ms)
                while self._recording:
                    try:
                        t0 = time.monotonic()
                        data = loopback_stream.read(frames_per_read, exception_on_overflow=False)
                        elapsed = time.monotonic() - t0
                        with lb_lock:
                            # Если read заблокировался дольше ожидаемого — системный звук
                            # не поступал. Вставляем тишину чтобы сохранить выравнивание
                            # lb_raw по стенному времени с mc_raw.
                            # Только без тихого потока: с ним loopback идёт непрерывно,
                            # и задержавшийся read — это джиттер, данные придут следом.
                            # Тишина поверх них удлиняла loopback (замер 24.12: +0.77 с
                            # на 23 с записи) и сдвигала системный звук относительно mic.
                            silence_sec = elapsed - frame_period
                            if silence_stream is None and silence_sec > frame_period:
                                silence_frames = int(silence_sec * self._rate)
                                if mic_stream is not None:
                                    # Не больше, чем loopback отстал от микрофона в
                                    # этом чанке. Простой мог начаться в прошлых
                                    # чанках, а они уже сохранены: вся его длина здесь
                                    # вытесняла вернувшийся звук за обрезку по длине
                                    # mic и давала ложный «Микрофон лагает». И джиттер
                                    # чтения под играющим звуком тишиной не становится
                                    # (в логе 24.12 — лишние 0.4–0.8 с на чанк).
                                    behind = (len(mc_raw) // (2 * mic_channels)
                                              - len(lb_raw) // (2 * self._channels))
                                    silence_frames = max(0, min(silence_frames, behind))
                                lb_raw.extend(bytes(silence_frames * self._channels * 2))
                            lb_raw.extend(data)
                    except OSError:
                        # Стрим снаружи не трогают, пока reader жив, поэтому ошибка
                        # чтения посреди записи — это пропавшее устройство вывода.
                        # Раньше reader выходил молча, и до конца встречи писался
                        # один микрофон.
                        if self._recording:
                            log.warning("loopback read failed — reader выходит",
                                        exc_info=True)
                            self._report_loopback_problem()
                        break

            lb_thread = threading.Thread(target=_lb_reader, daemon=True, name="lb-reader")
            lb_thread.start()

            # Microphone
            mic_rate = self._rate
            mic_resample_state = None

            mic_dev = self._find_default_mic(pa)
            if mic_dev is not None:
                mic_channels = min(int(mic_dev["maxInputChannels"]), 2)
                mic_rate_native = int(mic_dev.get("defaultSampleRate", self._rate))
                # Сначала частота loopback (тогда не нужен ресемплинг), потом родная.
                try_rates = list(dict.fromkeys((self._rate, mic_rate_native)))
                for try_rate in try_rates:
                    try:
                        mic_stream = pa.open(
                            format=pyaudio.paInt16,
                            channels=mic_channels,
                            rate=try_rate,
                            input=True,
                            input_device_index=int(mic_dev["index"]),
                            frames_per_buffer=frames_per_read,
                        )
                        mic_rate = try_rate
                        self._mic_stream = mic_stream
                        log.info("mic stream opened: %s (%dch @ %dHz)", mic_dev["name"], mic_channels, mic_rate)
                        break
                    except Exception as e:
                        # Отказ на частоте loopback — норма: WASAPI в shared-режиме
                        # открывает микрофон только на его родной частоте (16000 против
                        # 48000 у HyperX — на каждой записи). Тревога — когда не
                        # подошла и последняя.
                        if try_rate == try_rates[-1]:
                            log.warning("mic open failed at %dHz", try_rate, exc_info=True)
                            self._report_mic_problem(
                                "open_failed",
                                f"Не удалось открыть «{mic_dev['name']}» — пишется только "
                                f"звук собеседников. Переподключи микрофон и перезапусти "
                                f"запись.",
                            )
                        else:
                            log.debug("mic open failed at %dHz: %s", try_rate, e)
                        mic_stream = None
            else:
                self._report_mic_problem(
                    "not_found",
                    "В системе нет микрофона — пишется только звук собеседников.",
                )

            frames_buffered = 0    # кадры текущего чанка в частоте loopback

            def _flush_chunk():
                """Смешивает накопленные lb_raw + mc_raw и сохраняет чанк."""
                mc_bytes = bytes(mc_raw)
                mc_raw.clear()
                if mic_stream is not None:
                    with lb_lock:
                        lb_bytes = bytes(lb_raw)
                        del lb_raw[:]
                    lb_frames_raw = len(lb_bytes) // (2 * self._channels)
                    mc_frames_raw = len(mc_bytes) // (2 * mic_channels)
                    diff = lb_frames_raw - mc_frames_raw
                    diff_sec = diff / self._rate
                    log.debug(
                        "flush: lb=%d frames, mc=%d frames, diff=%+d frames (%.3fs)",
                        lb_frames_raw, mc_frames_raw, diff, diff_sec,
                    )
                    # Алерт: mic отстаёт от loopback >5 сек → значит mic блокировался
                    # дольше нормы (другая программа держит mic exclusive / USB lag).
                    # Throttling: не чаще раза в 60 сек на сессию.
                    if diff_sec < -DRIFT_WARN_THRESHOLD_SEC and silence_stream is not None:
                        # Короче оказался loopback, хотя тихий поток открыт и loopback
                        # обязан идти и в тишине: значит, он встал.
                        self._report_loopback_problem()
                    elif diff_sec < -DRIFT_WARN_THRESHOLD_SEC:
                        # Тихий поток не открылся, и read() стоял в тишине: системный
                        # звук не поступал. Микрофон тут ни при чём; раньше и на это
                        # показывался toast «Микрофон лагает» — 14 ложных из 25 за
                        # осень 2026.
                        log.info("loopback короче mic на %.1f с (lb=%d, mc=%d frames) — "
                                 "системный звук не поступал",
                                 -diff_sec, lb_frames_raw, mc_frames_raw)
                    elif diff_sec > DRIFT_WARN_THRESHOLD_SEC and self.on_drift_warning:
                        _now = time.monotonic()
                        if _now - self._last_drift_warn_t > DRIFT_WARN_COOLDOWN_SEC:
                            self._last_drift_warn_t = _now
                            log.warning(
                                "mic drift detected: %+.1fs (lb=%d, mc=%d frames) — "
                                "вероятно другое приложение держит mic exclusive",
                                diff_sec, lb_frames_raw, mc_frames_raw,
                            )
                            try:
                                self.on_drift_warning(diff_sec)
                            except Exception:
                                log.exception("on_drift_warning callback failed")
                    # Обрезаем lb до длины mc, чтобы любой дрейф не добавлял тишину в конец
                    mc_frames_count = len(mc_bytes) // (2 * mic_channels)
                    lb_bytes = lb_bytes[: mc_frames_count * self._channels * 2]
                    mixed = _mix_audio(lb_bytes, mc_bytes, self._channels, mic_channels)
                else:
                    # Без микрофона кадры loopback уже перенесены в mc_raw основным
                    # циклом, а в lb_raw лежат ещё не перенесённые — их не трогаем.
                    # Раньше сохранялся как раз этот остаток, а перенесённое
                    # выбрасывалось: от записи без микрофона оставались доли секунды.
                    mixed = mc_bytes
                if mixed:
                    self._process_chunk(mixed)

            if mic_stream is not None:
                # Сбрасываем lb_raw: lb_reader стартует раньше mic-loop и успевает
                # накопить несколько фреймов. Без сброса lb_raw будет длиннее mc_raw
                # → сдвиг при миксе.
                with lb_lock:
                    pre_clear = len(lb_raw)
                    del lb_raw[:]
                log.debug("lb_raw cleared before mic loop: discarded %d bytes (%.3fs)",
                          pre_clear, pre_clear / (2 * self._channels * self._rate))

                # Mic-driven: mic определяет темп и длительность чанка.
                # Loopback пишется асинхронно в lb_raw, микс — при сохранении.
                while self._recording:
                    try:
                        mc_data = mic_stream.read(frames_per_read, exception_on_overflow=False)
                    except OSError:
                        break
                    if mic_rate != self._rate:
                        mc_data, mic_resample_state = audioop.ratecv(
                            mc_data, 2, mic_channels, mic_rate, self._rate, mic_resample_state
                        )
                    mc_raw.extend(mc_data)
                    # Кадры после ресемплинга, а не прочитанные: порог чанка задан в
                    # частоте loopback. Со счётом по frames_per_read чанк длился
                    # CHUNK_DURATION_SEC × частота loopback / частота микрофона —
                    # 10 с вместо 30 на HyperX (16 и 48 кГц) и 30 с при равных частотах.
                    frames_buffered += len(mc_data) // (2 * mic_channels)

                    if self.on_audio_frame:
                        lb_peek_size = frames_per_read * self._channels * 2
                        with lb_lock:
                            lb_peek = bytes(lb_raw[-lb_peek_size:]) if len(lb_raw) >= lb_peek_size else None
                        if lb_peek:
                            self.on_audio_frame(_mix_audio(lb_peek, mc_data, self._channels, mic_channels))
                        else:
                            self.on_audio_frame(mc_data)

                    if frames_buffered >= frames_per_chunk:
                        _flush_chunk()
                        frames_buffered = 0
            else:
                # Нет mic: loopback-driven с ожиданием данных.
                while self._recording:
                    with lb_lock:
                        available = len(lb_raw)
                    if available < frames_per_read * self._channels * 2:
                        time.sleep(lb_timeout)
                        continue
                    with lb_lock:
                        chunk_bytes = bytes(lb_raw[:frames_per_read * self._channels * 2])
                        del lb_raw[:frames_per_read * self._channels * 2]
                    if self.on_audio_frame:
                        self.on_audio_frame(chunk_bytes)
                    mc_raw.extend(chunk_bytes)
                    frames_buffered += frames_per_read

                    if frames_buffered >= frames_per_chunk:
                        _flush_chunk()
                        frames_buffered = 0

            if frames_buffered > 0:
                _flush_chunk()

        finally:
            # Разрушение — единственным путём, в том числе при выходе по исключению
            # (раньше исключение в цикле оставляло стримы открытыми).
            # Флаг снимаем первым: иначе lb-reader крутится вечно, а is_recording
            # остаётся True и следующая запись не стартует.
            self._recording = False
            self._loopback_stream = None
            self._mic_stream = None
            # И здесь, а не только в stop(): захват может кончиться по исключению.
            if self._quality is not None:
                self._quality.close()

            # lb-reader может стоять внутри loopback_stream.read(): PortAudio
            # блокирует чтение, пока в системе тишина. Закрыть стрим или
            # терминировать PortAudio под работающим read() — это access violation,
            # которая убивает процесс без шанса на traceback (дамп 11.06 в app.log).
            # Поэтому сначала ждём выхода reader'а, а если он застрял — намеренно
            # оставляем loopback открытым: утечка стрима на одну сессию дешевле
            # убитого приложения.
            if lb_thread is not None:
                self.stop_stage = "жду loopback-reader"
                lb_thread.join(timeout=LB_READER_JOIN_TIMEOUT_SEC)
            lb_stuck = lb_thread is not None and lb_thread.is_alive()
            self.lb_stuck = lb_stuck
            self.stop_stage = ("loopback завис, оставляю открытым" if lb_stuck
                               else "закрываю стримы")
            if lb_stuck:
                log.error("lb-reader не вышел из read() за %.0f с — не закрываем "
                          "loopback-стрим и не терминируем PortAudio",
                          LB_READER_JOIN_TIMEOUT_SEC)

            # Тихий поток закрываем после ожидания reader'а: пока он играет, read()
            # не блокируется, и reader выходит сразу.
            for s in (mic_stream, None if lb_stuck else loopback_stream, silence_stream):
                if s is not None:
                    try:
                        s.stop_stream()
                        s.close()
                    except Exception:
                        pass
            if not lb_stuck:
                pa.terminate()

    def _open_silence_stream(self, pa, loopback_dev: dict):
        """Играет тишину в устройство, чей loopback пишем. Возвращает стрим или None.

        WASAPI отдаёт loopback, только пока в устройство что-то играет: в тишине
        read() стоит до первого звука. Из-за этого lb-reader не выходил при
        остановке записи (26 остановок из 94 за осень 2026 — 5 с ожидания и
        утёкший стрим), а чанк без единого кадра loopback выглядел как отставший
        микрофон. Пока играет тишина, loopback идёт непрерывно. Замер 24.12 на
        свободном выходе HyperX Amp: без потока за 4 с read() не вернулся ни разу,
        с потоком — 4.00 с данных, reader вышел сразу.
        """
        import logging
        import pyaudiowpatch as pyaudio

        log = logging.getLogger(__name__)
        try:
            # Имя loopback-устройства — имя выхода плюс « [Loopback]». Сравниваем
            # целиком: по подстроке «Динамики (X)» находился и в «Динамики (X Y)
            # [Loopback]», тишина играла не туда, и loopback вставал без единой
            # строки в лог.
            out_dev = next(
                d for d in (pa.get_device_info_by_index(i)
                            for i in range(pa.get_device_count()))
                if d["hostApi"] == loopback_dev["hostApi"]
                and d.get("maxOutputChannels", 0) > 0
                and d["name"] + " [Loopback]" == loopback_dev["name"]
            )
            channels = min(int(out_dev["maxOutputChannels"]), 2)

            def _silence(in_data, frame_count, time_info, status):
                return bytes(frame_count * channels * 2), pyaudio.paContinue

            stream = pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=int(out_dev["defaultSampleRate"]),
                output=True,
                output_device_index=int(out_dev["index"]),
                stream_callback=_silence,
            )
            log.info("silence stream opened: %s", out_dev["name"])
            return stream
        except Exception:
            # Запись идёт и без него — так было всегда, просто с блокировкой в тишине.
            log.warning("тихий поток вывода не открылся — loopback будет вставать в тишине",
                        exc_info=True)
            return None

    def _find_default_mic(self, pa) -> Optional[dict]:
        import pyaudiowpatch as pyaudio
        try:
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            idx = wasapi_info.get("defaultInputDevice", -1)
            if idx >= 0:
                dev = pa.get_device_info_by_index(idx)
                if not dev.get("isLoopbackDevice") and dev.get("maxInputChannels", 0) > 0:
                    return dev
        except Exception:
            pass
        for i in range(pa.get_device_count()):
            dev = pa.get_device_info_by_index(i)
            if not dev.get("isLoopbackDevice") and dev.get("maxInputChannels", 0) > 0:
                return dev
        return None

    def _find_wasapi_loopback(self, pa, preferred_index: Optional[int]) -> dict:
        import pyaudiowpatch as pyaudio

        if preferred_index is not None:
            info = pa.get_device_info_by_index(preferred_index)
            if info.get("isLoopbackDevice"):
                return info
            # Не loopback — игнорируем и ищем автоматически

        try:
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_out = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            for i in range(pa.get_device_count()):
                dev = pa.get_device_info_by_index(i)
                if dev.get("isLoopbackDevice") and default_out["name"] in dev["name"]:
                    return dev
        except Exception:
            pass

        for i in range(pa.get_device_count()):
            dev = pa.get_device_info_by_index(i)
            if dev.get("isLoopbackDevice") and dev.get("maxInputChannels", 0) > 0:
                return dev

        raise RuntimeError("WASAPI loopback устройство не найдено")

    def _capture_mac(self, device_index: Optional[int]) -> None:
        """Захват на macOS: Core Audio Tap (audiotee) для системного звука +
        sounddevice для микрофона. Микс при сохранении чанка.

        Раньше использовался BlackHole — требовал brew install + ручную настройку
        Multi-Output Device. Tap делает то же самое нативно через Apple API.
        """
        import logging
        import sounddevice as sd
        from app.capture.mac_tap import MacTapCapture, is_available

        log = logging.getLogger(__name__)

        if not is_available():
            raise RuntimeError(
                "Core Audio Tap недоступен. Требования: macOS 14.4+ и собранный "
                "audiotee бинарь (bash create_mac_app.sh)."
            )

        self._rate = 48000
        self._channels = 2
        if self.on_format:
            self.on_format(self._rate, self._channels)
        frames_per_chunk = int(self._rate * config.CHUNK_DURATION_SEC)
        tap_sample_size = 2 * self._channels  # bytes на фрейм

        # Микрофон: дефолтный системный input. Без PortAudio системный звук всё
        # равно пишется — сбой здесь не должен ронять запись.
        try:
            _refresh_portaudio(sd, log)
            devices = sd.query_devices()
            mic_idx, mic_channels = self._find_mac_mic(devices)
        except Exception:
            log.exception("список аудиоустройств недоступен")
            mic_idx, mic_channels = None, 1
            self._report_mic_problem(
                "devices_failed",
                "Не удалось получить список аудиоустройств — пишется только звук "
                "собеседников. Перезапусти приложение.",
            )
        mic_name = devices[mic_idx]["name"] if mic_idx is not None else ""
        if mic_idx is not None:
            log.info("mic: [%d] %s (%dch)", mic_idx, mic_name, mic_channels)
        elif "devices_failed" not in self._mic_problems_reported:
            log.warning("mic не найден — записываем только системный звук")
            self._report_mic_problem(
                "not_found",
                "В системе нет микрофона — пишется только звук собеседников.",
            )
        log.info("system audio: Core Audio Tap @ %dHz, %dch", self._rate, self._channels)

        mc_sample_size = 2 * mic_channels
        tap_buf = bytearray()
        mc_buf = bytearray()
        buf_lock = threading.Lock()
        # Детект молчащего mic: когда последний раз пришли кадры и сколько
        # секунд подряд в них цифровая тишина.
        mc_last_t = time.monotonic()
        mc_silent_sec = 0.0
        # Ожидаемое время захвата (PortAudio ADC time) следующего блока mic и
        # сколько байт тишины-дополнения лежит в mc_buf (не считать их «тишиной mic»)
        mc_next_adc = 0.0
        mc_pad_pending = 0
        # Когда последний раз пришёл tap: если молчат оба — это не отвал mic, а
        # общий стоп процесса (например, GIL держит in-process mlx-whisper).
        tap_last_t = time.monotonic()

        def tap_on_frame(raw: bytes) -> None:
            nonlocal tap_last_t
            tap_last_t = time.monotonic()
            with buf_lock:
                tap_buf.extend(raw)
            # Без микрофона спектр кормится только tap'ом
            if mic_idx is None and self.on_audio_frame:
                self.on_audio_frame(raw)

        def tap_on_error(exc: Exception) -> None:
            log.error("audiotee error: %s", exc)
            if self.on_error:
                self.on_error(exc)

        def mc_callback(indata, frames, time_info, status):
            nonlocal mc_last_t, mc_next_adc, mc_pad_pending
            if not self._recording:
                raise sd.CallbackStop()
            if mic_idx is None:
                # Mic признан отвалившимся и запись перешла на один tap — если он
                # вдруг ожил, его кадры уже не совпадут по времени с tap'ом.
                return
            mc_last_t = time.monotonic()
            # Провал в данных mic (Bluetooth замер, callback не успел — CoreAudio
            # такие кадры выбрасывает): по времени захвата видно, сколько звука
            # пропало. Дополняем mic тишиной на это время — иначе tap, накопленный
            # за провал, навсегда сдвигается относительно mic до конца записи.
            adc = time_info.inputBufferAdcTime
            gap = adc - mc_next_adc if (mc_next_adc and adc) else 0.0
            mc_next_adc = adc + frames / self._rate
            raw = indata.tobytes()
            tap_peek_size = frames * tap_sample_size
            pad_frames = 0
            with buf_lock:
                if gap > MIC_GAP_PAD_SEC:
                    # Не больше, чем tap реально ушёл вперёд: если стоял весь
                    # процесс (GIL), tap тоже потерял звук и догонять нечего; битая
                    # метка времени не раздует буфер до гигабайтов.
                    surplus = len(tap_buf) // tap_sample_size - len(mc_buf) // mc_sample_size
                    pad_frames = max(0, min(int(gap * self._rate), surplus))
                    mc_buf.extend(bytes(pad_frames * mc_sample_size))
                    mc_pad_pending += pad_frames * mc_sample_size
                mc_buf.extend(raw)
                tap_peek = bytes(tap_buf[-tap_peek_size:]) if len(tap_buf) >= tap_peek_size else None
            if self.on_audio_frame:
                # Спектр показывает микс tap + mic в формате tap (stereo); пока tap пуст — только mic
                self.on_audio_frame(_mix_audio(tap_peek or b"", raw, self._channels, mic_channels))
            if gap > MIC_GAP_PAD_SEC:
                log.warning("mic: провал %.2fс — дополнил тишиной %.2fс для синхронизации с tap",
                            gap, pad_frames / self._rate)

        def flush_chunk(final: bool = False):
            """Снимает накопленное и микширует mic + tap."""
            nonlocal mc_silent_sec, mc_pad_pending
            mc_pad_bytes = 0
            with buf_lock:
                if mic_idx is not None:
                    # Не больше одного чанка за раз: после дополнения тишиной
                    # mc_buf может держать минуту — один огромный чанк надолго
                    # займёт поток захвата в _mix_audio.
                    mc_take = len(mc_buf) if final else min(
                        len(mc_buf), frames_per_chunk * mc_sample_size)
                    mc_data = bytes(mc_buf[:mc_take])
                    del mc_buf[:mc_take]
                    mc_pad_bytes = min(mc_pad_pending, len(mc_data))
                    mc_pad_pending -= mc_pad_bytes
                    mc_frames = len(mc_data) // mc_sample_size
                    # Tap обрезается до длительности микрофона — иначе дрейф.
                    # На финале забираем весь tap: если mic замолчал меньше чем
                    # за MIC_SILENT_WARN_SEC до stop, хвост собеседников иначе
                    # потеряется (_mix_audio дополнит mic тишиной).
                    tap_take = len(tap_buf) if final else mc_frames * tap_sample_size
                    tap_data = bytes(tap_buf[:tap_take])
                    del tap_buf[:tap_take]
                else:
                    # Не больше одного чанка за раз: после отвала mic в tap_buf
                    # копится хвост за всё время ожидания — режем его на чанки.
                    tap_take = len(tap_buf) if final else frames_per_chunk * tap_sample_size
                    tap_data = bytes(tap_buf[:tap_take])
                    del tap_buf[:tap_take]
                    mc_data = b""
                    # Callback, проскочивший проверку mic_idx в момент переключения
                    mc_buf.clear()
                    mc_pad_pending = 0
            if mc_data:
                mixed = _mix_audio(tap_data, mc_data, self._channels, mic_channels)
            else:
                mixed = tap_data
            if mixed:
                tap_rms = _calc_rms(tap_data) if tap_data else 0
                mc_rms = _calc_rms(mc_data) if mc_data else 0
                log.info("flush: tap=%d frames (RMS=%.1f), mc=%d frames (RMS=%.1f)",
                         len(tap_data) // tap_sample_size, tap_rms,
                         len(mc_data) // mc_sample_size if mc_data else 0, mc_rms)
                # Warning если tap молчит — обычно permission не выдано
                if tap_rms < 10 and mc_rms > 100:
                    log.warning(
                        "Системный звук молчит (RMS=%.1f) при наличии mic. "
                        "Проверь System Settings → Privacy & Security → "
                        "System Audio Recording — должно быть разрешение MeetDescriber.",
                        tap_rms,
                    )
                # Mic отдаёт кадры, но в них цифровая тишина — выключен в системе
                # или отвалился так, что CoreAudio шлёт нули.
                # Тишину, которой мы сами дополнили провал, не считаем.
                if mc_data:
                    if mc_rms < MIC_SILENT_RMS:
                        mc_silent_sec += (len(mc_data) - mc_pad_bytes) / mc_sample_size / self._rate
                    else:
                        mc_silent_sec = 0.0
                    if mc_silent_sec >= MIC_SILENT_WARN_SEC:
                        self._report_mic_problem(
                            "silent",
                            f"Больше минуты от «{mic_name}» нет звука. Проверь, не "
                            f"выключен ли микрофон и есть ли у приложения доступ к нему.",
                        )
                self._process_chunk(mixed)

        # Core Audio Tap для системного звука
        tap = MacTapCapture(
            sample_rate=self._rate,
            stereo=(self._channels == 2),
            chunk_duration_sec=0.2,
        )
        tap.on_frame = tap_on_frame
        tap.on_error = tap_on_error

        global _live_mic_streams
        mic_stream = None
        if mic_idx is not None:
            try:
                mic_stream = sd.InputStream(
                    device=mic_idx, channels=mic_channels, samplerate=self._rate,
                    dtype="int16", blocksize=1024, callback=mc_callback,
                )
                with _live_mic_lock:
                    _live_mic_streams += 1
            except Exception as e:
                log.warning("mic stream failed at %dHz: %s — only system audio",
                            self._rate, e, exc_info=True)
                mic_stream = None
                mic_idx = None
                self._report_mic_problem(
                    "open_failed",
                    f"Не удалось открыть «{mic_name}» — пишется только звук "
                    f"собеседников. Переподключи микрофон и перезапусти запись.",
                )

        try:
            tap.start(include_pids=None)  # Тапаем все процессы (можно указать PID Chrome)
            if mic_stream:
                mic_stream.start()
                mc_last_t = time.monotonic()

            # Тайминг ведёт mic (если есть), иначе tap
            mic_dead_ticks = 0
            while self._recording:
                threading.Event().wait(0.1)
                # Mic перестал отдавать кадры (AirPods отключились посреди записи).
                # Тайминг вёл mic — без перехода на tap чанки перестали бы
                # сохраняться, а звук собеседников копился бы и терялся при stop.
                # Условие должно держаться ~1 с подряд: после общего стопа процесса
                # tap-reader может проснуться раньше mic-callback'а — это гонка
                # пробуждения, а не отвал mic.
                now = time.monotonic()
                if (mic_idx is not None and now - mc_last_t > MIC_SILENT_WARN_SEC
                        and now - tap_last_t < 5.0):
                    mic_dead_ticks += 1
                else:
                    mic_dead_ticks = 0
                if mic_dead_ticks >= 10:
                    log.warning("mic не отдаёт кадры %.0fс — переключаюсь на один системный звук",
                                now - mc_last_t)
                    # Остаток mic + соответствующий ему tap, чанками
                    while True:
                        with buf_lock:
                            mc_left = len(mc_buf)
                        if not mc_left:
                            break
                        flush_chunk()
                    mic_idx = None  # дальше tap ведёт тайминг и кормит спектр
                    self._report_mic_problem(
                        "no_frames",
                        f"Больше минуты от «{mic_name}» не приходит звук — похоже, "
                        f"микрофон отключился. Дальше пишется только звук собеседников; "
                        f"перезапусти запись, чтобы вернуть микрофон.",
                    )
                with buf_lock:
                    if mic_idx is not None:
                        frames_have = len(mc_buf) // mc_sample_size
                    else:
                        frames_have = len(tap_buf) // tap_sample_size
                if frames_have >= frames_per_chunk:
                    flush_chunk()

            # Финальный сброс при остановке (может быть < chunk_duration)
            flush_chunk(final=True)
        finally:
            # Mic закрываем до tap.stop() (тот может идти ~7 с) — чтобы к моменту,
            # когда stop() перестанет ждать, PortAudio-стрим уже был закрыт.
            if mic_stream is not None:
                try:
                    mic_stream.stop()
                    mic_stream.close()
                except Exception:
                    log.warning("не удалось закрыть mic stream", exc_info=True)
                finally:
                    with _live_mic_lock:
                        _live_mic_streams -= 1
            tap.stop()

    def _find_mac_mic(self, devices) -> tuple[Optional[int], int]:
        """Возвращает (index, channels) дефолтного микрофона на Mac.

        Исключает BlackHole (legacy) и любые tap-устройства (например,
        от audiotee aggregate device).
        """
        import sounddevice as sd

        def _is_real_input(d: dict) -> bool:
            name = d.get("name", "")
            if d.get("max_input_channels", 0) <= 0:
                return False
            if "BlackHole" in name:
                return False
            if "Tap" in name or "audiotee" in name.lower():
                return False
            return True

        # Default input — sd.default.device может быть int, list, или _InputOutputPair
        try:
            default_in = int(sd.default.device[0])
        except (TypeError, IndexError):
            try:
                default_in = int(sd.default.device)
            except (TypeError, ValueError):
                default_in = -1
        if default_in >= 0 and _is_real_input(devices[default_in]):
            return default_in, min(int(devices[default_in]["max_input_channels"]), 2)
        # Любой подходящий input
        for i, d in enumerate(devices):
            if _is_real_input(d):
                return i, min(int(d["max_input_channels"]), 2)
        return None, 1

    def _process_chunk(self, raw: bytes) -> None:
        import logging
        log = logging.getLogger(__name__)

        rms = _calc_rms(raw)
        duration_sec = len(raw) / (2 * self._channels * self._rate) if self._rate else 0
        is_silent = rms < config.SILENCE_THRESHOLD_RMS

        if not is_silent and not self._audio_active:
            self._audio_active = True
            if self.on_audio_started:
                self.on_audio_started()
        elif is_silent and self._audio_active:
            self._audio_active = False
            if self.on_audio_stopped:
                self.on_audio_stopped()

        if is_silent:
            log.info("chunk discarded: silent (RMS=%.1f < %d, %.2fs)",
                     rms, config.SILENCE_THRESHOLD_RMS, duration_sec)
            return

        idx = self._chunk_index
        self._chunk_index += 1
        path = self.session_dir / f"chunk_{idx:04d}.wav"
        _save_wav(path, raw, self._rate, self._channels, self._sample_width)
        log.info("chunk saved: %s (RMS=%.1f, %.2fs)", path.name, rms, duration_sec)

        if self.on_chunk_saved:
            self.on_chunk_saved(path, idx)

        if self._quality is not None:
            self._quality.submit(idx, path)
        else:
            self._executor.submit(_evaluate_quality, path, idx, self._note_quality)

    def _note_quality(self, idx: int, score: float) -> None:
        """Принимает оценку чанка; зовёт on_quality_low на серии плохих подряд.

        Один плохой чанк — норма: на обычной встрече таких 7%. Серия из
        QUALITY_LOW_CHUNKS подряд — шум или рвущийся звук. Тихий звук, клиппинг
        и тишину эта оценка не ловит (замер 24.12, см. config).

        «Подряд» — среди оценённых: когда worker отстаёт, часть чанков оценку не
        получает вовсе (QualityScorer.submit их пропускает), а отстаёт он как раз
        на плохом звуке. По соседним номерам серия тогда не складывалась никогда.
        """
        import logging
        log = logging.getLogger(__name__)
        log.debug("quality: chunk %d score=%.2f", idx, score)
        need = config.QUALITY_LOW_CHUNKS
        with self._quality_lock:
            self._quality_scores[idx] = score
            if score >= config.QUALITY_LOW_SCORE:
                return
            # Оценка соседнего чанка могла прийти позже — смотрим все серии с idx.
            scored = sorted(self._quality_scores)
            pos = scored.index(idx)
            in_series = any(
                all(self._quality_scores[i] < config.QUALITY_LOW_SCORE
                    for i in scored[first:first + need])
                for first in range(max(0, pos - need + 1), pos + 1)
                if first + need <= len(scored)
            )
            now = time.monotonic()
            recently = (self._last_quality_warn_t is not None
                        and now - self._last_quality_warn_t < QUALITY_WARN_COOLDOWN_SEC)
            # После остановки записи предупреждать поздно: оценка идёт с отставанием.
            if not in_series or recently or not self._recording:
                return
            self._last_quality_warn_t = now
        log.warning("низкое качество звука: %d чанков подряд с оценкой ниже %.2f "
                    "(последний — чанк %d, %.2f)",
                    need, config.QUALITY_LOW_SCORE, idx, score)
        if self.on_quality_low:
            try:
                self.on_quality_low(idx, score)
            except Exception:
                log.exception("on_quality_low callback failed")


def _mix_audio(lb: bytes, mc: bytes, lb_ch: int, mc_ch: int) -> bytes:
    """Mix loopback + mic (int16 PCM). Handles mono/stereo and length mismatch.

    На numpy, а не циклом: чанк сводится в потоке захвата, и на чистом Python
    10 секунд сводились ~0.2 с. Микрофон в это время не читался, PortAudio терял
    его кадры, и каждый чанк выходил на 0.27 с короче настоящего времени.
    """
    lb_frames = len(lb) // (2 * lb_ch)
    mc_frames = len(mc) // (2 * mc_ch)
    n_frames = max(lb_frames, mc_frames)
    if n_frames == 0:
        return b""
    # Более короткий поток дополняется тишиной. Сумма в int32: два int16 в сумме
    # выходят за int16, обрезать надо после сложения.
    mixed = np.zeros((n_frames, lb_ch), dtype=np.int32)
    mixed[:lb_frames] += np.frombuffer(
        lb, dtype="<i2", count=lb_frames * lb_ch).reshape(lb_frames, lb_ch)
    mc_samples = np.frombuffer(
        mc, dtype="<i2", count=mc_frames * mc_ch).reshape(mc_frames, mc_ch)
    # Каналу c loopback достаётся канал c микрофона, а если у микрофона их меньше —
    # последний.
    mixed[:mc_frames] += mc_samples[:, [min(c, mc_ch - 1) for c in range(lb_ch)]]
    return np.clip(mixed, -32768, 32767).astype("<i2").tobytes()


def _calc_rms(raw: bytes) -> float:
    count = len(raw) // 2
    if count == 0:
        return 0.0
    samples = np.frombuffer(raw, dtype="<i2", count=count).astype(np.float64)
    return float(np.sqrt(np.mean(samples * samples)))


def _save_wav(path: Path, raw: bytes, rate: int, channels: int, sampwidth: int) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(rate)
        wf.writeframes(raw)


def _evaluate_quality(path: Path, idx: int, callback: Optional[OnQualityLow]) -> None:
    """Оценивает качество чанка через whisper-tiny в потоке приложения (Mac).
    Не бросает исключений."""
    try:
        model = _get_quality_model()
        segments, _ = model.transcribe(
            str(path),
            language=config.WHISPER_LANGUAGE,
            word_timestamps=True,
        )
        scores: list[float] = []
        for seg in segments:
            if seg.words:
                scores.extend(w.probability for w in seg.words)

        score = sum(scores) / len(scores) if scores else 1.0

        if callback:
            callback(idx, score)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("оценка качества чанка %s не удалась", path, exc_info=True)


_quality_model = None
_quality_model_lock = threading.Lock()


def _get_quality_model():
    """Модель оценки качества на Mac. На Windows она живёт в quality_worker.py."""
    global _quality_model
    with _quality_model_lock:
        if _quality_model is None:
            if config.IS_MAC:
                import mlx_whisper as _mlx
                # Обёртка: приводим mlx_whisper к интерфейсу faster_whisper (transcribe → segments)
                _quality_model = _MlxQualityModel(_mlx)
    return _quality_model


class _MlxQualityModel:
    """Тонкая обёртка над mlx_whisper для оценки качества чанка на Mac."""

    def __init__(self, mlx_whisper_module) -> None:
        self._mlx = mlx_whisper_module

    def transcribe(self, path: str, language: str = "ru", word_timestamps: bool = False):
        # Общий с основной транскрипцией lock: два transcribe параллельно (например,
        # два чанка подряд при остановке записи) → SIGSEGV в decoding._main_loop.
        from app.transcription.mlx_whisper_backend import MLX_LOCK
        with MLX_LOCK:
            result = self._mlx.transcribe(
                path,
                path_or_hf_repo="mlx-community/whisper-tiny-mlx",
                language=language,
                word_timestamps=word_timestamps,
            )
        segments = [_MlxSegment(s) for s in result.get("segments", [])]
        return segments, result


class _MlxSegment:
    """Приводит сегмент mlx_whisper к интерфейсу faster_whisper."""

    def __init__(self, seg: dict) -> None:
        self.words = [
            _MlxWord(w) for w in seg.get("words", [])
        ] if seg.get("words") else []


class _MlxWord:
    def __init__(self, w: dict) -> None:
        self.probability = w.get("probability", 1.0)


def list_audio_sources() -> list[dict]:
    """
    Возвращает список доступных аудиоисточников.
    Каждый элемент: {"index": int, "name": str, "is_loopback": bool}
    """
    sources = []

    if config.IS_WINDOWS:
        try:
            import pyaudiowpatch as pyaudio
            pa = pyaudio.PyAudio()
            for i in range(pa.get_device_count()):
                dev = pa.get_device_info_by_index(i)
                if dev.get("maxInputChannels", 0) > 0:
                    sources.append({
                        "index": i,
                        "name": dev["name"],
                        "is_loopback": bool(dev.get("isLoopbackDevice")),
                    })
            pa.terminate()
        except Exception:
            pass

    elif config.IS_MAC:
        # На Mac системный звук захватывается через Core Audio Tap (mac_tap.py),
        # отдельные input-устройства больше не нужны. Список здесь — это только
        # реальные микрофоны для возможности явного выбора. BlackHole/audiotee
        # tap-устройства мы пропускаем как не-mic.
        try:
            import sounddevice as sd
            for i, dev in enumerate(sd.query_devices()):
                name = dev["name"]
                if dev["max_input_channels"] > 0 and "BlackHole" not in name and "Tap" not in name:
                    sources.append({
                        "index": i,
                        "name": name,
                        "is_loopback": False,
                    })
        except Exception:
            pass

    return sources
