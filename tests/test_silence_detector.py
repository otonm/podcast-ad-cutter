"""Tests for SilenceDetector."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from components.silence_detector import SilenceDetector, _parse_silences
from utils.exceptions import FfmpegError

_TWO_LINES = (
    "[silencedetect @ 0x55] silence_start: 12.5\n"
    "[silencedetect @ 0x55] silence_end: 13.25 | silence_duration: 0.75\n"
)


def test_parse_silences_pairs_start_and_end() -> None:
    assert _parse_silences(_TWO_LINES, 60.0) == [(12500, 13250)]


def test_parse_silences_several_spans_in_order() -> None:
    stderr = _TWO_LINES + (
        "[silencedetect @ 0x55] silence_start: 30\n"
        "[silencedetect @ 0x55] silence_end: 31.002 | silence_duration: 1.002\n"
    )
    assert _parse_silences(stderr, 60.0) == [(12500, 13250), (30000, 31002)]


def test_parse_silences_open_span_runs_to_file_end() -> None:
    assert _parse_silences("[silencedetect @ 0x1] silence_start: 59.8\n", 60.0) == [(59800, 60000)]


def test_parse_silences_clamps_negative_start() -> None:
    stderr = (
        "[silencedetect @ 0x1] silence_start: -0.0213\n"
        "[silencedetect @ 0x1] silence_end: 0.4 | silence_duration: 0.4213\n"
    )
    assert _parse_silences(stderr, 60.0) == [(0, 400)]


def test_parse_silences_ignores_other_lines() -> None:
    assert _parse_silences("Input #0, mp3, from 'x.mp3':\n  Duration: 00:01:00.00\n", 60.0) == []


async def test_detect_runs_silencedetect_with_thresholds(tmp_path: Path) -> None:
    with patch("components.silence_detector.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=_TWO_LINES)
        spans = await SilenceDetector().detect("g", tmp_path / "in.mp3", 60.0)
    args = mock_cls.return_value.run.await_args.args[0]
    assert args == ["-i", str(tmp_path / "in.mp3"), "-af", "silencedetect=n=-35dB:d=0.2", "-f", "null", "-"]
    assert spans == [(12500, 13250)]


async def test_detect_propagates_ffmpeg_error(tmp_path: Path) -> None:
    with patch("components.silence_detector.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=FfmpegError("boom", stderr=""))
        with pytest.raises(FfmpegError):
            await SilenceDetector().detect("g", tmp_path / "in.mp3", 60.0)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_detect_real_ffmpeg_finds_inserted_silence(tmp_path: Path) -> None:
    source = tmp_path / "in.flac"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-f", "lavfi",
        "-i", "aevalsrc='if(between(t,5,6),0,0.5*sin(2*PI*440*t))':d=10", str(source),
    )
    assert await proc.wait() == 0

    spans = await SilenceDetector().detect("g", source, 10.0)

    assert len(spans) == 1
    assert spans[0][0] == pytest.approx(5000, abs=30)
    assert spans[0][1] == pytest.approx(6000, abs=30)


def test_parse_silences_reads_exponent_notation() -> None:
    """ffmpeg 5.1 (the Docker image's apt ffmpeg) prints times with %.6g, e.g. 2.26757e-05."""
    stderr = (
        "[silencedetect @ 0x1] silence_start: 2.26757e-05\n"
        "[silencedetect @ 0x1] silence_end: 0.4 | silence_duration: 0.399977\n"
        "[silencedetect @ 0x1] silence_start: 1.2e+03\n"
        "[silencedetect @ 0x1] silence_end: 1.2005E+03 | silence_duration: 0.5\n"
    )
    assert _parse_silences(stderr, 3600.0) == [(0, 400), (1_200_000, 1_200_500)]
