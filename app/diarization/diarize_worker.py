"""
Worker-процесс диаризации (subprocess).

Запускается дочерним процессом из pyannote_diarizer.py, чтобы изолировать
pyannote/PyTorch от ctranslate2 (faster-whisper). Оба пакета бандлят свой
cudnn64_9.dll; при совместной загрузке в одном процессе — stack corruption
(0xc0000409, BEX64) без Python-исключения.

Вход:  argv[1] = абсолютный путь к WAV-файлу
Выход: JSON-список [{speaker, start, end}, ...] в stdout
Логи:  в stderr (форвардятся в app.log родителем)
"""
import json
import logging
import sys
import time
import warnings
import wave
from pathlib import Path

# INFO, а не DEBUG: весь stderr worker'а родитель переписывает в app.log, и на DEBUG
# туда шли трейсбеки torio о ненайденном FFmpeg и трассировка httpcore — 13 тысяч
# строк за четыре месяца при трёх-четырёх своих строках на запуск.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    stream=sys.stderr,
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # INFO на каждый запрос к HF
log = logging.getLogger(__name__)

PIPELINE_REPO = "pyannote/speaker-diarization-community-1"


def _load_wav_as_tensor(path: Path):
    import numpy as np
    import torch

    with wave.open(str(path), "rb") as wf:
        n_channels  = wf.getnchannels()
        sample_width = wf.getsampwidth()
        frame_rate  = wf.getframerate()
        n_frames    = wf.getnframes()
        raw         = wf.readframes(n_frames)

    # numpy, а не struct.unpack: распаковка в tuple питоновских int на 2.4 ч
    # стерео 16 кГц заняла 26 с CPU и гигабайты RAM (17.12). Каналы сводим
    # прямо из int, а масштабируем на месте: astype + деление давали две
    # полноразмерные float32-копии стерео, пик ~4x размера файла вместо ~1x.
    if sample_width == 2:
        ints, scale = np.frombuffer(raw, dtype="<i2"), 1.0 / 32768.0
    elif sample_width == 4:
        ints, scale = np.frombuffer(raw, dtype="<i4"), 1.0 / 2147483648.0
    else:
        raise ValueError(f"Unsupported sample_width={sample_width}")

    if n_channels > 1:
        samples = ints.reshape(-1, n_channels).mean(axis=1, dtype=np.float32)
    else:
        samples = ints.astype(np.float32)
    samples *= scale

    return torch.from_numpy(samples).unsqueeze(0), frame_rate   # (1, samples), rate


# Что идёт ПОСЛЕ завершённого шага pyannote: hook зовётся по окончании шага,
# а показывать в статус-окне нужно текущий.
_NEXT_STEP = {
    "segmentation":         "эмбеддинги",
    "speaker_counting":     "эмбеддинги",
    "embeddings":           "кластеризация",
    "discrete_diarization": "сборка результата",
}
_STEP_LABELS = {"segmentation": "сегментация", "embeddings": "эмбеддинги"}
_LOG_NAMES = {"discrete_diarization": "clustering+reconstruct"}


def _emit_step(text: str) -> None:
    """STEP:<текст> в stderr — родитель показывает его в статус-окне."""
    print(f"STEP:{text}", file=sys.stderr, flush=True)


class _StepHook:
    """hook для pyannote: время каждого шага в лог, текущий шаг — родителю."""

    def __init__(self) -> None:
        self._mark = time.monotonic()
        self._pct: dict[str, int] = {}

    def __call__(self, step, artifact=None, file=None, total=None, completed=None) -> None:
        # Отображение прогресса не должно валить диаризацию на полчаса.
        try:
            self._report(step, total, completed)
        except Exception:
            log.exception("step hook failed (step=%s)", step)

    def _report(self, step, total, completed) -> None:
        if completed is not None:
            if not total:
                return
            pct = min(100, completed * 100 // total)
            if self._pct.get(step) != pct:
                self._pct[step] = pct
                _emit_step(f"{_STEP_LABELS.get(step, step)} {pct}%")
            return
        # Время шага включает паузу (NtSuspendProcess / SIGSTOP часы не останавливает).
        # Интервал до discrete_diarization — это кластеризация + сборка разметки.
        now = time.monotonic()
        log.info("step %s done in %.1f s", _LOG_NAMES.get(step, step), now - self._mark)
        self._mark = now
        if step in _NEXT_STEP:
            _emit_step(_NEXT_STEP[step])


EMBEDDING_BATCH_SIZE = 4
VRAM_FRACTION = 0.4


def _load_pipeline(Pipeline):
    """Грузит пайплайн из локального кэша HF; в сеть идёт, только если кэша нет.

    По имени репозитория from_pretrained на каждом запуске сверяет файлы с
    huggingface.co — пять HEAD-запросов, около 3 с, и диаризация зависит от того,
    доступен ли сейчас HF. Модель при этом давно лежит в кэше.
    """
    try:
        from huggingface_hub import snapshot_download
        return Pipeline.from_pretrained(
            snapshot_download(PIPELINE_REPO, local_files_only=True))
    except Exception:
        log.warning("пайплайн из локального кэша не загрузился — иду на huggingface.co",
                    exc_info=True)
    return Pipeline.from_pretrained(PIPELINE_REPO)


def main() -> None:
    if len(sys.argv) < 2:
        log.error("Usage: diarize_worker.py <wav_path>")
        sys.exit(1)

    wav_path = Path(sys.argv[1])
    if not wav_path.exists():
        log.error("WAV not found: %s", wav_path)
        sys.exit(1)

    # Импорт torch + pyannote сам по себе занимает ~30 с.
    _emit_step("загрузка модели")
    import torch

    if torch.cuda.is_available():
        free, total = torch.cuda.mem_get_info()
        log.info("VRAM free %.1f GB / %.1f GB", free / 1e9, total / 1e9)

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="torchcodec is not installed")
        warnings.filterwarnings("ignore", category=UserWarning, module="torio")
        from pyannote.audio import Pipeline

    log.info("loading pyannote pipeline...")
    pipeline = _load_pipeline(Pipeline)

    device = "cuda" if torch.cuda.is_available() else "cpu"
    pipeline.to(torch.device(device))
    # При батче эмбеддингов 8 и 32 (дефолт) cuDNN 9.10 / torch 2.8 выбирает алгоритм
    # свёртки с рабочей памятью ~8.7 ГБ. Запаса на 12 ГБ RTX 3060 это не оставляет:
    # когда VRAM занята чем-то ещё, драйвер сбрасывает её в системную RAM, GPU висит
    # на 100% при ~60 Вт, и диаризация 20–40 мин аудио тянется полчаса (29.10).
    # Батч 4 даёт пик 0.43 ГБ при той же скорости. Лимит доли VRAM — страховка от
    # смены эвристики cuDNN: план, которому не хватает памяти, cuDNN отбрасывает и
    # берёт следующий (замерено: батч 32 под лимитом — пик 1.6 ГБ, та же скорость).
    pipeline.embedding_batch_size = EMBEDDING_BATCH_SIZE
    if device == "cuda":
        torch.cuda.set_per_process_memory_fraction(VRAM_FRACTION)
    log.info("pyannote loaded on %s", device)

    _emit_step("чтение аудио")
    waveform, rate = _load_wav_as_tensor(wav_path)
    duration = waveform.shape[-1] / rate
    log.info("diarizing %.1f s ...", duration)

    audio  = {"waveform": waveform.cpu(), "sample_rate": rate}
    _emit_step("сегментация")
    result = pipeline(audio, hook=_StepHook())

    annotation = getattr(result, "speaker_diarization", result)
    segments = [
        {"speaker": speaker, "start": turn.start, "end": turn.end}
        for turn, _, speaker in annotation.itertracks(yield_label=True)
    ]
    segments.sort(key=lambda s: s["start"])
    log.info("done: %d segments", len(segments))
    if torch.cuda.is_available():
        log.info("VRAM peak allocated %.2f GB, reserved %.2f GB",
                 torch.cuda.max_memory_allocated() / 1e9, torch.cuda.max_memory_reserved() / 1e9)

    print(json.dumps(segments))


if __name__ == "__main__":
    main()
