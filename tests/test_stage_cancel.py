"""Закрытое окно этапа — отмена пользователем, а не ошибка обработки."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.processing.analysis import write_analysis_md  # noqa: E402
from app.processing.followup import write_followup_md  # noqa: E402
from app.processing.worker_control import PipelineCancelledError  # noqa: E402


def window_closed(*args, **kwargs):
    """Окно этапа закрыли кнопкой «Закрыть окно»: ответа нет."""
    return None


def test_closing_analysis_window_cancels_the_job(tmp_path):
    transcription = tmp_path / "t.md"
    transcription.write_text("**Спикер 1:** привет", encoding="utf-8")

    # PipelineCancelledError пайплайн превращает в откат статуса и строку INFO;
    # любое другое исключение уходит в лог как ERROR и в статус-окно как «Ошибка».
    with pytest.raises(PipelineCancelledError):
        write_analysis_md(
            path=tmp_path / "a.md", title="Встреча", started_at="2026-12-24T10:00:00",
            agenda="", transcription_path=transcription,
            prompt_path=tmp_path / "a_prompt.md", ask_claude=window_closed,
        )
    assert not (tmp_path / "a.md").exists()


def test_closing_followup_window_cancels_the_job(tmp_path):
    analysis = tmp_path / "a.md"
    analysis.write_text("# Анализ", encoding="utf-8")

    with pytest.raises(PipelineCancelledError):
        write_followup_md(
            path=tmp_path / "f.md", title="Встреча", started_at="2026-12-24T10:00:00",
            analysis_path=analysis,
            prompt_path=tmp_path / "f_prompt.md", ask_claude=window_closed,
        )
    assert not (tmp_path / "f.md").exists()
