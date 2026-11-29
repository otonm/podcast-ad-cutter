"""Tests for AdParser."""

from __future__ import annotations

import pytest

from components.ad_parser import AdParser, cut_share, extend_to_file_edges, snap_to_silence
from models.ad_detection import AdSegment, CutRange


def _seg(
    start: int,
    end: int,
    confidence: float = 0.9,
    sponsor: str = "Acme",
) -> AdSegment:
    return AdSegment(
        guid="ep-1", start_ms=start, end_ms=end,
        confidence=confidence, sponsor=sponsor, ad_topic="widgets",
        indices=[0, 1],
    )


def test_parse_empty_detections_returns_empty() -> None:
    parser = AdParser()
    assert parser.parse([], 0, 0.0) == []


def test_parse_single_detection() -> None:
    parser = AdParser()
    result = parser.parse([_seg(4500, 18000)], min_duration_ms=0, min_confidence=0.0)
    assert len(result) == 1
    assert isinstance(result[0], CutRange)
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 18000


def test_parse_consecutive_detections_merged() -> None:
    # gap = 18000 - 18000 = 0ms ≤ 10s → merge
    parser = AdParser()
    result = parser.parse(
        [_seg(4500, 18000), _seg(18000, 35000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 35000


# ---------------------------------------------------------------------------
# Time-gap boundary tests
# ---------------------------------------------------------------------------

def test_parse_gap_within_threshold_merges_all() -> None:
    # gaps: 0ms, 7000ms — both ≤ 10s → all merge into one
    parser = AdParser()
    result = parser.parse(
        [_seg(4500, 18000), _seg(18000, 35000), _seg(42000, 60000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 60000


def test_parse_gap_exceeds_threshold_stays_separate() -> None:
    # gap = 35000 - 18000 = 17000ms > 10s → 2 groups
    parser = AdParser()
    result = parser.parse(
        [_seg(4500, 18000), _seg(35000, 42000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 2
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 18000
    assert result[1].start_ms == 35000
    assert result[1].end_ms == 42000


def test_parse_gap_within_threshold_merges() -> None:
    # gap = 42000 - 35000 = 7000ms ≤ 10s → 1 group
    parser = AdParser()
    result = parser.parse(
        [_seg(18000, 35000), _seg(42000, 60000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 18000
    assert result[0].end_ms == 60000


def test_parse_gap_exactly_at_threshold_merges() -> None:
    # gap = 15000 - 5000 = 10000ms exactly → merge
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 5000), _seg(15000, 25000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 0
    assert result[0].end_ms == 25000


def test_parse_gap_one_ms_over_threshold_stays_separate() -> None:
    # gap = 15001 - 5000 = 10001ms > 10s → separate
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 5000), _seg(15001, 25001)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 2


# ---------------------------------------------------------------------------
# min_duration_ms filter tests
# ---------------------------------------------------------------------------

def test_parse_min_duration_filters_short_group() -> None:
    # 4500ms duration < 5000ms min → discarded
    parser = AdParser()
    assert parser.parse([_seg(0, 4500)], min_duration_ms=5000, min_confidence=0.0) == []


def test_parse_min_duration_keeps_qualifying_group() -> None:
    # 13500ms >= 5000ms → kept
    parser = AdParser()
    result = parser.parse([_seg(4500, 18000)], min_duration_ms=5000, min_confidence=0.0)
    assert len(result) == 1
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 18000


def test_parse_min_duration_zero_keeps_all() -> None:
    parser = AdParser()
    result = parser.parse([_seg(0, 4500)], min_duration_ms=0, min_confidence=0.0)
    assert len(result) == 1


def test_parse_min_duration_filters_some_groups() -> None:
    # gap = 18000 - 4500 = 13500ms > 10s → 2 groups
    # group 0: 4500ms < 10000ms → discarded
    # group 1: 17000ms >= 10000ms → kept
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 4500), _seg(18000, 35000)],
        min_duration_ms=10000, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 18000
    assert result[0].end_ms == 35000


# ---------------------------------------------------------------------------
# Confidence filter tests (new responsibility)
# ---------------------------------------------------------------------------

def test_parse_below_confidence_threshold_filtered() -> None:
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 30000, confidence=0.5)],
        min_duration_ms=0, min_confidence=0.7,
    )
    assert result == []


def test_parse_above_confidence_threshold_kept() -> None:
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 30000, confidence=0.9)],
        min_duration_ms=0, min_confidence=0.7,
    )
    assert len(result) == 1
    assert result[0] == CutRange(start_ms=0, end_ms=30000)


def test_parse_mixed_confidence_filters_partial() -> None:
    # Low-confidence seg filtered before grouping
    # After filter: only seg(20000, 40000) remains → 1 CutRange
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 15000, confidence=0.5), _seg(20000, 40000, confidence=0.9)],
        min_duration_ms=0, min_confidence=0.7,
    )
    assert len(result) == 1
    assert result[0].start_ms == 20000
    assert result[0].end_ms == 40000


def test_parse_unsorted_input_sorted_correctly() -> None:
    # Input out of order — parse must sort by start_ms
    parser = AdParser()
    result = parser.parse(
        [_seg(18000, 35000), _seg(4500, 18000)],
        min_duration_ms=0, min_confidence=0.0,
    )
    assert len(result) == 1
    assert result[0].start_ms == 4500
    assert result[0].end_ms == 35000


def test_parse_confidence_at_exact_threshold_kept() -> None:
    parser = AdParser()
    result = parser.parse(
        [_seg(0, 30000, confidence=0.7)],
        min_duration_ms=0, min_confidence=0.7,
    )
    assert len(result) == 1


def test_parse_returns_cut_range_not_ad_segment() -> None:
    parser = AdParser()
    result = parser.parse([_seg(0, 30000)], min_duration_ms=0, min_confidence=0.0)
    assert isinstance(result[0], CutRange)
    assert not hasattr(result[0], "confidence")
    assert not hasattr(result[0], "sponsor")


@pytest.mark.parametrize("confidence", [0.69, 0.0])
def test_parse_confidence_below_threshold_filtered_parametrized(confidence: float) -> None:
    parser = AdParser()
    assert parser.parse(
        [_seg(0, 30000, confidence=confidence)],
        min_duration_ms=0, min_confidence=0.7,
    ) == []


# ---------------------------------------------------------------------------
# snap_to_silence — silence (10_000, 11_000) has midpoint 10_500
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("cut", "silences", "want"), [
    (CutRange(9_000, 30_000), [(10_000, 11_000)], CutRange(10_500, 30_000)),    # start moves later
    (CutRange(12_000, 30_000), [(10_000, 11_000)], CutRange(10_500, 30_000)),   # start moves earlier
    (CutRange(5_000, 30_000), [(10_000, 11_000)], CutRange(5_000, 30_000)),     # 5.5 s away: no move
    (CutRange(5_000, 29_500), [(30_000, 31_000)], CutRange(5_000, 30_500)),     # end moves later
    (CutRange(5_000, 31_400), [(30_000, 31_000)], CutRange(5_000, 30_500)),     # end moves earlier
    (CutRange(9_800, 30_000), [(8_000, 9_000), (10_000, 11_000)], CutRange(10_500, 30_000)),  # nearest wins
    (CutRange(8_400, 30_000), [(10_000, 11_000)], CutRange(8_400, 30_000)),     # 2.1 s away: no move
])
def test_snap_to_silence(cut: CutRange, silences: list[tuple[int, int]], want: CutRange) -> None:
    assert snap_to_silence([cut], silences, total_ms=3_600_000) == [want]


def test_snap_never_moves_start_at_zero() -> None:
    assert snap_to_silence([CutRange(0, 30_000)], [(500, 1_000)], 3_600_000) == [CutRange(0, 30_000)]


def test_snap_never_moves_end_at_file_end() -> None:
    assert snap_to_silence([CutRange(100_000, 3_600_000)], [(3_598_000, 3_599_000)], 3_600_000) == [
        CutRange(100_000, 3_600_000)]


def test_snap_keeps_original_when_result_would_invert() -> None:
    # both edges are within reach of the same silence -> start == end -> unchanged
    assert snap_to_silence([CutRange(10_200, 10_900)], [(10_000, 11_000)], 3_600_000) == [
        CutRange(10_200, 10_900)]


def test_snap_without_silences_is_identity() -> None:
    cuts = [CutRange(10_000, 20_000), CutRange(50_000, 90_000)]  # away from the file edges
    assert snap_to_silence(cuts, [], 3_600_000) == cuts


def test_snap_handles_several_cuts_independently() -> None:
    cuts = [CutRange(9_000, 20_000), CutRange(39_000, 60_000)]
    silences = [(10_000, 11_000), (40_000, 41_000), (60_500, 61_500)]
    assert snap_to_silence(cuts, silences, 3_600_000) == [CutRange(10_500, 20_000), CutRange(40_500, 61_000)]


@pytest.mark.parametrize(("cut", "silences", "want"), [
    # start inside a long pause: snap to that pause's midpoint, not to the nearer midpoint of a
    # short pause next door (which would cut the 9.4-10.0 s speech)
    (CutRange(10_100, 60_000), [(9_000, 9_400), (10_000, 14_000)], CutRange(12_000, 60_000)),
    # end inside a pause: same rule (the 103.8 s pause would cut 103.0-103.8 s speech)
    (CutRange(50_000, 102_800), [(100_000, 103_000), (103_800, 104_100)], CutRange(50_000, 101_500)),
    # inside a pause whose midpoint is out of reach: already silent, stays put
    (CutRange(10_100, 60_000), [(9_000, 9_400), (10_000, 20_000)], CutRange(10_100, 60_000)),
])
def test_snap_edge_inside_a_pause_stays_in_it(
    cut: CutRange, silences: list[tuple[int, int]], want: CutRange,
) -> None:
    assert snap_to_silence([cut], silences, total_ms=3_600_000) == [want]


@pytest.mark.parametrize(("cut", "silences", "want"), [
    # pre-roll starting just after the file start runs from 0 (no show audio to protect there)
    (CutRange(300, 30_000), [(1_500, 1_900)], CutRange(0, 30_000)),
    (CutRange(2_000, 30_000), [], CutRange(0, 30_000)),
    (CutRange(2_001, 30_000), [], CutRange(2_001, 30_000)),
    # 5 s from the start but only 1 s of it is sound: still the file edge
    (CutRange(5_000, 30_000), [(0, 4_000)], CutRange(0, 30_000)),
    # post-roll followed only by silence (0.1 s of sound, then 5.9 s of pause) runs to the end
    (CutRange(3_500_000, 3_594_000), [(3_592_500, 3_592_800), (3_594_100, 3_600_000)],
     CutRange(3_500_000, 3_600_000)),
    (CutRange(3_500_000, 3_598_000), [], CutRange(3_500_000, 3_600_000)),
    (CutRange(3_500_000, 3_597_999), [], CutRange(3_500_000, 3_597_999)),
])
def test_snap_edges_near_the_file_edges_run_to_them(
    cut: CutRange, silences: list[tuple[int, int]], want: CutRange,
) -> None:
    assert snap_to_silence([cut], silences, total_ms=3_600_000) == [want]



# ---------------------------------------------------------------------------
# Sanity rules: position boost, file-edge extension by speech, cut share
# ---------------------------------------------------------------------------

_HOUR = 3_600_000


@pytest.mark.parametrize(("start", "end", "confidence", "episode_ms", "cut"), [
    (0, 60_000, 0.65, _HOUR, True),                     # pre-roll: 0.65 + 0.10 >= 0.70
    (1_800_000, 1_860_000, 0.65, _HOUR, False),         # mid-episode: no boost
    (3_530_000, 3_590_000, 0.66, _HOUR, True),          # post-roll: 0.66 + 0.05 >= 0.70
    (3_530_000, 3_590_000, 0.64, _HOUR, False),         # post-roll boost is smaller
    (0, 60_000, 0.65, None, False),                     # unknown episode length: no boost
])
def test_position_boost_applies_only_to_the_threshold(
    start: int, end: int, confidence: float, episode_ms: int | None, cut: bool,  # noqa: FBT001
) -> None:
    seg = _seg(start, end, confidence=confidence)
    result = AdParser().parse([seg], min_duration_ms=10_000, min_confidence=0.7, episode_ms=episode_ms)
    assert result == ([CutRange(start_ms=start, end_ms=end)] if cut else [])
    assert seg.confidence == confidence  # stored confidence unchanged


@pytest.mark.parametrize(("cuts", "speech", "want"), [
    # first cut 3 s in, nobody speaks before it -> starts at 0
    ([CutRange(3_000, 60_000)], [(70_000, 80_000)], [CutRange(0, 60_000)]),
    # speech before it -> unchanged
    ([CutRange(3_000, 60_000)], [(0, 2_000), (70_000, 80_000)], [CutRange(3_000, 60_000)]),
    # more than 5 s in -> unchanged
    ([CutRange(6_000, 60_000)], [(70_000, 80_000)], [CutRange(6_000, 60_000)]),
    # last cut ends 25 s before the end, nobody speaks after it -> runs to the end
    ([CutRange(3_000_000, 3_575_000)], [(3_560_000, 3_570_000)], [CutRange(3_000_000, _HOUR)]),
    # speech after it -> unchanged
    ([CutRange(3_000_000, 3_575_000)], [(3_580_000, 3_590_000)], [CutRange(3_000_000, 3_575_000)]),
    # 31 s before the end -> unchanged
    ([CutRange(3_000_000, 3_569_000)], [], [CutRange(3_000_000, 3_569_000)]),
    # only the first and last cuts are candidates
    ([CutRange(3_000, 60_000), CutRange(600_000, 700_000), CutRange(3_000_000, 3_575_000)], [(100_000, 110_000)],
     [CutRange(0, 60_000), CutRange(600_000, 700_000), CutRange(3_000_000, _HOUR)]),
    ([], [], []),
])
def test_extend_to_file_edges(cuts: list[CutRange], speech: list[tuple[int, int]], want: list[CutRange]) -> None:
    assert extend_to_file_edges(cuts, speech, _HOUR) == want


def test_cut_share_counts_overlaps_once() -> None:
    assert cut_share([CutRange(0, 900_000), CutRange(800_000, 1_200_000)], _HOUR) == pytest.approx(1 / 3)


def test_cut_share_of_nothing_is_zero() -> None:
    assert cut_share([], _HOUR) == 0.0


@pytest.mark.parametrize(("start", "end", "confidence", "cut"), [
    (120_000, 720_000, 0.62, False),          # 10 min starting in the pre-roll zone: not an ad slot
    (3_000_000, 3_590_000, 0.66, False),      # long span ending in the post-roll zone
    (60_000, 180_000, 0.62, True),            # 120 s pre-roll ad: still boosted
    (3_470_000, 3_590_000, 0.66, True),       # 120 s post-roll ad: still boosted
])
def test_position_boost_only_for_ad_length_detections(start: int, end: int, confidence: float, cut: bool) -> None:  # noqa: FBT001
    result = AdParser().parse([_seg(start, end, confidence=confidence)], min_duration_ms=10_000,
                              min_confidence=0.7, episode_ms=_HOUR)
    assert result == ([CutRange(start_ms=start, end_ms=end)] if cut else [])


@pytest.mark.parametrize(("confidence", "start", "end"), [
    (0.70, 0, 60_000),                 # 0.70 + 0.10 must reach 0.80 exactly
    (0.75, 3_540_000, 3_590_000),      # 0.75 + 0.05 must reach 0.80 exactly
])
def test_position_boost_reaches_an_exact_threshold(confidence: float, start: int, end: int) -> None:
    result = AdParser().parse([_seg(start, end, confidence=confidence)], min_duration_ms=10_000,
                              min_confidence=0.8, episode_ms=_HOUR)
    assert result == [CutRange(start_ms=start, end_ms=end)]
