"""Custom exceptions for podcast-ad-cutter."""

from __future__ import annotations


class PodcastAdCutterError(Exception):
    """Base exception for all podcast-ad-cutter errors."""


class ConfigError(PodcastAdCutterError):
    """Raised when configuration loading or validation fails."""


class AudioProbeError(PodcastAdCutterError):
    """Raised when ffprobe fails to extract audio metadata from a file."""


class FfmpegError(PodcastAdCutterError):
    """Raised when ffmpeg exits with a non-zero return code."""

    def __init__(self, message: str, stderr: str = "") -> None:
        detail = f"{message}\n{stderr.strip()}" if stderr.strip() else message
        super().__init__(detail)
        self.message = message
        self.stderr = stderr


class TranscriptionError(PodcastAdCutterError):
    """Raised when an STT transcription call fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class TopicExtractionError(PodcastAdCutterError):
    """Raised when a topic extraction LLM call fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AdDetectionError(PodcastAdCutterError):
    """Raised when an ad detection LLM call fails.

    ``cost`` is what the LLM calls made before the failure cost, so it can still be recorded.
    """

    def __init__(self, message: str, cost: float = 0.0) -> None:
        super().__init__(message)
        self.message = message
        self.cost = cost
