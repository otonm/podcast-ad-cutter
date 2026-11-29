"""SilenceDetector — finds pauses in audio with ffmpeg's silencedetect filter."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from utils.ffmpeg import Ffmpeg

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# Calibration knobs (tune by ear): room tone sits well below -35 dB and pauses
# between sentences last at least 0.2 s.
_SILENCE_NOISE_DB = -35
_SILENCE_MIN_S = 0.2

_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+(?:[eE][-+]?\d+)?)")
_END_RE = re.compile(r"silence_end:\s*([\d.]+(?:[eE][-+]?\d+)?)")


def _parse_silences(stderr: str, duration_s: float) -> list[tuple[int, int]]:
    """Silence spans in ms from silencedetect's stderr.

    A span still open at the end of the file (no ``silence_end`` line) runs to
    ``duration_s``; a slightly negative start (encoder priming) is clamped to 0.
    """
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for line in stderr.splitlines():
        if m := _START_RE.search(line):
            start = max(0, round(float(m.group(1)) * 1000))
        elif (m := _END_RE.search(line)) and start is not None:
            spans.append((start, round(float(m.group(1)) * 1000)))
            start = None
    if start is not None:
        spans.append((start, round(duration_s * 1000)))
    return spans


async def _noop(_pct: float) -> None:
    pass


class SilenceDetector:
    """Runs one ``silencedetect`` pass over an audio file."""

    async def detect(self, guid: str, path: Path, duration_s: float) -> list[tuple[int, int]]:
        """Return the file's silence spans as ``(start_ms, end_ms)``, ordered.

        Raises:
            FfmpegError: If ffmpeg fails.

        """
        stderr = await Ffmpeg().run(
            ["-i", str(path), "-af", f"silencedetect=n={_SILENCE_NOISE_DB}dB:d={_SILENCE_MIN_S}", "-f", "null", "-"],
            on_progress=_noop,
            duration=duration_s,
        )
        spans = _parse_silences(stderr, duration_s)
        logger.debug(f"Episode '{guid}': {len(spans)} silence span(s) found")
        return spans
