"""AdParser — groups time-proximity ad segment detections into cut ranges."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from models.ad_detection import CutRange

if TYPE_CHECKING:
    from models.ad_detection import AdSegment

logger = logging.getLogger(__name__)

_GAP_THRESHOLD_MS = 10_000

# Calibration knobs. Pre-/post-rolls are the most common ad slots, so a detection there
# needs a little less confidence to be cut (stored confidence is unchanged).
_PRE_ROLL_SHARE, _PRE_ROLL_BOOST = 0.05, 0.10
_POST_ROLL_SHARE, _POST_ROLL_BOOST = 0.95, 0.05
_BOOST_MAX_MS = 120_000  # only ad-length detections are boosted, not long spans that touch a zone
# A first cut this close to the file start / last cut this close to the end, with nobody
# speaking in between, runs to the file edge (a music-only remnant of the pre-/post-roll).
_LEADING_GAP_MS = 5_000
_TRAILING_GAP_MS = 30_000


def _threshold_confidence(seg: AdSegment, episode_ms: int | None) -> float:
    """Confidence compared with ``min_confidence``: boosted for ad-length pre-/post-rolls.

    A detection longer than ``_BOOST_MAX_MS`` is never boosted, so a long low-confidence
    span (e.g. intro plus self-promotion) cannot ride the boost into a cut.
    """
    if episode_ms is None or seg.end_ms - seg.start_ms > _BOOST_MAX_MS:
        return seg.confidence
    if seg.start_ms <= _PRE_ROLL_SHARE * episode_ms:
        return round(seg.confidence + _PRE_ROLL_BOOST, 4)
    if seg.end_ms >= _POST_ROLL_SHARE * episode_ms:
        return round(seg.confidence + _POST_ROLL_BOOST, 4)
    return seg.confidence


def extend_to_file_edges(
    cut_ranges: list[CutRange], speech_ms: list[tuple[int, int]], total_ms: int,
) -> list[CutRange]:
    """Run the first cut to 0 and the last to ``total_ms`` when only non-speech separates them.

    The first cut must start within ``_LEADING_GAP_MS`` of the file start with no transcript
    segment starting before it; the last must end within ``_TRAILING_GAP_MS`` of the end with
    no transcript segment ending after it.
    """
    if not cut_ranges:
        return []
    cuts = list(cut_ranges)
    first = min(range(len(cuts)), key=lambda i: cuts[i].start_ms)
    if cuts[first].start_ms <= _LEADING_GAP_MS and not any(s < cuts[first].start_ms for s, _ in speech_ms):
        cuts[first] = CutRange(start_ms=0, end_ms=cuts[first].end_ms)
    last = max(range(len(cuts)), key=lambda i: cuts[i].end_ms)
    if total_ms - cuts[last].end_ms <= _TRAILING_GAP_MS and not any(e > cuts[last].end_ms for _, e in speech_ms):
        cuts[last] = CutRange(start_ms=cuts[last].start_ms, end_ms=total_ms)
    return cuts


def cut_share(cut_ranges: list[CutRange], total_ms: int) -> float:
    """Share of the episode the cuts remove, counting overlapping cuts once."""
    removed, reach = 0, 0
    for cut in sorted(cut_ranges, key=lambda c: c.start_ms):
        start = max(cut.start_ms, reach)
        if cut.end_ms > start:
            removed += cut.end_ms - start
        reach = max(reach, cut.end_ms)
    return removed / total_ms if total_ms else 0.0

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
        episode_ms: int | None = None,
    ) -> list[CutRange]:
        """Filter, group, and convert ad segments to cut ranges.

        Args:
            ad_segments: Stored ad segments with full detection metadata.
            min_duration_ms: Minimum merged group duration in milliseconds.
                Groups shorter than this are discarded.
            min_confidence: Minimum confidence score.  Segments below this
                threshold are excluded before grouping.
            episode_ms: Episode length; when given, segments in the pre-roll (first 5 %)
                or post-roll (last 5 %) get a small boost for the threshold check only.

        Returns:
            List of :class:`~models.ad_detection.CutRange` objects ready for
            ffmpeg.  Empty list when no segments qualify.

        """
        if not ad_segments:
            logger.debug("No ad segments provided, returning empty list")
            return []

        qualifying = [s for s in ad_segments if _threshold_confidence(s, episode_ms) >= min_confidence]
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
