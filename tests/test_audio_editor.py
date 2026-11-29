"""Tests for AudioEditor."""

from __future__ import annotations

import array
import asyncio
import math
import shutil
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from components.audio_editor import AudioEditor
from models.ad_detection import CutRange
from utils.exceptions import FfmpegError

PUB_DATE = datetime(2026, 3, 28, tzinfo=UTC)
TITLE = "My Episode"
FEED_SLUG = "my-podcast"
GUID = "ep-001"


def _make_editor(tmp_path: Path, file_type: str = "mp3", bitrate: str = "128k") -> AudioEditor:
    return AudioEditor(output_dir=tmp_path / "output", file_type=file_type, bitrate=bitrate)


def _seg(start_ms: int, end_ms: int) -> CutRange:
    return CutRange(start_ms=start_ms, end_ms=end_ms)


async def _ffmpeg_writes_output(args: list[str], **_kwargs: object) -> str:
    """Fake Ffmpeg.run that, like real ffmpeg, creates its output file (the last arg)."""
    Path(args[-1]).write_bytes(b"audio")
    return ""


@pytest.fixture
def editor(tmp_path: Path) -> AudioEditor:
    return _make_editor(tmp_path)


@pytest.fixture
def input_path(tmp_path: Path) -> Path:
    p = tmp_path / "ep.mp3"
    p.write_bytes(b"audio")
    return p


# ---------------------------------------------------------------------------
# No qualifying ads → return None
# ---------------------------------------------------------------------------

async def test_no_segments_returns_none(editor: AudioEditor, input_path: Path) -> None:
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        result = await editor.edit(GUID, input_path, [], FEED_SLUG, PUB_DATE, TITLE)
    assert result is None
    mock_cls.assert_not_called()


async def test_all_ads_returns_none(editor: AudioEditor, input_path: Path) -> None:
    """Single ad covering full audio → no keep segments → return None."""
    seg = _seg(0, 3600000)  # full hour
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        result = await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                                   total_duration_s=3600.0)
    assert result is None
    mock_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Qualifying ads → returns Path, calls ffmpeg
# ---------------------------------------------------------------------------

async def test_qualifying_segment_returns_path(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=_ffmpeg_writes_output)
        result = await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                                   total_duration_s=3600.0)
    assert result is not None
    assert result.suffix == ".mp3"


async def test_qualifying_segment_creates_output_dir(tmp_path: Path, input_path: Path) -> None:
    editor = _make_editor(tmp_path)
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=_ffmpeg_writes_output)
        result = await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                                   total_duration_s=3600.0)
    assert result is not None
    assert result.parent.is_dir()  # noqa: ASYNC240


async def test_qualifying_segment_uses_filter_complex(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    assert "-filter_complex" in args


async def test_filter_complex_contains_atrim(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    fc_idx = args.index("-filter_complex")
    assert "atrim" in args[fc_idx + 1]


async def test_filter_complex_contains_asetpts(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    fc_idx = args.index("-filter_complex")
    assert "asetpts=PTS-STARTPTS" in args[fc_idx + 1]


async def test_atrim_times_in_seconds(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)  # 60s to 90s
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    fc_idx = args.index("-filter_complex")
    fc_str = args[fc_idx + 1]
    assert "60.0" in fc_str
    assert "90.0" in fc_str


async def test_two_ads_produce_three_keep_segments(editor: AudioEditor, input_path: Path) -> None:
    segs = [_seg(60000, 90000), _seg(300000, 330000)]
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, segs, FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    fc_idx = args.index("-filter_complex")
    fc_str = args[fc_idx + 1]
    assert "concat=n=3" in fc_str


async def test_overlapping_segments_merged(editor: AudioEditor, input_path: Path) -> None:
    segs = [_seg(60000, 120000), _seg(90000, 150000)]  # overlapping
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, segs, FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    fc_idx = args.index("-filter_complex")
    fc_str = args[fc_idx + 1]
    # Merged into one ad → two keep segments
    assert "concat=n=2" in fc_str


async def test_idempotent_skip_returns_path(tmp_path: Path, input_path: Path) -> None:
    editor = _make_editor(tmp_path)
    seg = _seg(60000, 90000)
    # Pre-create output file
    from components.feed_publisher import FeedPublisher
    filename = FeedPublisher.episode_filename(PUB_DATE, TITLE, "mp3")
    dest = tmp_path / "output" / FEED_SLUG / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"already done")

    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        result = await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE)
    assert result == dest
    mock_cls.assert_not_called()


async def test_uses_mp3_codec(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    assert "libmp3lame" in args


async def test_uses_m4a_codec(tmp_path: Path, input_path: Path) -> None:
    editor = _make_editor(tmp_path, file_type="m4a")
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(side_effect=_ffmpeg_writes_output)
        mock_cls.return_value.run = mock_run
        await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                          total_duration_s=3600.0)
    args = mock_run.call_args[0][0]
    assert "aac" in args


async def test_ffmpeg_error_propagates(editor: AudioEditor, input_path: Path) -> None:
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(
            side_effect=FfmpegError("ffmpeg failed", stderr="bad input")
        )
        with pytest.raises(FfmpegError):
            await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                              total_duration_s=3600.0)


async def test_filename_uses_feed_publisher_format(editor: AudioEditor, input_path: Path) -> None:
    from components.feed_publisher import FeedPublisher
    seg = _seg(60000, 90000)
    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=_ffmpeg_writes_output)
        result = await editor.edit(GUID, input_path, [seg], FEED_SLUG, PUB_DATE, TITLE,
                                   total_duration_s=3600.0)
    expected_name = FeedPublisher.episode_filename(PUB_DATE, TITLE, "mp3")
    assert result is not None
    assert result.name == expected_name


async def test_on_progress_logs_at_complete(editor: AudioEditor) -> None:
    cb = AudioEditor._on_progress("ep-001")
    # 1.0 triggers the debug log branch
    await cb(1.0)
    # Other values are no-ops — just verify they don't raise
    await cb(0.5)



# ---------------------------------------------------------------------------
# Fades at cut junctions
# ---------------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def test_filter_complex_fades_both_sides_of_a_cut() -> None:
    fc, out = AudioEditor._build_filter_complex([(0.0, 4.0), (6.0, None)])
    assert fc == ("[0:a]atrim=0.0:4.0,asetpts=PTS-STARTPTS,afade=t=out:st=3.9:d=0.1[a0];"
                  "[0:a]atrim=6.0,asetpts=PTS-STARTPTS,afade=t=in:d=0.1[a1];"
                  "[a0][a1]concat=n=2:v=0:a=1[out]")
    assert out == "[out]"


def test_filter_complex_preroll_cut_fades_in_only() -> None:
    fc, _ = AudioEditor._build_filter_complex([(5.0, None)])
    assert fc == ("[0:a]atrim=5.0,asetpts=PTS-STARTPTS,afade=t=in:d=0.1[a0];"
                  "[a0]concat=n=1:v=0:a=1[out]")


def test_filter_complex_postroll_cut_fades_out_only() -> None:
    fc, _ = AudioEditor._build_filter_complex([(0.0, 50.0)])
    assert fc == ("[0:a]atrim=0.0:50.0,asetpts=PTS-STARTPTS,afade=t=out:st=49.9:d=0.1[a0];"
                  "[a0]concat=n=1:v=0:a=1[out]")


def test_filter_complex_short_middle_segment_clamps_fades() -> None:
    fc, _ = AudioEditor._build_filter_complex([(0.0, 4.0), (6.0, 6.15), (8.0, None)])
    assert ("[0:a]atrim=6.0:6.15,asetpts=PTS-STARTPTS,"
            "afade=t=in:d=0.075,afade=t=out:st=0.075:d=0.075[a1]") in fc


async def _ffmpeg(*args: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return out


def _rms(samples: array.array, start_s: float, end_s: float, rate: int) -> float:
    window = samples[int(start_s * rate):int(end_s * rate)]
    return math.sqrt(sum(x * x for x in window) / len(window))


@needs_ffmpeg
async def test_edit_real_ffmpeg_cut_duration_and_fade(tmp_path: Path) -> None:
    """ffmpeg accepts the graph, the cut removes exactly 2 s, and the junction is faded."""
    source = tmp_path / "in.flac"
    await _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=10", "-c:a", "flac", str(source))
    editor = AudioEditor(output_dir=tmp_path / "output", file_type="flac")

    out_path = await editor.edit(GUID, source, [_seg(4000, 6000)], FEED_SLUG, PUB_DATE, TITLE,
                                 total_duration_s=10.0)

    assert out_path is not None
    rate = 8000
    pcm = array.array("h", await _ffmpeg("-i", str(out_path), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"))
    assert len(pcm) / rate == pytest.approx(8.0, abs=0.01)
    assert _rms(pcm, 3.98, 4.02, rate) < 0.3 * _rms(pcm, 1.0, 2.0, rate)


# ---------------------------------------------------------------------------
# Atomic output: written to a hidden temp file, then renamed
# ---------------------------------------------------------------------------


async def test_edit_writes_to_temp_then_renames(tmp_path: Path, input_path: Path) -> None:
    editor = _make_editor(tmp_path)
    written: list[Path] = []

    async def fake_run(args: list[str], **_kwargs: object) -> str:
        out = Path(args[-1])
        written.append(out)
        out.write_bytes(b"cut audio")
        return ""

    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=fake_run)
        dest = await editor.edit(GUID, input_path, [_seg(60000, 90000)], FEED_SLUG, PUB_DATE, TITLE,
                                 total_duration_s=3600.0)

    assert dest is not None
    assert written == [dest.with_name("." + dest.name)]
    assert sorted(p.name for p in dest.parent.iterdir()) == [dest.name]
    assert dest.read_bytes() == b"cut audio"


async def test_edit_failure_leaves_no_output_file(tmp_path: Path, input_path: Path) -> None:
    """A crash mid-encode must not leave anything a later run would take for a finished file."""
    editor = _make_editor(tmp_path)

    async def failing_run(args: list[str], **_kwargs: object) -> str:
        Path(args[-1]).write_bytes(b"half")
        raise FfmpegError("ffmpeg exited with code 1")

    with patch("components.audio_editor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=failing_run)
        with pytest.raises(FfmpegError):
            await editor.edit(GUID, input_path, [_seg(60000, 90000)], FEED_SLUG, PUB_DATE, TITLE,
                              total_duration_s=3600.0)

    assert list((tmp_path / "output" / FEED_SLUG).iterdir()) == []
