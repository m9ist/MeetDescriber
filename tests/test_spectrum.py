"""Спектр записи: столбики считаются из любого буфера, который прислал захват."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ui.spectrum import N_BARS, SpectrumWidget  # noqa: E402


def test_bars_survive_buffer_that_is_not_whole_frames():
    """Пока системный звук молчит, захват шлёт моно-кадры микрофона, а спектр
    настроен на стерео: в буфере оказывается нечётное число семплов. Раньше на
    этом тик спектра падал с struct.error (11 раз в app.log за четыре месяца)."""
    widget = SpectrumWidget(root=None)
    widget.set_format(16000, 2)
    tone = (np.sin(np.arange(171) * 0.3) * 8000).astype("<i2").tobytes()

    widget.push_frame(tone)             # 171 семпл — не делится на 2 канала

    bars = widget._compute_bars()
    assert len(bars) == N_BARS
    assert max(bars) > 0
