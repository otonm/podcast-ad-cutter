"""Tests for AdDetector."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import time
from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest

from components.ad_detector import AdDetector, _drop_covered_detections, _make_windows
from components.ad_parser import AdParser
from models.ad_detection import (
    AdDetectionCost,
    AdDetectionResponseSchema,
    AdSegment,
    AdSegmentDetection,
    CutRange,
)
from models.topic import TopicExtraction
from models.transcription import TranscriptionSegment
from utils.exceptions import AdDetectionError

_SEGMENTS = [
    TranscriptionSegment(guid="ep-1", start_ms=0, end_ms=4500, text="Welcome to the show."),
    TranscriptionSegment(guid="ep-1", start_ms=4500, end_ms=18000, text="Today's sponsor is Acme."),
    TranscriptionSegment(guid="ep-1", start_ms=18000, end_ms=35000, text="Use code PODCAST for 20% off."),
    TranscriptionSegment(guid="ep-1", start_ms=35000, end_ms=42000, text="Let's talk about AI today."),
    TranscriptionSegment(guid="ep-1", start_ms=42000, end_ms=50000, text="Quick break."),
    TranscriptionSegment(guid="ep-1", start_ms=50000, end_ms=58000, text="Acme makes great widgets."),
    TranscriptionSegment(guid="ep-1", start_ms=58000, end_ms=66000, text="Visit acme.com today."),
    TranscriptionSegment(guid="ep-1", start_ms=66000, end_ms=74000, text="Back to AI."),
]

_TOPIC = TopicExtraction(
    guid="ep-1",
    podcast="Tech Talk",
    title="AI Episode",
    topic="Hosts discuss AI advances.",
    hosts="Alice, Bob",
    show="Tech Talk",
)

_VALID_DETECTIONS = json.dumps({"ads": [
    {"indices": [1, 2], "confidence": 0.95, "sponsor": "Acme", "ad_topic": "discount code"},
    {"indices": [5, 6, 7], "confidence": 0.99, "sponsor": "Acme", "ad_topic": "promo offer"},
]})

_EMPTY_DETECTIONS = json.dumps({"ads": []})


def _make_response(
    content: str = _VALID_DETECTIONS,
    response_cost: float | None = 0.002,
    reasoning_content: str | None = None,
    reasoning: str | None = None,
) -> MagicMock:
    msg = MagicMock()
    msg.content = content
    msg.reasoning_content = reasoning_content
    msg.reasoning = reasoning
    choice = MagicMock()
    choice.message = msg
    resp = MagicMock()
    resp.choices = [choice]
    resp._hidden_params = {"response_cost": response_cost}
    return resp


def _make_detector(
    provider: str = "openai",
    model: str = "gpt-4o-mini",
    api_key: str = "sk-test",
    max_retries: int = 3,
    context_window: int | None = None,
) -> AdDetector:
    return AdDetector(
        provider=provider,
        model=model,
        api_key=api_key,
        max_retries=max_retries,
        context_window=context_window,
    )


@pytest.fixture(autouse=True)
def _mock_supports_reasoning() -> Generator[None, None, None]:
    with patch("components.ad_detector.litellm.supports_reasoning", return_value=True):
        yield


@pytest.fixture
def detector() -> AdDetector:
    return _make_detector()


# ---------------------------------------------------------------------------
# Result structure
# ---------------------------------------------------------------------------

async def test_detect_returns_result_tuple(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)):
        guid, detections, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert guid == "ep-1"
    assert isinstance(detections, list)
    assert isinstance(cost, AdDetectionCost)


async def test_detect_populates_detection_fields(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)):
        _, detections, _ = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert len(detections) == 2
    assert isinstance(detections[0], AdSegmentDetection)
    assert detections[0].indices == [1, 2]
    assert detections[0].confidence == pytest.approx(0.95)
    assert detections[0].sponsor == "Acme"
    assert detections[0].ad_topic == "discount code"


async def test_detect_empty_array_returns_empty_list(detector: AdDetector) -> None:
    mock_resp = _make_response(content=_EMPTY_DETECTIONS)
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)):
        _, detections, _ = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert detections == []


async def test_detect_cost_record(detector: AdDetector) -> None:
    mock_resp = _make_response(response_cost=0.005)
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.provider == "openai"
    assert cost.model == "gpt-4o-mini"
    assert cost.cost == pytest.approx(0.005)


# ---------------------------------------------------------------------------
# topic_extraction=None
# ---------------------------------------------------------------------------

async def test_detect_with_none_topic_uses_placeholder(detector: AdDetector) -> None:
    mock_resp = _make_response(content=_EMPTY_DETECTIONS)
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, None)
    msgs = mock_call.call_args.kwargs["messages"]
    system_content = next(m["content"] for m in msgs if m["role"] == "system")
    assert "unknown" in system_content


async def _system_prompt(detector: AdDetector, **kwargs: object) -> str:
    mock_resp = _make_response(content=_EMPTY_DETECTIONS)
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC, **kwargs)
    msgs = mock_call.call_args.kwargs["messages"]
    return next(m["content"] for m in msgs if m["role"] == "system")


async def test_detect_puts_topic_context_in_system_prompt(detector: AdDetector) -> None:
    system_content = await _system_prompt(detector)
    assert "Tech Talk" in system_content
    assert "Alice, Bob" in system_content
    assert "Hosts discuss AI advances." in system_content


async def test_detect_puts_episode_title_and_description_in_system_prompt(detector: AdDetector) -> None:
    """Show notes often list the episode's sponsors; the detector must see them."""
    system_content = await _system_prompt(
        detector,
        episode_title="Episode 42: Robots",
        description="This episode is sponsored by Acme and Globex.",
    )
    assert "Episode 42: Robots" in system_content
    assert "This episode is sponsored by Acme and Globex." in system_content


async def test_detect_without_title_or_description_leaks_no_none(detector: AdDetector) -> None:
    system_content = await _system_prompt(detector, episode_title=None, description=None)
    assert "None" not in system_content


# ---------------------------------------------------------------------------
# Model ID construction
# ---------------------------------------------------------------------------

async def test_openai_uses_bare_model_id() -> None:
    det = _make_detector(provider="openai", model="gpt-4o-mini")
    mock_resp = _make_response()
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await det.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["model"] == "gpt-4o-mini"


async def test_non_openai_uses_provider_slash_model() -> None:
    det = _make_detector(provider="groq", model="llama-3.1-8b-instant")
    mock_resp = _make_response()
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await det.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["model"] == "groq/llama-3.1-8b-instant"


# ---------------------------------------------------------------------------
# acompletion parameters
# ---------------------------------------------------------------------------

async def test_detect_passes_api_key(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["api_key"] == "sk-test"


async def test_detect_segment_format_in_user_message(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    msgs = mock_call.call_args.kwargs["messages"]
    user_content = next(m["content"] for m in msgs if m["role"] == "user")
    assert "[0][0][4500]" in user_content
    assert "[1][4500][18000]" in user_content


async def test_detect_passes_reasoning_effort_string_when_supported(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["reasoning_effort"] == "high"


async def test_detect_omits_reasoning_when_model_unsupported(caplog: pytest.LogCaptureFixture) -> None:
    mock_resp = _make_response()
    with (
        patch("components.ad_detector.litellm.supports_reasoning", return_value=False),
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)) as mock_call,
        caplog.at_level(logging.WARNING, logger="components.ad_detector"),
    ):
        await _make_detector().detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["reasoning_effort"] is None
    assert any("does not support reasoning" in r.message for r in caplog.records)


async def test_detect_does_not_pass_thinking_param(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "thinking" not in mock_call.call_args.kwargs


# ---------------------------------------------------------------------------
# Cost extraction
# ---------------------------------------------------------------------------

async def test_cost_uses_hidden_params_when_positive(detector: AdDetector) -> None:
    mock_resp = _make_response(response_cost=0.007)
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.cost == pytest.approx(0.007)


async def test_cost_falls_back_to_completion_cost(detector: AdDetector) -> None:
    mock_resp = _make_response(response_cost=0.0)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        patch("utils.llm.litellm.completion_cost", return_value=0.003),
    ):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.cost == pytest.approx(0.003)


async def test_cost_returns_zero_when_completion_cost_raises(detector: AdDetector) -> None:
    mock_resp = _make_response(response_cost=None)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        patch("utils.llm.litellm.completion_cost", side_effect=Exception("no pricing")),
    ):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.cost == 0.0


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------

async def test_acompletion_exception_raises_ad_detection_error(detector: AdDetector) -> None:
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=RuntimeError("API down"))),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message


async def test_malformed_json_raises_ad_detection_error(detector: AdDetector) -> None:
    mock_resp = _make_response(content="not json at all")
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message


async def test_non_list_json_raises_ad_detection_error(detector: AdDetector) -> None:
    mock_resp = _make_response(content=json.dumps({"ads": "not_a_list"}))
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message


async def test_json_missing_keys_raises_ad_detection_error(detector: AdDetector) -> None:
    mock_resp = _make_response(content=json.dumps({"ads": [{"indices": [1, 2]}]}))
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message


async def test_indices_not_list_raises_ad_detection_error(detector: AdDetector) -> None:
    """When 'indices' is not a list (e.g. a single int), parse must raise TypeError -> AdDetectionError."""
    payload = json.dumps({"ads": [
        {"indices": 1, "confidence": 0.9, "sponsor": "Acme", "ad_topic": "promo"},
    ]})
    mock_resp = _make_response(content=payload)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message


# ---------------------------------------------------------------------------
# Retry loop
# ---------------------------------------------------------------------------

async def test_detect_succeeds_on_first_attempt_calls_once(detector: AdDetector) -> None:
    mock_resp = _make_response()
    with patch(
        "components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 1


async def test_detect_retries_on_malformed_json_then_succeeds(detector: AdDetector) -> None:
    bad_resp = _make_response(content="not json", response_cost=0.001)
    good_resp = _make_response(content=_VALID_DETECTIONS, response_cost=0.002)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[bad_resp, good_resp]),
    ) as mock_call:
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 2
    assert cost.cost == pytest.approx(0.003)


async def test_detect_raises_after_max_retries_exhausted(detector: AdDetector) -> None:
    bad_resp = _make_response(content="still not json")
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(return_value=bad_resp),
        ) as mock_call,
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 3
    assert "ep-1" in exc_info.value.message


async def test_detect_api_failure_does_not_retry(detector: AdDetector) -> None:
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(side_effect=RuntimeError("network error")),
        ) as mock_call,
        pytest.raises(AdDetectionError),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 1


async def test_detect_cost_accumulates_across_retries(detector: AdDetector) -> None:
    bad_resp = _make_response(content="bad", response_cost=0.001)
    good_resp = _make_response(content=_VALID_DETECTIONS, response_cost=0.005)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[bad_resp, good_resp]),
    ):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.cost == pytest.approx(0.006)


async def test_detect_api_failure_on_retry_raises_ad_detection_error(detector: AdDetector) -> None:
    bad_resp = _make_response(content="not json at all")
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(side_effect=[bad_resp, RuntimeError("network error on retry")]),
        ),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert "ep-1" in exc_info.value.message




async def test_cost_handles_type_error_in_float_conversion(detector: AdDetector) -> None:
    resp = _make_response(response_cost=None)
    resp._hidden_params = {"response_cost": "not-a-float-and-not-none"}
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=resp)),
        patch("utils.llm.litellm.completion_cost", return_value=0.001),
    ):
        _, _, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert cost.cost == pytest.approx(0.001)


def _make_truncated_response(response_cost: float = 0.001) -> MagicMock:
    """Simulate a response where the model ran out of tokens (finish_reason='length')."""
    resp = _make_response(content="", response_cost=response_cost)
    resp.choices[0].finish_reason = "length"
    return resp


def _make_bad_request_error(message: str) -> litellm.BadRequestError:
    return litellm.BadRequestError(message=message, model="groq/model", llm_provider="groq")


# ---------------------------------------------------------------------------
# BadRequestError / json_validate_failed retry
# ---------------------------------------------------------------------------

async def test_finish_reason_length_retries_without_reasoning(detector: AdDetector) -> None:
    """finish_reason=length on first attempt retries without reasoning and succeeds."""
    truncated = _make_truncated_response(response_cost=0.001)
    good_resp = _make_response(content=_VALID_DETECTIONS, response_cost=0.002)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[truncated, good_resp]),
    ) as mock_call:
        _, detections, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 2
    assert len(detections) == 2
    assert cost.cost == pytest.approx(0.003)


async def test_finish_reason_length_exhausted_raises(detector: AdDetector) -> None:
    """finish_reason=length on every attempt raises AdDetectionError after max_retries."""
    truncated = _make_truncated_response()
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(side_effect=[truncated, truncated, truncated]),
        ) as mock_call,
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 3
    assert "ep-1" in exc_info.value.message


async def test_json_validate_failed_retries_without_schema(detector: AdDetector) -> None:
    """json_validate_failed on first attempt retries and succeeds on second."""
    err = _make_bad_request_error("GroqException - json_validate_failed")
    good_resp = _make_response(content=_VALID_DETECTIONS, response_cost=0.002)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[err, good_resp]),
    ) as mock_call:
        _, detections, _ = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 2
    assert len(detections) == 2


async def test_json_validate_failed_exhausted_raises(detector: AdDetector) -> None:
    """json_validate_failed on every attempt raises AdDetectionError after max_retries."""
    err = _make_bad_request_error("GroqException - json_validate_failed")
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(side_effect=[err, err, err]),
        ) as mock_call,
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 3
    assert "ep-1" in exc_info.value.message


async def test_non_json_validate_bad_request_raises_immediately(detector: AdDetector) -> None:
    """A BadRequestError that is NOT json_validate_failed raises immediately without retrying."""
    err = _make_bad_request_error("invalid_api_key")
    with (
        patch(
            "components.ad_detector.litellm.acompletion",
            new=AsyncMock(side_effect=err),
        ) as mock_call,
        pytest.raises(AdDetectionError),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 1


async def test_json_validate_failed_after_parse_fail_then_succeeds(detector: AdDetector) -> None:
    """Parse failure on attempt 0, json_validate_failed on attempt 1, success on attempt 2."""
    bad_parse_resp = _make_response(content="not json", response_cost=0.001)
    err = _make_bad_request_error("GroqException - json_validate_failed")
    good_resp = _make_response(content=_VALID_DETECTIONS, response_cost=0.003)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[bad_parse_resp, err, good_resp]),
    ) as mock_call:
        _, detections, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 3
    assert len(detections) == 2
    assert cost.cost == pytest.approx(0.004)  # 0.001 + 0.003 (schema err has no cost)


# ---------------------------------------------------------------------------
# Single-index retry
# ---------------------------------------------------------------------------

def _single_index_response(response_cost: float = 0.001) -> MagicMock:
    """Response containing an ad block with only one index."""
    content = json.dumps({"ads": [
        {"indices": [2], "confidence": 0.9, "sponsor": "Acme", "ad_topic": "promo"},
    ]})
    return _make_response(content=content, response_cost=response_cost)


def _multi_index_response(response_cost: float = 0.002) -> MagicMock:
    """Response containing ad blocks with multiple indices."""
    return _make_response(content=_VALID_DETECTIONS, response_cost=response_cost)


async def test_single_index_detection_retries_once(detector: AdDetector) -> None:
    """When a detection has only one index, one additional retry is issued."""
    single = _single_index_response(response_cost=0.001)
    multi = _multi_index_response(response_cost=0.002)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[single, multi]),
    ) as mock_call:
        _, detections, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 2
    assert detections[0].indices == [1, 2]
    assert cost.cost == pytest.approx(0.003)


async def test_single_index_retry_appends_specific_prompt(detector: AdDetector) -> None:
    """The retry message for single-index results must reference 'indices'."""
    single = _single_index_response()
    multi = _multi_index_response()
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[single, multi]),
    ) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    retry_msgs = mock_call.call_args_list[1].kwargs["messages"]
    user_msgs = [m["content"] for m in retry_msgs if m["role"] == "user"]
    assert any("indices" in m for m in user_msgs)


async def test_single_index_retry_not_repeated(detector: AdDetector) -> None:
    """If second response still has a single-index block, it is accepted without further retrying."""
    single1 = _single_index_response(response_cost=0.001)
    single2 = _single_index_response(response_cost=0.002)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(side_effect=[single1, single2]),
    ) as mock_call:
        _, detections, cost = await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 2
    assert detections[0].indices == [2]
    assert cost.cost == pytest.approx(0.003)


async def test_single_index_no_retry_on_last_attempt(detector: AdDetector) -> None:
    """With max_retries=1, a single-index result is returned immediately without retrying."""
    det = _make_detector(max_retries=1)
    single = _single_index_response(response_cost=0.001)
    with patch(
        "components.ad_detector.litellm.acompletion",
        new=AsyncMock(return_value=single),
    ) as mock_call:
        _, detections, _ = await det.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.await_count == 1
    assert detections[0].indices == [2]


# ---------------------------------------------------------------------------
# LLM reasoning logging
# ---------------------------------------------------------------------------

_INBOUNDS_DETECTIONS = json.dumps({"ads": [
    {"indices": [1, 2], "confidence": 0.95, "sponsor": "Acme", "ad_topic": "discount code"},
]})


async def test_log_llm_reasoning_emits_debug_when_present(
    detector: AdDetector,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When reasoning_content is set, a DEBUG message containing the reasoning is logged."""
    mock_resp = _make_response(
        content=_INBOUNDS_DETECTIONS,
        reasoning_content="Segment 1 mentions a sponsor discount code — this is an ad.",
    )
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        caplog.at_level(logging.DEBUG, logger="components.ad_detector"),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert any(
        "Segment 1 mentions a sponsor discount code" in r.message
        for r in caplog.records
    )


async def test_log_llm_reasoning_silent_when_absent(
    detector: AdDetector,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When reasoning_content is None, no reasoning DEBUG message is logged."""
    mock_resp = _make_response(content=_INBOUNDS_DETECTIONS, reasoning_content=None)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        caplog.at_level(logging.DEBUG, logger="components.ad_detector"),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert not any("LLM reasoning" in r.message for r in caplog.records)


async def test_log_llm_reasoning_falls_back_to_reasoning_field(
    detector: AdDetector,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When reasoning_content is None but reasoning is set, reasoning is still logged."""
    mock_resp = _make_response(
        content=_INBOUNDS_DETECTIONS,
        reasoning_content=None,
        reasoning="Segment 1 has a promo code.",
    )
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        caplog.at_level(logging.DEBUG, logger="components.ad_detector"),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert any(
        "Segment 1 has a promo code." in r.message
        for r in caplog.records
    )


# ---------------------------------------------------------------------------
# Detection summary logging
# ---------------------------------------------------------------------------

async def test_log_detection_summary_logs_each_detection(
    detector: AdDetector,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After successful parse, one DEBUG line per detection is logged with key fields."""
    mock_resp = _make_response(content=_INBOUNDS_DETECTIONS)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        caplog.at_level(logging.DEBUG, logger="components.ad_detector"),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    ad_logs = [r.message for r in caplog.records if r.message.startswith("AD ")]
    assert len(ad_logs) == 1
    assert "[1, 2]" in ad_logs[0]
    assert "4500ms" in ad_logs[0]
    assert "35000ms" in ad_logs[0]
    assert "95%" in ad_logs[0]
    assert "Acme" in ad_logs[0]
    assert "discount code" in ad_logs[0]


async def test_log_detection_summary_logs_non_ad_indices(
    detector: AdDetector,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After successful parse, non-ad segment indices are logged."""
    mock_resp = _make_response(content=_INBOUNDS_DETECTIONS)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        caplog.at_level(logging.DEBUG, logger="components.ad_detector"),
    ):
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    non_ad_logs = [r.message for r in caplog.records if "Non-ad segment" in r.message]
    assert len(non_ad_logs) == 1
    # _SEGMENTS has 8 segments (0-7); detection covers [1,2]
    assert non_ad_logs[0].endswith("[0, 3, 4, 5, 6, 7]")


# ---------------------------------------------------------------------------
# Context window: no upfront truncation by default
# ---------------------------------------------------------------------------



async def test_no_truncation_when_context_window_not_set() -> None:
    """When context_window is None (default), token_counter is never called."""
    det = AdDetector(provider="openai", model="gpt-4o-mini", api_key="sk")
    mock_resp = _make_response()
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=mock_resp)),
        patch("components.ad_detector.litellm.token_counter") as mock_counter,
    ):
        await det.detect("ep-1", _SEGMENTS, _TOPIC)
    mock_counter.assert_not_called()




# ---------------------------------------------------------------------------
# Context window: reactive truncation on ContextWindowExceededError
# ---------------------------------------------------------------------------

def _make_context_window_error() -> litellm.ContextWindowExceededError:
    return litellm.ContextWindowExceededError(
        message="Input too long",
        model="gpt-4o-mini",
        llm_provider="openai",
    )












# ---------------------------------------------------------------------------
# User params from config (models.ad_detection.params)
# ---------------------------------------------------------------------------

async def test_ad_detector_user_params_override_defaults() -> None:
    det = AdDetector("groq", "m", "k", params={"temperature": 0.0, "max_tokens": 500})
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=_make_response())) as mock_call:
        await det.detect("ep-1", _SEGMENTS, _TOPIC)
    kwargs = mock_call.call_args.kwargs
    assert kwargs["temperature"] == 0.0
    assert kwargs["max_tokens"] == 500
    assert kwargs["model"] == "groq/m"


async def test_ad_detector_defaults_without_params(detector: AdDetector) -> None:
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=_make_response())) as mock_call:
        await detector.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["temperature"] == 0.3
    assert "max_tokens" not in mock_call.call_args.kwargs


async def test_ad_detector_user_reasoning_effort_survives_reasoning_downgrade() -> None:
    det = AdDetector("groq", "m", "k", params={"reasoning_effort": "low"})
    with (
        patch("components.ad_detector.litellm.supports_reasoning", return_value=False),
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(return_value=_make_response())) as mock_call,
    ):
        await det.detect("ep-1", _SEGMENTS, _TOPIC)
    assert mock_call.call_args.kwargs["reasoning_effort"] == "low"


# ---------------------------------------------------------------------------
# Windowing
# ---------------------------------------------------------------------------

def _seg(start_ms: int, end_ms: int, text: str = "x") -> TranscriptionSegment:
    return TranscriptionSegment(guid="ep-1", start_ms=start_ms, end_ms=end_ms, text=text)


def _minute_segments(n: int) -> list[TranscriptionSegment]:
    return [_seg(i * 60_000, (i + 1) * 60_000, f"seg {i}") for i in range(n)]


def test_make_windows_empty_transcript() -> None:
    assert _make_windows([], 600_000, 180_000) == []


def test_make_windows_shorter_than_one_window() -> None:
    assert _make_windows(_minute_segments(9), 600_000, 180_000) == [range(9)]


def test_make_windows_25_minutes() -> None:
    # windows start at 0, 7, 14, 21 min; the 21-min window reaches the last segment (24)
    assert _make_windows(_minute_segments(25), 600_000, 180_000) == [
        range(10), range(7, 17), range(14, 24), range(21, 25)]


def test_make_windows_no_redundant_tail_window() -> None:
    # 10 one-minute segments fit exactly in the first window: no second call
    assert _make_windows(_minute_segments(10), 600_000, 180_000) == [range(10)]


def test_make_windows_segment_longer_than_window() -> None:
    # segment 1 runs 60 s -> 1000 s; window 2 is [420 s, 1020 s) and holds only segment 2
    segs = [_seg(0, 60_000), _seg(60_000, 1_000_000), _seg(1_000_000, 1_060_000)]
    assert _make_windows(segs, 600_000, 180_000) == [range(2), range(2, 3)]


def test_make_windows_skips_gap_without_empty_window() -> None:
    # nothing starts between 2 min and 30 min: no empty window is produced
    segs = [_seg(0, 60_000), _seg(60_000, 120_000), _seg(1_800_000, 1_860_000)]
    assert _make_windows(segs, 600_000, 180_000) == [range(2), range(2, 3)]


@pytest.mark.parametrize("n", [1, 11, 17, 60, 137])
def test_make_windows_covers_every_index_and_overlaps(n: int) -> None:
    windows = _make_windows(_minute_segments(n), 600_000, 180_000)
    assert sorted({i for w in windows for i in w}) == list(range(n))
    for prev, nxt in itertools.pairwise(windows):
        assert nxt.start > prev.start
        assert nxt.start < prev.stop  # consecutive windows overlap


def _d(indices: list[int], confidence: float, sponsor: str = "") -> AdSegmentDetection:
    return AdSegmentDetection(indices=indices, confidence=confidence, sponsor=sponsor, ad_topic="")


def test_covered_detection_with_lower_or_equal_confidence_is_dropped() -> None:
    # window A saw only the start of the ad that window B saw whole
    assert _drop_covered_detections([_d([8, 9], 0.9), _d([8, 9, 10, 11], 0.9)]) == [_d([8, 9, 10, 11], 0.9)]


def test_covered_detection_with_higher_confidence_is_kept() -> None:
    """A low-confidence wide span must not swallow a confident narrow one, nor the reverse.

    AdParser applies min_confidence to each and only then joins what survives.
    """
    wide, narrow = _d(list(range(40, 51)), 0.3), _d(list(range(46, 51)), 0.95)
    assert _drop_covered_detections([wide, narrow]) == [wide, narrow]


def test_partially_overlapping_detections_are_both_kept() -> None:
    # joined at cut time by AdParser, after its confidence filter
    assert _drop_covered_detections([_d([3, 4, 5], 0.6, "A"), _d([5, 6, 7], 0.9, "B")]) == [
        _d([3, 4, 5], 0.6, "A"), _d([5, 6, 7], 0.9, "B")]


def test_exact_duplicate_is_kept_once() -> None:
    assert _drop_covered_detections([_d([2, 3], 0.9, "A"), _d([2, 3], 0.9, "A")]) == [_d([2, 3], 0.9, "A")]


def test_adjacent_and_repeated_ads_are_kept() -> None:
    dets = [_d([3, 4], 0.9, "A"), _d([5, 6], 0.9, "B"), _d([40, 41], 0.9, "A")]
    assert _drop_covered_detections(dets) == dets


def test_coverage_uses_index_spans() -> None:
    # [1, 9] covers segments 1..9 in time, so [5] lies inside it
    assert _drop_covered_detections([_d([5], 0.6), _d([1, 9], 0.8)]) == [_d([1, 9], 0.8)]


def test_drop_covered_sorts_and_dedupes_indices() -> None:
    assert _drop_covered_detections([_d([7, 5, 5, 6], 0.8)])[0].indices == [5, 6, 7]


def test_drop_covered_orders_by_first_index() -> None:
    assert [d.indices for d in _drop_covered_detections([_d([20, 21], 0.9), _d([2, 3], 0.9)])] == [[2, 3], [20, 21]]



# ---------------------------------------------------------------------------
# Windowed detect()
# ---------------------------------------------------------------------------

def _sent_indices(messages: list[dict[str, str]]) -> list[int]:
    """Segment indices in a call's window (its first user message)."""
    window = next(m["content"] for m in messages if m["role"] == "user")
    return [int(i) for i in re.findall(r"^\[(\d+)\]\[", window, re.MULTILINE)]


def _ads(*index_lists: list[int]) -> str:
    return json.dumps({"ads": [
        {"indices": idx, "confidence": 0.9, "sponsor": "Acme", "ad_topic": "promo"} for idx in index_lists
    ]})


def _scripted(script: dict[int, list[object]] | None = None, cost: float = 0.002):
    """acompletion fake answering by the first segment index of the call's window.

    Each script entry is a queue of replies (JSON text or an exception to raise);
    windows without a script, or with an exhausted queue, get no ads.
    Returns (fake, calls) where calls lists the sent indices of every call.
    """
    queues = {k: list(v) for k, v in (script or {}).items()}
    calls: list[list[int]] = []

    async def fake(**kwargs: object) -> MagicMock:
        sent = _sent_indices(kwargs["messages"])  # type: ignore[arg-type]
        calls.append(sent)
        queue = queues.get(sent[0]) if sent else None
        reply = queue.pop(0) if queue else _EMPTY_DETECTIONS
        if isinstance(reply, Exception):
            raise reply
        return _make_response(content=reply, response_cost=cost)  # type: ignore[arg-type]

    return fake, calls


async def _detect(segments, script=None, detector=None, **patches):  # noqa: ANN001, ANN202
    fake, calls = _scripted(script)
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)):
        result = await (detector or _make_detector()).detect("ep-1", segments, _TOPIC)
    return result, calls


async def test_detect_short_transcript_makes_one_call_with_all_segments() -> None:
    _, calls = await _detect(_SEGMENTS)
    assert calls == [list(range(8))]


async def test_detect_long_transcript_one_call_per_window() -> None:
    _, calls = await _detect(_minute_segments(25))
    assert calls == [list(range(10)), list(range(7, 17)), list(range(14, 24)), list(range(21, 25))]


@pytest.mark.parametrize("n", [11, 60, 137])
async def test_detect_every_segment_is_sent_at_least_once(n: int) -> None:
    _, calls = await _detect(_minute_segments(n))
    assert sorted({i for c in calls for i in c}) == list(range(n))


async def test_detect_window_header_names_range_and_time() -> None:
    fake, _ = _scripted()
    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)) as mock_call:
        await _make_detector().detect("ep-1", _minute_segments(25), _TOPIC)
    user = next(m["content"] for m in mock_call.call_args_list[1].kwargs["messages"] if m["role"] == "user")
    assert user.startswith("Segments 7-16 of 25 (7:00-17:00 of the episode):")


async def test_detect_merges_ad_straddling_window_boundary() -> None:
    (_, detections, _), _ = await _detect(_minute_segments(25), {0: [_ads([8, 9])], 7: [_ads([8, 9, 10, 11])]})
    assert [d.indices for d in detections] == [[8, 9, 10, 11]]


async def test_detect_clips_indices_outside_window() -> None:
    (_, detections, _), _ = await _detect(_minute_segments(25), {0: [_ads([8, 9, 10], [30, 31])]})
    assert [d.indices for d in detections] == [[8, 9]]


async def test_detect_cost_sums_all_windows() -> None:
    (_, _, cost), calls = await _detect(_minute_segments(25))
    assert len(calls) == 4
    assert cost.cost == pytest.approx(0.008)


async def test_detect_retry_is_scoped_to_failing_window() -> None:
    (_, detections, cost), calls = await _detect(_minute_segments(25), {7: ["not json", _ads([10, 11])]})
    assert [c[0] for c in calls] == [0, 7, 7, 14, 21]
    assert [d.indices for d in detections] == [[10, 11]]
    assert cost.cost == pytest.approx(0.010)


async def test_detect_raises_when_any_window_fails() -> None:
    with pytest.raises(AdDetectionError) as exc_info:
        await _detect(_minute_segments(25), {0: [_ads([2, 3])], 14: ["not json"] * 3})
    assert "ep-1" in exc_info.value.message


async def test_detect_empty_transcript_makes_no_call() -> None:
    (guid, detections, cost), calls = await _detect([])
    assert (guid, detections, cost.cost, calls) == ("ep-1", [], 0.0, [])


async def test_context_overflow_splits_window_instead_of_truncating() -> None:
    calls: list[list[int]] = []

    async def fake(**kwargs: object) -> MagicMock:
        sent = _sent_indices(kwargs["messages"])  # type: ignore[arg-type]
        calls.append(sent)
        if len(sent) > 6:
            raise _make_context_window_error()
        return _make_response(content=_EMPTY_DETECTIONS)

    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)):
        _, detections, _ = await _make_detector().detect("ep-1", _minute_segments(25), _TOPIC)
    answered = [c for c in calls if len(c) <= 6]
    assert sorted({i for c in answered for i in c}) == list(range(25))
    assert detections == []


async def test_context_overflow_split_still_finds_ad_across_halves() -> None:
    """An ad cut in two by a split is reported by both halves and cut as one."""
    async def fake(**kwargs: object) -> MagicMock:
        sent = _sent_indices(kwargs["messages"])  # type: ignore[arg-type]
        if len(sent) > 6:
            raise _make_context_window_error()
        return _make_response(content=_ads([i for i in sent if 3 <= i <= 7]) if 3 in sent or 7 in sent
                              else _EMPTY_DETECTIONS)

    with patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)):
        _, detections, _ = await _make_detector().detect("ep-1", _minute_segments(9), _TOPIC)
    assert [d.indices for d in detections] == [[3, 4], [4, 5, 6, 7]]
    segments = _minute_segments(9)
    ad_segments = [
        AdSegment(guid="ep-1", start_ms=segments[d.indices[0]].start_ms, end_ms=segments[d.indices[-1]].end_ms,
                  confidence=d.confidence, sponsor=d.sponsor, ad_topic=d.ad_topic, indices=d.indices)
        for d in detections
    ]
    # the two halves' reports become one cut over segments 3-7
    assert AdParser().parse(ad_segments, min_duration_ms=10_000, min_confidence=0.7) == [
        CutRange(start_ms=180_000, end_ms=480_000)]


async def test_context_window_config_pre_splits_windows() -> None:
    det = _make_detector(context_window=1000)  # budget 1000 - 512 = 488 tokens → at most 2 segments

    def tokens(model: str, messages: list[dict[str, str]]) -> int:  # noqa: ARG001
        return 200 * len(_sent_indices(messages))

    fake, calls = _scripted()
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector.litellm.token_counter", side_effect=tokens),
    ):
        await det.detect("ep-1", _minute_segments(25), _TOPIC)
    assert max(len(c) for c in calls) <= 2
    assert sorted({i for c in calls for i in c}) == list(range(25))


async def test_context_overflow_on_single_segment_raises() -> None:
    fake, _ = _scripted({0: [_make_context_window_error()] * 5})
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await _make_detector().detect("ep-1", _minute_segments(1), _TOPIC)
    assert "ep-1" in exc_info.value.message


async def test_detect_logs_each_window(caplog: pytest.LogCaptureFixture) -> None:
    fake, _ = _scripted({7: [_ads([8, 9])]})
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        caplog.at_level(logging.INFO, logger="components.ad_detector"),
    ):
        await _make_detector().detect("ep-1", _minute_segments(25), _TOPIC)
    window_logs = [r.message for r in caplog.records if "window " in r.message]
    assert window_logs == [
        "Ad detection 'ep-1': window 1/4 segments 0-9: 0 ad(s)",
        "Ad detection 'ep-1': window 2/4 segments 7-16: 1 ad(s)",
        "Ad detection 'ep-1': window 3/4 segments 14-23: 0 ad(s)",
        "Ad detection 'ep-1': window 4/4 segments 21-24: 0 ad(s)",
    ]


def _rate_limit_error() -> litellm.RateLimitError:
    return litellm.RateLimitError(message="Rate limit reached: tokens per minute", llm_provider="groq", model="m")


async def test_rate_limited_call_waits_and_resends() -> None:
    """Back-to-back windows can hit a tokens-per-minute limit; the call waits and is resent."""
    fake, calls = _scripted({0: [_rate_limit_error(), _rate_limit_error(), _ads([2, 3])]})
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector.asyncio.sleep", new=AsyncMock()) as mock_sleep,
    ):
        _, detections, _ = await _make_detector(max_retries=1).detect("ep-1", _minute_segments(5), _TOPIC)
    assert [c.args[0] for c in mock_sleep.await_args_list] == [15, 30]
    assert len(calls) == 3  # waits do not use up max_retries=1
    assert [d.indices for d in detections] == [[2, 3]]


async def test_rate_limit_that_persists_fails_detection() -> None:
    fake, _ = _scripted({0: [_rate_limit_error()] * 4})
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector.asyncio.sleep", new=AsyncMock()) as mock_sleep,
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await _make_detector().detect("ep-1", _minute_segments(5), _TOPIC)
    assert [c.args[0] for c in mock_sleep.await_args_list] == [15, 30, 60]
    assert "ep-1" in exc_info.value.message



async def test_low_confidence_overlap_does_not_widen_the_cut() -> None:
    """A low-confidence detection overlapping a confident one must not widen the cut.

    Window 2 rates segments 8-12 at 0.3 (self-promo + sponsor) and 10-12 at 0.95; window 1
    rates 8-9 at 0.3. With min_confidence 0.7 only segments 10-12 may be cut.
    """
    def ad(indices: list[int], confidence: float) -> dict[str, object]:
        return {"indices": indices, "confidence": confidence, "sponsor": "", "ad_topic": ""}

    segments = _minute_segments(25)
    (_, kept, _), _ = await _detect(segments, {
        0: [json.dumps({"ads": [ad([8, 9], 0.3)]})],
        7: [json.dumps({"ads": [ad(list(range(8, 13)), 0.3), ad([10, 11, 12], 0.95)]})],
    })
    ad_segments = [
        AdSegment(guid="ep-1", start_ms=segments[d.indices[0]].start_ms, end_ms=segments[d.indices[-1]].end_ms,
                  confidence=d.confidence, sponsor=d.sponsor, ad_topic=d.ad_topic, indices=d.indices)
        for d in kept
    ]
    cuts = AdParser().parse(ad_segments, min_duration_ms=10_000, min_confidence=0.7)
    assert cuts == [CutRange(start_ms=600_000, end_ms=780_000)]


async def test_description_html_is_stripped_in_prompt(detector: AdDetector) -> None:
    system_content = await _system_prompt(
        detector, description="<p>Sponsored by <b>Acme</b> &amp; Globex.</p>\n\n<p>Links</p>"
    )
    assert "Sponsored by Acme & Globex. Links" in system_content
    assert "<b>" not in system_content


async def test_long_description_keeps_start_and_end_within_bound(detector: AdDetector) -> None:
    """Show notes can be many KB and are sent with every window; sponsor lists often sit at the end."""
    base = await _system_prompt(detector, description="x")
    system_content = await _system_prompt(detector, description="START " + "word " * 5000 + "Sponsors: Acme END")
    assert "START" in system_content
    assert "Sponsors: Acme END" in system_content
    assert len(system_content) - len(base) <= 3_100


async def test_prompt_too_large_for_context_window_fails_without_any_call() -> None:
    det = _make_detector(context_window=1000)
    fake, calls = _scripted()
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector.litellm.token_counter", return_value=5000) as mock_counter,
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await det.detect("ep-1", _minute_segments(25), _TOPIC)
    assert calls == []
    assert mock_counter.call_count == 1  # fails before splitting anything
    assert "context_window" in exc_info.value.message


async def test_single_segment_over_budget_is_never_sent() -> None:
    det = _make_detector(context_window=1000)  # budget 488 tokens

    def tokens(model: str, messages: list[dict[str, str]]) -> int:  # noqa: ARG001
        sent = _sent_indices(messages)
        return 100 * len(sent) + (2000 if 3 in sent else 0)

    fake, calls = _scripted()
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector.litellm.token_counter", side_effect=tokens),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await det.detect("ep-1", _minute_segments(25), _TOPIC)
    assert all(3 not in c for c in calls)
    assert "ep-1" in exc_info.value.message
    assert exc_info.value.cost == pytest.approx(0.002 * len(calls))  # windows sent before the failure


async def test_failed_detection_reports_cost_of_calls_already_made() -> None:
    """Windows 1-2 succeed (0.002 each), window 3 fails all 3 attempts (0.002 each)."""
    with pytest.raises(AdDetectionError) as exc_info:
        await _detect(_minute_segments(25), {14: ["not json"] * 3})
    assert exc_info.value.cost == pytest.approx(0.010)


async def test_cost_of_attempts_before_a_context_overflow_is_kept() -> None:
    """The cost of attempts made before a window overflows is not lost when it is split.

    Attempt 1 is unparseable (0.002), attempt 2 overflows the grown context; both halves then
    succeed (0.002 each).
    """
    (_, _, cost), _ = await _detect(_minute_segments(9), {0: ["not json", _make_context_window_error()]})
    assert cost.cost == pytest.approx(0.006)


async def test_prompt_too_large_reports_no_cost() -> None:
    det = _make_detector(context_window=1000)
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock()),
        patch("components.ad_detector.litellm.token_counter", return_value=5000),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await det.detect("ep-1", _minute_segments(25), _TOPIC)
    assert exc_info.value.cost == 0.0


async def test_non_integer_indices_are_dropped() -> None:
    """5.0 and true pass `in range(...)` in Python; only real ints may become segment indices."""
    reply = json.dumps({"ads": [
        {"indices": [5.0, True, "5", None, 6, 7], "confidence": 0.9, "sponsor": "", "ad_topic": ""},
        {"indices": [2.0, "3"], "confidence": 0.9, "sponsor": "", "ad_topic": ""},
    ]})
    (_, detections, _), _ = await _detect(_minute_segments(9), {0: [reply]})
    assert [d.indices for d in detections] == [[6, 7]]
    assert all(type(i) is int for d in detections for i in d.indices)


async def test_stop_during_rate_limit_wait_aborts_without_calling_again() -> None:
    """A graceful stop must not sit out a rate-limit wait (up to 105 s) and call the LLM again."""
    stop = asyncio.Event()
    fake, calls = _scripted({0: [_rate_limit_error(), _ads([2, 3])]})
    detector = AdDetector(provider="openai", model="gpt-4o-mini", api_key="sk", stop_event=stop)
    asyncio.get_running_loop().call_later(0.05, stop.set)
    started = time.monotonic()
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector._RATE_LIMIT_WAITS_S", (5,)),
        pytest.raises(AdDetectionError) as exc_info,
    ):
        await detector.detect("ep-1", _minute_segments(5), _TOPIC)
    assert time.monotonic() - started < 1.0
    assert len(calls) == 1
    assert "stopped during a rate-limit wait" in exc_info.value.message


async def test_rate_limit_wait_with_unset_stop_event_resends() -> None:
    fake, calls = _scripted({0: [_rate_limit_error(), _ads([2, 3])]})
    detector = AdDetector(provider="openai", model="gpt-4o-mini", api_key="sk", stop_event=asyncio.Event())
    with (
        patch("components.ad_detector.litellm.acompletion", new=AsyncMock(side_effect=fake)),
        patch("components.ad_detector._RATE_LIMIT_WAITS_S", (0.01,)),
    ):
        _, detections, _ = await detector.detect("ep-1", _minute_segments(5), _TOPIC)
    assert len(calls) == 2
    assert [d.indices for d in detections] == [[2, 3]]


# ---------------------------------------------------------------------------
# end_text: the model quotes the ad's last words; a quote not in the transcript costs confidence
# ---------------------------------------------------------------------------

_SPOKEN = [
    TranscriptionSegment(guid="ep-1", start_ms=0, end_ms=10_000, text="Hello and welcome."),
    TranscriptionSegment(guid="ep-1", start_ms=10_000, end_ms=20_000, text="This episode is sponsored by Acme."),
    TranscriptionSegment(guid="ep-1", start_ms=20_000, end_ms=30_000, text="Visit acme.com today!"),
    TranscriptionSegment(guid="ep-1", start_ms=30_000, end_ms=40_000, text="Now back to the show."),
]


def _ad_with_end_text(confidence: float, **end_text: str) -> str:
    return json.dumps({"ads": [{"indices": [1, 2], "confidence": confidence, "sponsor": "Acme",
                                "ad_topic": "", **end_text}]})


@pytest.mark.parametrize(("end_text", "confidence", "want"), [
    ({"end_text": "visit acme.com today"}, 0.9, 0.9),         # found (case and punctuation ignored)
    ({"end_text": "use code PODCAST now"}, 0.9, 0.8),         # not in the ad's segments
    ({"end_text": "now back to the show"}, 0.9, 0.8),         # in the transcript, but after the ad
    ({"end_text": "use code PODCAST now"}, 0.05, 0.0),        # never below zero
    ({"end_text": ""}, 0.9, 0.9),                             # empty: ignored
    ({"end_text": "ok"}, 0.9, 0.9),                           # too short to check: ignored
    ({}, 0.9, 0.9),                                           # key omitted: ignored, not a parse failure
])
async def test_end_text_check(end_text: dict[str, str], confidence: float, want: float) -> None:
    (_, detections, _), calls = await _detect(_SPOKEN, {0: [_ad_with_end_text(confidence, **end_text)]})
    assert len(calls) == 1  # no parse retry
    assert [(d.indices, d.confidence) for d in detections] == [([1, 2], pytest.approx(want))]


def test_schema_requires_end_text() -> None:
    schema = AdDetectionResponseSchema.model_json_schema()
    item = next(iter(schema["$defs"].values()))
    assert "end_text" in item["required"]


async def test_end_text_check_handles_indices_out_of_order() -> None:
    reply = json.dumps({"ads": [{"indices": [2, 1], "confidence": 0.9, "sponsor": "Acme", "ad_topic": "",
                                 "end_text": "visit acme.com today"}]})
    (_, detections, _), _ = await _detect(_SPOKEN, {0: [reply]})
    assert [(d.indices, d.confidence) for d in detections] == [([1, 2], 0.9)]
