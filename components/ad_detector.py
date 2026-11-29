"""AdDetector — identifies advertisement segments in podcast transcripts via an LLM."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import litellm

from models.ad_detection import AdDetectionCost, AdDetectionResponseSchema, AdSegmentDetection
from utils.exceptions import AdDetectionError
from utils.llm import (
    acompletion_with_param_fallback,
    compute_completion_cost,
    extract_llm_reasoning,
)

if TYPE_CHECKING:
    from models.topic import TopicExtraction
    from models.transcription import TranscriptionSegment

logger = logging.getLogger(__name__)


class _JsonValidateFailedError(Exception):
    """Internal sentinel: Groq rejected the JSON schema — the call should be retried without schema."""


class _ContextWindowExceededError(Exception):
    """Internal sentinel: API rejected the request because the prompt exceeded the context window."""


_COMPLETION_RESERVE_TOKENS = 512

# Each detection call covers this much transcript; consecutive windows overlap by
# _OVERLAP_MS, which must exceed the longest ad break so every break lies wholly
# inside at least one window.
_WINDOW_MS = 600_000
_OVERLAP_MS = 180_000

# Waits before resending a rate-limited call. Windows are sent back to back, which can
# exceed a provider's tokens-per-minute limit (e.g. Groq free tier); limits reset per minute.
_RATE_LIMIT_WAITS_S = (15, 30, 60)


def _make_windows(
    segments: list[TranscriptionSegment], window_ms: int, overlap_ms: int
) -> list[range]:
    """Split time-ordered segments into overlapping windows of segment indices.

    A segment belongs to a window when its start falls in ``[t, t + window_ms)``.
    ``t`` advances by ``window_ms - overlap_ms`` and jumps over gaps in which no
    segment starts, so no window is empty; windowing stops at the window that
    holds the last segment.
    """
    windows: list[range] = []
    t = 0
    first = 0
    while first < len(segments):
        t = max(t, segments[first].start_ms)
        stop = first
        while stop < len(segments) and segments[stop].start_ms < t + window_ms:
            stop += 1
        windows.append(range(first, stop))
        if stop == len(segments):
            break
        t += window_ms - overlap_ms
        while segments[first].start_ms < t:
            first += 1
    return windows


# Show notes go into the system prompt of every window; cap them so a long, HTML-heavy
# description cannot crowd small context windows. Start and end are kept because sponsor
# lists often sit at the end.
_MAX_DESCRIPTION_CHARS = 3_000


def _clean_description(text: str | None) -> str | None:
    """Show notes as plain text: tags stripped, entities decoded, at most ~_MAX_DESCRIPTION_CHARS."""
    if not text:
        return None
    plain = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())
    if len(plain) <= _MAX_DESCRIPTION_CHARS:
        return plain
    half = _MAX_DESCRIPTION_CHARS // 2
    return f"{plain[:half]} … {plain[-half:]}"


# Confidence lost when the model's quoted end of an ad is not in that ad's transcript —
# a sign of a made-up boundary. Calibration knob.
_END_TEXT_PENALTY = 0.10
_MIN_END_TEXT_CHARS = 6  # shorter quotes match by chance


def _normalize_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())


def _check_end_text(
    guid: str, detection: AdSegmentDetection, segments: list[TranscriptionSegment]
) -> AdSegmentDetection:
    """Lower the confidence of a detection whose ``end_text`` is not in its own segments.

    Case and punctuation are ignored; an empty or very short quote is not checked.
    """
    quote = _normalize_text(detection.end_text)
    if len(quote) < _MIN_END_TEXT_CHARS:
        return detection
    first, last = min(detection.indices), max(detection.indices)
    span = _normalize_text(" ".join(segments[i].text for i in range(first, last + 1)))
    if quote in span:
        return detection
    confidence = round(max(0.0, detection.confidence - _END_TEXT_PENALTY), 4)
    logger.info(
        f"Ad detection '{guid}': end_text {detection.end_text!r} not in segments {first}-{last}; "
        f"confidence {detection.confidence:.2f} -> {confidence:.2f}"
    )
    return replace(detection, confidence=confidence)


def _split_window(window: range) -> list[range]:
    """Halve a window by index.

    Halves of three or more segments share the middle one, so an ad cut by the
    split is reported on both sides (AdParser joins the two reports).
    """
    mid = window.start + len(window) // 2
    shared = 1 if len(window) > 2 else 0  # noqa: PLR2004
    return [range(window.start, mid + shared), range(mid, window.stop)]


def _describe(window: range) -> str:
    return f"{window.start}-{window.stop - 1}"


def _format_ms(ms: int) -> str:
    return f"{ms // 60_000}:{ms // 1000 % 60:02d}"


def _drop_covered_detections(detections: list[AdSegmentDetection]) -> list[AdSegmentDetection]:
    """Drop detections another detection makes redundant, e.g. a partial view from a neighbouring window.

    A detection is dropped when another one with equal or higher confidence covers its whole
    index span (min..max).  Removing it can never change what is cut, whatever
    ``min_confidence`` is.  Partially overlapping detections are all kept: ``AdParser``
    applies the threshold to each and only then joins the survivors.  Results are ordered by
    first index, with sorted, unique indices.
    """
    normalized = [replace(d, indices=sorted(set(d.indices))) for d in detections]
    kept: list[AdSegmentDetection] = []
    for d in sorted(normalized, key=lambda d: (d.indices[0] - d.indices[-1], -d.confidence)):
        covered = any(
            k.indices[0] <= d.indices[0] and d.indices[-1] <= k.indices[-1] and k.confidence >= d.confidence
            for k in kept
        )
        if not covered:
            kept.append(d)
    return sorted(kept, key=lambda d: d.indices[0])

_SYSTEM_PROMPT_TEMPLATE: str = """You are an expert audio editor and detector of advertisements in podcast transcripts.
Your job is to identify existing advertisement segments in podcast transcripts for later removal or replacement.

## Definition of an ad

An ad is any span where the host or another speaker promotes a product, service, sponsor, organization, or another show
in a clearly promotional way.

Examples of common ad patterns:

- Introductions: 'When we return on...', 'We'll be right back after this message.'
- Openers: 'This episode is brought to you by...', 'Our sponsor today is...', 'Before we get started, a word from...',
  'Support for this show comes from...'
- Body: describing features, benefits, or personal endorsement of a product, usually include promo codes, discount URLs,
  affiliate links
- Closers/call to action: 'Use code [X] for a discount', 'Link in the description', 'Back to the show', '...at [url]'
- Return-to-show language: 'And we are back...', '<podcast name> is back...'

However, the exact wording can vary widely, and ads may not always follow these patterns.

Typical characteristics:

- Duration: typically 15-120 seconds
- Location: pre-roll (before intro), mid-roll (during episode), end-roll (after outro)
- Structure: always spans multiple consecutive transcript segments — each segment is only a few seconds long
- Content: usually distinct from the episode's topic, however the theme can be similar
  (economics, politics, entertainment)
- Other: usually include promo codes, discount URLs or codes, affiliate links or are
  cross-promotion of other network shows

A self-promotion by the host for their own show or content is usually not considered an ad for this purpose,
and should be included in the results with a low confidence score.

## Ad boundaries

- Start: include the transition into the ad ("Let's take a quick break", "A word from our sponsor").
- End: the ad ends where show content resumes, not where the pitch ends. Hosts often repeat the URL or
  promo code at the end: the ad ends after its last repetition. "Anyway", "alright" or "so" followed by
  a return to the episode's topic signals the end: the ad's last segment is the one before it, unless
  that return is said in the same segment as the ad's last words.

## Not an ad

- A guest talking about their own book, work or project as part of the interview.
- Brands or products mentioned in passing as part of the episode's topic.
- Pauses, silence, music or a change of topic without promotional words.

## Platform inserts and promos for other shows

These ARE ads, even without promo codes or URLs:
- Pre-/post-rolls inserted by the hosting platform ("Hosted on Acast", "Spotify for Podcasters", iHeart).
- Produced promos for other shows: a different voice promoting a different show, usually inserted by
  the network or platform. A host chatting about their own other show is self-promotion (low confidence).

## Detection workflow

1. Review the given transcript segments in order. Always consider neighboring segments as part of the
same potential ad block, even if they individually seem innocuous.
2. Identify every candidate ad region, especially:
   - the first 10 segments,
   - segments after an opener or introduction,
   - post-roll content after the outro or credits.
3. Group all consecutive segments belonging to the same ad into one entry, listing ALL their indices.
4. If the same sponsor or similar ad copy appears again later, return it as a separate object.

Use the provided episode domain and topic to distinguish ads from content.

**Determine**:
- ALL consecutive segment indices that construct the ad block,
- your confidence (0.0 = not at all, 1.0 = completely confident),
- the reason for the message (the content),
- the sponsor itself,
- the ad's last 3-5 words, copied exactly from the transcript.

## Ad repetition

Repeated ads are common in podcast transcripts.

If the same sponsor or substantially the same ad copy appears again later, ALWAYS treat it as a separate ad block.
Return **every** non-contiguous occurrence separately, even if the wording is identical or nearly identical.
**NEVER deduplicate** repeated ads.

## Input format

You will receive transcript segments in the format: [index][start_ms][end_ms] text.
Return ALL consecutive segment indices that belong to each ad block as a list.
The included timestamps will be then used in code to determine the length of the ad.

Long episodes are sent in overlapping parts. Each part starts with a header naming its segment range
and its time in the episode; indices are episode-wide. If an ad is cut off at the start or end of a
part, report the indices of the part of it that you can see.

## Output format

Reply with a JSON object with a single key "ads" whose value is an array of objects, no markdown, no preamble.
Each object must have exactly these keys:
- "indices": list of all consecutive integer segment indices that make up this ad block (e.g. [3, 4, 5])
- "confidence": float 0.0-1.0
- "sponsor": advertiser name (empty string if unknown)
- "ad_topic": brief description of the ad (empty string if unknown)
- "end_text": the last 3-5 words of the ad, copied exactly from the transcript

If no segments are ads, reply with {{"ads": []}}.

## Final notes

Only flag a span when you can point to promotional words in it: a sponsor or product name with a pitch,
a URL, a promo code or a call to action. When you are unsure, still report it, with a low confidence:
the confidence score decides what is cut.

## Show title: {show}

## Hosts: {hosts}

## Episode topic: {topic}

## Episode title: {title}

## Episode description

The publisher's show notes. They often name this episode's sponsors: use them as a hint only,
every ad must still be identified from the transcript itself.

{description}

"""

_RETRY_PROMPT: str = """
Your previous response was not valid JSON or was missing the required structure.

Reply with a JSON object with a single key "ads" whose value is an array.
Each element must have exactly these five keys:
- "indices" (list of integers — all consecutive segment indices for this ad block)
- "confidence" (float 0.0-1.0)
- "sponsor" (string)
- "ad_topic" (string)
- "end_text" (string — the last 3-5 words of the ad, copied exactly from the transcript)

If there are no ads, reply with {"ads": []}. No other text."""

_SINGLE_INDEX_RETRY_PROMPT: str = """
One or more of your identified ad segments contains only a single transcript index.
Each ad segment must span multiple consecutive indices - ads are typically 15-120 seconds long
and each transcript segment is only a few seconds.

For every ad block, list ALL consecutive segment indices that belong to it under the "indices" key.
Do not return any ad block with only one index.

Reply again with only: {"ads": [...]} - no markdown, no commentary."""

type AdDetectionResult = tuple[str, list[AdSegmentDetection], AdDetectionCost]


class AdDetector:
    """Calls a chat LLM via litellm to identify advertisement segments in a transcript.

    Uses topic context (show, hosts, topic) to distinguish ads from content.
    Retries up to ``max_retries`` times on malformed JSON.  If the LLM returns an
    ad block with only a single segment index, one additional retry is issued with
    explicit instructions to return all consecutive indices per block.
    API-level failures are not retried.

    Args:
        provider: Provider name, e.g. ``"openai"`` or ``"groq"``.
        model: Model name, e.g. ``"gpt-4o-mini"``.
        api_key: API key for the provider.
        max_retries: Maximum number of LLM call attempts (default 3).

    """

    def __init__(
        self,
        provider: str,
        model: str,
        api_key: str,
        max_retries: int = 3,
        context_window: int | None = None,
        params: dict[str, Any] | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        self._model_id = model if provider == "openai" else f"{provider}/{model}"
        self._api_key = api_key
        self._max_retries = max_retries
        self._context_window = context_window
        self._params: dict[str, Any] = params or {}
        self._stop_event = stop_event  # a graceful stop ends rate-limit waits early
        self._unsupported_params: set[str] = set()
        self._reasoning_supported = litellm.supports_reasoning(self._model_id)
        if not self._reasoning_supported:
            logger.warning(
                f"Model '{self._model_id}' does not support reasoning; reasoning will be disabled"
            )

    def _build_system_prompt(
        self, topic_extraction: TopicExtraction | None, episode_title: str | None, description: str | None
    ) -> str:
        show = topic_extraction.show if topic_extraction else "unknown"
        hosts = topic_extraction.hosts if topic_extraction else "unknown"
        topic = topic_extraction.topic if topic_extraction else "unknown"
        return _SYSTEM_PROMPT_TEMPLATE.format(
            show=show, hosts=hosts, topic=topic,
            title=episode_title or "unknown", description=_clean_description(description) or "(none)",
        )

    @staticmethod
    def _format_window(segments: list[TranscriptionSegment], window: range) -> str:
        """User message for one window: a header, then its segments with episode-wide indices."""
        lines = "\n".join(
            f"[{i}][{segments[i].start_ms}][{segments[i].end_ms}] {segments[i].text}" for i in window
        )
        return (
            f"Segments {window.start}-{window.stop - 1} of {len(segments)} "
            f"({_format_ms(segments[window.start].start_ms)}-{_format_ms(segments[window.stop - 1].end_ms)} "
            f"of the episode):\n\n{lines}"
        )

    @staticmethod
    def _build_messages(system_prompt: str, user_content: str) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

    def _fits_context(self, system_prompt: str, user_content: str) -> bool:
        """Whether the prompt fits the configured ``context_window`` (always true when unset)."""
        if self._context_window is None:
            return True
        messages = self._build_messages(system_prompt, user_content)
        tokens = litellm.token_counter(model=self._model_id, messages=messages)
        return tokens <= self._context_window - _COMPLETION_RESERVE_TOKENS

    def _log_llm_reasoning(self, response: litellm.ModelResponse, guid: str) -> None:
        reasoning = extract_llm_reasoning(response)
        if reasoning:
            logger.debug(f"LLM reasoning for '{guid}':\n{reasoning}")

    def _log_detection_summary(
        self,
        guid: str,
        segments: list[TranscriptionSegment],
        detections: list[AdSegmentDetection],
    ) -> None:
        ad_indices: set[int] = set()
        for d in detections:
            ad_indices.update(d.indices)
            start_ms = segments[d.indices[0]].start_ms if d.indices and d.indices[0] < len(segments) else 0
            end_ms = segments[d.indices[-1]].end_ms if d.indices and d.indices[-1] < len(segments) else 0
            logger.debug(
                f"AD '{guid}' indices={d.indices} "
                f"time={start_ms}ms-{end_ms}ms "
                f"confidence={d.confidence:.0%} "
                f"sponsor={d.sponsor!r} topic={d.ad_topic!r}"
            )
        non_ad = [i for i in range(len(segments)) if i not in ad_indices]
        logger.debug(f"Non-ad segment indices for '{guid}': {non_ad}")

    async def _call_llm(
        self,
        guid: str,
        messages: list[dict[str, str]],
        *,
        use_schema: bool,
        use_reasoning: bool,
    ) -> litellm.ModelResponse:
        """Call litellm.acompletion; translate retryable API errors into internal sentinels.

        A rate-limited call (e.g. a tokens-per-minute limit hit by back-to-back
        windows) is resent after each wait in :data:`_RATE_LIMIT_WAITS_S`.

        Raises:
            _JsonValidateFailedError: When Groq rejects the JSON schema (retryable).
            _ContextWindowExceededError: When the prompt does not fit the model's context.
            AdDetectionError: On any other API-level failure, or a rate limit that outlasts the waits.

        """
        response_format = AdDetectionResponseSchema if use_schema else None
        reasoning_effort = "high" if use_reasoning else None
        for wait_s in (*_RATE_LIMIT_WAITS_S, None):
            try:
                return await acompletion_with_param_fallback(
                    self._unsupported_params,
                    **{
                        "reasoning_effort": reasoning_effort,
                        "temperature": 0.3,
                        **self._params,  # user params override defaults, never the fixed keys below
                        "model": self._model_id,
                        "messages": messages,
                        "response_format": response_format,
                        "api_key": self._api_key,
                        "drop_params": True,
                    },
                )
            except litellm.ContextWindowExceededError as exc:
                raise _ContextWindowExceededError from exc
            except litellm.BadRequestError as exc:
                if "json_validate_failed" in str(exc):
                    raise _JsonValidateFailedError from exc
                msg = f"litellm.acompletion failed for '{guid}': {exc}"
                raise AdDetectionError(msg) from exc
            except litellm.RateLimitError as exc:
                if wait_s is None:
                    msg = f"litellm.acompletion rate-limited for '{guid}' after {len(_RATE_LIMIT_WAITS_S)} waits: {exc}"
                    raise AdDetectionError(msg) from exc
                logger.warning(f"Ad detection for '{guid}' rate-limited; resending in {wait_s}s")
                if await self._wait_or_stop(wait_s):
                    msg = f"Ad detection for '{guid}' stopped during a rate-limit wait"
                    raise AdDetectionError(msg) from exc
            except Exception as exc:
                msg = f"litellm.acompletion failed for '{guid}': {exc}"
                raise AdDetectionError(msg) from exc
        msg = f"Ad detection failed for '{guid}': unreachable"  # pragma: no cover
        raise AdDetectionError(msg)  # pragma: no cover

    async def _wait_or_stop(self, seconds: float) -> bool:
        """Wait ``seconds``; return True early if a stop was requested meanwhile."""
        if self._stop_event is None:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(self._stop_event.wait(), seconds)
        except TimeoutError:
            return False
        return True

    def _parse_response(self, content: str, guid: str) -> list[AdSegmentDetection]:
        data = json.loads(content)
        items = data["ads"]
        if not isinstance(items, list):
            msg = f"Expected JSON array under 'ads', got {type(items).__name__} for '{guid}'"
            raise TypeError(msg)
        detections = []
        for item in items:
            indices = item["indices"]
            if not isinstance(indices, list):
                msg = f"Expected list for 'indices', got {type(indices).__name__} for '{guid}'"
                raise TypeError(msg)
            detections.append(AdSegmentDetection(
                indices=indices,
                confidence=item["confidence"],
                sponsor=item["sponsor"],
                ad_topic=item["ad_topic"],
                end_text=str(item.get("end_text") or ""),
            ))
        return detections

    async def detect(
        self,
        guid: str,
        segments: list[TranscriptionSegment],
        topic_extraction: TopicExtraction | None,
        *,
        episode_title: str | None = None,
        description: str | None = None,
    ) -> AdDetectionResult:
        """Detect advertisement segments in one episode's transcript.

        The transcript is sent in overlapping time windows (see :func:`_make_windows`),
        one call after another.  Each window's answer is clipped to its own indices and
        a detection fully covered by an equally or more confident one is dropped.  A window that does not fit
        the model's context is split in two, never truncated.  Detection is
        all-or-nothing: if any window fails, nothing is returned.

        Args:
            guid: Episode GUID — used in error messages and result objects.
            segments: All transcription segments for this episode, ordered by start.
            topic_extraction: Episode context (show, hosts, topic) to help
                the LLM distinguish ads from content.  Pass ``None`` if not
                yet available.
            episode_title: Episode title from the feed.
            description: Episode show notes; often list the episode's sponsors.

        Returns:
            ``(guid, list[AdSegmentDetection], AdDetectionCost)`` with episode-wide indices.

        Raises:
            AdDetectionError: On any litellm/API failure or malformed JSON
                after all retries are exhausted in any window, or when a single
                segment does not fit the model's context.

        """
        logger.debug(
            f"Running ad detection for '{guid}': {len(segments)} segment(s), "
            f"topic={'set' if topic_extraction else 'unset'}"
        )
        system_prompt = self._build_system_prompt(topic_extraction, episode_title, description)
        if segments and not self._fits_context(system_prompt, self._format_window(segments, range(1))):
            msg = (
                f"Ad detection prompt for '{guid}' does not fit context_window={self._context_window} "
                f"even with a single segment"
            )
            logger.error(f"Skipping ad detection for '{guid}': {msg}")
            raise AdDetectionError(msg)
        pending = _make_windows(segments, _WINDOW_MS, _OVERLAP_MS)
        found: list[AdSegmentDetection] = []
        costs: list[float] = []  # every completed call of every window, kept even if a later one fails
        windows_done, windows_total = 0, len(pending)
        while pending:
            window = pending.pop(0)
            user_content = self._format_window(segments, window)
            if not self._fits_context(system_prompt, user_content):
                if len(window) == 1:
                    msg = f"Segment {window.start} of '{guid}' alone exceeds context_window={self._context_window}"
                    logger.error(f"Skipping ad detection for '{guid}': {msg}")
                    raise AdDetectionError(msg, cost=sum(costs))
                logger.warning(f"Ad detection '{guid}': window {_describe(window)} exceeds context_window, splitting")
                pending[:0] = _split_window(window)
                windows_total += 1
                continue
            try:
                detections = await self._detect_window(guid, system_prompt, user_content, costs)
            except AdDetectionError as exc:
                exc.cost = sum(costs)
                raise
            except _ContextWindowExceededError as exc:
                if len(window) == 1:
                    msg = f"Context window exceeded for '{guid}' by a single segment ({window.start})"
                    logger.error(f"Skipping ad detection for '{guid}': {msg}")
                    raise AdDetectionError(msg, cost=sum(costs)) from exc
                logger.warning(f"Ad detection '{guid}': window {_describe(window)} exceeded the context, splitting")
                pending[:0] = _split_window(window)
                windows_total += 1
                continue
            clipped = [
                _check_end_text(guid, replace(d, indices=inside), segments)
                for d in detections
                # only real ints: 5.0 and True also pass `in range`
                if (inside := [i for i in d.indices if type(i) is int and i in window])
            ]
            found.extend(clipped)
            windows_done += 1
            logger.info(
                f"Ad detection '{guid}': window {windows_done}/{windows_total} "
                f"segments {_describe(window)}: {len(clipped)} ad(s)"
            )

        kept = _drop_covered_detections(found)
        self._log_detection_summary(guid, segments, kept)
        if kept:
            logger.info(f"Detected {len(kept)} ad segment(s) for '{guid}'")
        else:
            logger.info(f"No ads detected for '{guid}'")
        return (guid, kept, AdDetectionCost(provider=self._provider, model=self._model, cost=sum(costs)))

    async def _detect_window(
        self, guid: str, system_prompt: str, user_content: str, costs: list[float]
    ) -> list[AdSegmentDetection]:
        """Run one window through the LLM with the retry policy; return its detections.

        The cost of every completed call is appended to ``costs`` as it happens, so it
        survives a later failure.

        Raises:
            _ContextWindowExceededError: The window does not fit the model's context (not retried).
            AdDetectionError: On any other API failure, or when retries are exhausted.

        """
        messages = self._build_messages(system_prompt, user_content)
        use_schema = True
        use_reasoning = self._reasoning_supported
        single_index_retry_done = False

        for attempt in range(self._max_retries):
            logger.debug(f"Calling LLM (attempt {attempt + 1}): schema={use_schema}, reasoning={use_reasoning}")
            try:
                response = await self._call_llm(
                    guid, messages, use_schema=use_schema, use_reasoning=use_reasoning
                )
                self._log_llm_reasoning(response, guid)
            except _JsonValidateFailedError as exc:
                if attempt == self._max_retries - 1:
                    msg = f"JSON schema validation failed for '{guid}' after {self._max_retries} attempts"
                    logger.error(f"Skipping ad detection for '{guid}': {msg}")
                    raise AdDetectionError(msg) from exc
                logger.warning(
                    f"JSON schema validation failed for '{guid}' (attempt {attempt + 1}), retrying without schema"
                )
                messages = [*messages, {"role": "user", "content": _RETRY_PROMPT}]
                use_schema = False
                continue

            costs.append(compute_completion_cost(response, self._model_id))
            content = response.choices[0].message.content
            logger.debug(f"LLM raw response content for '{guid}': {content}")

            if response.choices[0].finish_reason == "length":
                if attempt == self._max_retries - 1:
                    msg = f"Completion truncated for '{guid}' after {self._max_retries} attempts"
                    logger.error(f"Skipping ad detection for '{guid}': {msg}")
                    raise AdDetectionError(msg)
                logger.warning(
                    f"Completion truncated (finish_reason=length) for '{guid}' "
                    f"(attempt {attempt + 1}), retrying without reasoning"
                )
                use_reasoning = False
                continue

            try:
                detections = self._parse_response(content, guid)
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                if attempt == self._max_retries - 1:
                    msg = f"Failed to parse LLM response for '{guid}' after {self._max_retries} attempts: {exc!r}"
                    logger.error(msg)
                    raise AdDetectionError(msg) from exc
                logger.warning(
                    f"Ad detection response parse failed for '{guid}' (attempt {attempt + 1}): {exc!r}"
                )
                messages = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": _RETRY_PROMPT},
                ]
                use_schema = False
                continue

            # If any ad block has only one index, retry once with specific guidance.
            if (
                not single_index_retry_done
                and attempt < self._max_retries - 1
                and any(len(d.indices) == 1 for d in detections)
            ):
                logger.warning(
                    f"Ad detection for '{guid}' returned single-index block(s) "
                    f"(attempt {attempt + 1}), retrying with index-expansion prompt"
                )
                messages = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": _SINGLE_INDEX_RETRY_PROMPT},
                ]
                single_index_retry_done = True
                use_schema = False
                continue

            return detections

        msg = f"Ad detection failed for '{guid}': exhausted retries"  # pragma: no cover
        raise AdDetectionError(msg)  # pragma: no cover
