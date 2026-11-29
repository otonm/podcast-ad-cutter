"""AdParser — groups time-proximity ad segment detections into cut ranges."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from models.ad_detection import CutRange

if TYPE_CHECKING:
    from models.ad_detection import AdSegment

logger = logging.getLogger(__name__)

_GAP_THRESHOLD_MS = 10_000

# Farthest a cut edge moves to reach a pause; Whisper segment edges are off by up to a
# few seconds, a farther silence is probably a different pause. Calibration knob.
_MAX_SNAP_MS = 2_000


def snap_to_silence(
    cut_ranges: list[CutRange],
    silences_ms: list[tuple[int, int]],
    total_ms: int,
    max_shift_ms: int = _MAX_SNAP_MS,
) -> list[CutRange]:
    """Move each cut edge to the midpoint of a silence within ``max_shift_ms``.

    Cutting mid-pause leaves half a natural pause on each side.  An edge already inside
    a pause stays in it (that pause's midpoint if within reach, else unchanged); any
    other edge takes the nearest midpoint.  An edge with at most ``max_shift_ms`` of
    non-silent audio between it and the file start or end runs to it, so pre- and
    post-rolls are cut whole instead of leaving ad audio at the file edge.  A cut that would
    become empty or inverted is left unchanged.
    """
    midpoints = [(start + end) // 2 for start, end in silences_ms]

    def snap(edge: int) -> int:
        containing = next(((s, e) for s, e in silences_ms if s <= edge <= e), None)
        if containing is not None:
            target = (containing[0] + containing[1]) // 2
        else:
            target = min(midpoints, key=lambda m: abs(m - edge), default=edge)
        return target if abs(target - edge) <= max_shift_ms else edge

    def sound_ms(lo: int, hi: int) -> int:
        """Milliseconds of non-silent audio between ``lo`` and ``hi``."""
        silent = sum(max(0, min(e, hi) - max(s, lo)) for s, e in silences_ms)
        return max(0, hi - lo - silent)

    snapped = []
    for cut in cut_ranges:
        start = 0 if sound_ms(0, cut.start_ms) <= max_shift_ms else snap(cut.start_ms)
        end = total_ms if sound_ms(cut.end_ms, total_ms) <= max_shift_ms else snap(cut.end_ms)
        snapped.append(CutRange(start_ms=start, end_ms=end) if start < end else cut)
    return snapped


class AdParser:
    """Groups AdSegment objects into CutRange objects for audio editing.

    Receives already-stored :class:`~models.ad_detection.AdSegment` objects
    (which carry full detection metadata), applies confidence and duration
    filters, merges segments within :data:`_GAP_THRESHOLD_MS` of each other,
    and returns only the time ranges that ffmpeg needs to cut.
    """

    def parse(
        self,
        ad_segments: list[AdSegment],
        min_duration_ms: int,
        min_confidence: float,
    ) -> list[CutRange]:
        """Filter, group, and convert ad segments to cut ranges.

        Args:
            ad_segments: Stored ad segments with full detection metadata.
            min_duration_ms: Minimum merged group duration in milliseconds.
                Groups shorter than this are discarded.
            min_confidence: Minimum confidence score.  Segments below this
                threshold are excluded before grouping.

        Returns:
            List of :class:`~models.ad_detection.CutRange` objects ready for
            ffmpeg.  Empty list when no segments qualify.

        """
        if not ad_segments:
            logger.debug("No ad segments provided, returning empty list")
            return []

        qualifying = [s for s in ad_segments if s.confidence >= min_confidence]
        if not qualifying:
            logger.debug("All ad segments below confidence threshold, returning empty list")
            return []

        qualifying.sort(key=lambda s: s.start_ms)

        groups: list[list[AdSegment]] = []
        current_group: list[AdSegment] = [qualifying[0]]
        for seg in qualifying[1:]:
            gap = seg.start_ms - current_group[-1].end_ms
            if gap <= _GAP_THRESHOLD_MS:
                current_group.append(seg)
            else:
                groups.append(current_group)
                current_group = [seg]
        groups.append(current_group)
        logger.debug(f"Grouped {len(qualifying)} qualifying segments into {len(groups)} group(s)")

        result = []
        for group in groups:
            start_ms = min(s.start_ms for s in group)
            end_ms = max(s.end_ms for s in group)
            if end_ms - start_ms < min_duration_ms:
                logger.debug(
                    f"Ad group discarded: duration {end_ms - start_ms}ms < min {min_duration_ms}ms"
                )
                continue
            result.append(CutRange(start_ms=start_ms, end_ms=end_ms))

        logger.debug(f"Parsed {len(result)} cut range(s): {result}")
        return result
