"""Tests for AudioPreprocessor."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from components.audio_preprocessor import AudioPreprocessor
from utils.exceptions import FfmpegError
from utils.filenames import cache_stem

GUID = "ep-abc123"
INPUT_PATH = Path("/cache/ep-abc123.mp3")
DURATION = 120.0


@pytest.fixture
def cache_dir(tmp_path: Path) -> Path:
    """Return a cache directory path that does NOT yet exist."""
    return tmp_path / "cache"


@pytest.fixture
def preprocessor(cache_dir: Path) -> AudioPreprocessor:
    return AudioPreprocessor(cache_dir=cache_dir)


async def test_preprocess_returns_output_path(
    preprocessor: AudioPreprocessor, cache_dir: Path
) -> None:
    """Returns cache_dir/{guid}.mono.m4a on success."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=None)
        result = await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    assert result == cache_dir / f"{GUID}.mono.m4a"


async def test_preprocess_creates_cache_dir(
    preprocessor: AudioPreprocessor, cache_dir: Path
) -> None:
    """cache_dir is created automatically."""
    assert not cache_dir.exists()  # noqa: ASYNC240
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=None)
        await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    assert cache_dir.is_dir()  # noqa: ASYNC240


async def test_preprocess_correct_ffmpeg_args(
    preprocessor: AudioPreprocessor, cache_dir: Path
) -> None:
    """Ffmpeg.run() is called with the exact mono-AAC conversion arguments and duration."""
    expected_output = cache_dir / f"{GUID}.mono.m4a"
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(return_value=None)
        mock_cls.return_value.run = mock_run
        await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    call_args = mock_run.call_args
    assert call_args[0][0] == [
        "-i", str(INPUT_PATH),
        "-vn",
        "-ac", "1",
        "-c:a", "aac",
        "-b:a", "32k",
        "-map_metadata", "-1",
        "-y",
        str(expected_output),
    ]
    assert call_args[1]["duration"] == DURATION


async def test_preprocess_no_progress_callback(preprocessor: AudioPreprocessor) -> None:
    """on_progress=None works without error; Ffmpeg.run is still called."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=None)
        result = await preprocessor.preprocess(GUID, INPUT_PATH, DURATION, on_progress=None)

    assert result == preprocessor._cache_dir / f"{GUID}.mono.m4a"


async def test_preprocess_progress_start_and_end(
    preprocessor: AudioPreprocessor,
) -> None:
    """With a callback, on_progress(guid, 0.0) and on_progress(guid, 1.0) are called."""
    calls: list[tuple[str, float]] = []

    async def cb(guid: str, pct: float) -> None:
        calls.append((guid, pct))

    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        async def fake_run(
            args: list[str],
            on_progress: object = None,
            duration: object = None,
        ) -> None:
            if on_progress:
                await on_progress(0.0)  # type: ignore[operator]
                await on_progress(1.0)  # type: ignore[operator]

        mock_cls.return_value.run = fake_run
        await preprocessor.preprocess(GUID, INPUT_PATH, DURATION, on_progress=cb)

    assert (GUID, 0.0) in calls
    assert (GUID, 1.0) in calls


async def test_preprocess_progress_intermediate_forwarded(
    preprocessor: AudioPreprocessor,
) -> None:
    """Intermediate progress values from Ffmpeg are forwarded with the guid."""
    calls: list[tuple[str, float]] = []

    async def cb(guid: str, pct: float) -> None:
        calls.append((guid, pct))

    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        captured_wrapper: list[object] = []

        async def fake_run(
            args: list[str],
            on_progress: object = None,
            duration: object = None,
        ) -> None:
            if on_progress:
                captured_wrapper.append(on_progress)

        mock_cls.return_value.run = fake_run
        await preprocessor.preprocess(GUID, INPUT_PATH, DURATION, on_progress=cb)

    assert len(captured_wrapper) == 1
    wrapper = captured_wrapper[0]
    await wrapper(0.5)  # type: ignore[operator]
    assert (GUID, 0.5) in calls


async def test_preprocess_always_passes_callable_to_ffmpeg(
    preprocessor: AudioPreprocessor,
) -> None:
    """Ffmpeg.run() always receives a callable on_progress, even when preprocess gets None."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_run = AsyncMock(return_value=None)
        mock_cls.return_value.run = mock_run
        await preprocessor.preprocess(GUID, INPUT_PATH, DURATION, on_progress=None)

    call_kwargs = mock_run.call_args[1]
    assert callable(call_kwargs.get("on_progress"))


async def test_preprocess_raises_on_ffmpeg_error(
    preprocessor: AudioPreprocessor,
) -> None:
    """FfmpegError propagates out of preprocess()."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=FfmpegError("boom"))
        with pytest.raises(FfmpegError):
            await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)


async def test_preprocess_ffmpeg_error_does_not_call_progress(
    preprocessor: AudioPreprocessor,
) -> None:
    """When FfmpegError is raised, on_progress is not called."""
    cb = AsyncMock()

    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(side_effect=FfmpegError("boom"))
        with pytest.raises(FfmpegError):
            await preprocessor.preprocess(GUID, INPUT_PATH, DURATION, on_progress=cb)

    cb.assert_not_awaited()


async def test_preprocess_logs_error_on_ffmpeg_failure(
    preprocessor: AudioPreprocessor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ERROR log contains the guid; ffmpeg stderr is NOT in the ERROR log."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(
            side_effect=FfmpegError("ffmpeg exited with code 1", stderr="Conversion failed!")
        )
        with caplog.at_level(logging.ERROR, logger="components.audio_preprocessor"):
            with pytest.raises(FfmpegError):
                await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any(GUID in r.message for r in error_records)
    assert all("Conversion failed!" not in r.message for r in error_records)


async def test_preprocess_logs_stderr_at_debug_on_ffmpeg_failure(
    preprocessor: AudioPreprocessor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When FfmpegError carries stderr, the stderr text is logged at DEBUG."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(
            side_effect=FfmpegError("ffmpeg exited with code 1", stderr="Conversion failed!")
        )
        with caplog.at_level(logging.DEBUG, logger="components.audio_preprocessor"):
            with pytest.raises(FfmpegError):
                await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    debug_records = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("Conversion failed!" in r.message for r in debug_records)


async def test_preprocess_logs_debug_on_success(
    preprocessor: AudioPreprocessor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A debug log is emitted for a successfully preprocessed episode."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=None)
        with caplog.at_level(logging.DEBUG, logger="components.audio_preprocessor"):
            await preprocessor.preprocess(GUID, INPUT_PATH, DURATION)

    assert any(GUID in r.message for r in caplog.records)


@pytest.mark.parametrize("guid", ["tag:soundcloud,2010:tracks/123", "../../config/config"])
async def test_preprocess_output_stays_in_cache_dir_for_unsafe_guid(cache_dir: Path, guid: str) -> None:
    """A GUID is someone else's string: it must never pick the folder the file is written to."""
    with patch("components.audio_preprocessor.Ffmpeg") as mock_cls:
        mock_cls.return_value.run = AsyncMock(return_value=None)
        result = await AudioPreprocessor(cache_dir).preprocess(guid, INPUT_PATH, DURATION)

    assert result.parent == cache_dir
    assert result.name == f"{cache_stem(guid)}.mono.m4a"
    assert mock_cls.return_value.run.await_args.args[0][-1] == str(result)
