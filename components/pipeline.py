"""Pipeline — top-level orchestrator for the podcast ad-cutting workflow."""

from __future__ import annotations

import glob
import logging
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePath
from typing import TYPE_CHECKING

from slugify import slugify

from api.event_bus import PipelineEvent, PipelineEventType
from api.run_state import FeedRunCounts

# ── Component imports ──────────────────────────────────────────────────────────
from components.ad_detector import AdDetector
from components.ad_parser import AdParser, cut_share, extend_to_file_edges, snap_to_silence
from components.audio_editor import AudioEditor
from components.audio_preprocessor import AudioPreprocessor
from components.audio_prober import AudioProber
from components.episode_copier import EpisodeCopier
from components.episode_downloader import EpisodeDownloader
from components.episode_transcriptor import EpisodeTranscriptor
from components.feed_downloader import FeedDownloader
from components.feed_parser import FeedParser
from components.feed_publisher import FeedPublisher
from components.silence_detector import SilenceDetector
from components.topic_extractor import TopicExtractor

# ── Config / DB / Model imports ────────────────────────────────────────────────
from config.config_loader import PROVIDER_KEY_MAP
from database.ad_store import AdStore
from database.audio_metadata_store import AudioMetadataStore
from database.connection import Database
from database.cost_tracking_store import CostTrackingStore
from database.episode_store import EpisodeStore
from database.topic_store import TopicStore
from database.transcription_store import TranscriptionStore
from models.ad_detection import AdDetectionCost, AdSegment
from models.feed import AudioMetadata, Episode, FeedParseInput, ParsedFeed, PublisherInput
from utils.episode_log import close_episode_log, open_episode_log, rotate_episode_logs
from utils.exceptions import AdDetectionError, AudioProbeError, FfmpegError

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from api.event_bus import EventBus
    from api.run_state import RunState
    from config.config_loader import Config, FeedConfig

logger = logging.getLogger(__name__)

# A re-download within this many seconds of the transcribed audio's duration is treated as the
# same audio; a smaller shift of the cached cut timestamps is inaudible at segment granularity.
_SAME_AUDIO_TOLERANCE_S = 1.0

# Cuts that would remove more than this share of an episode are not applied: leaving ads in
# is the safer failure than cutting a large part of the show. Calibration knob.
_MAX_CUT_SHARE = 0.30


def _same_audio(transcribed_s: float | None, probed_s: float) -> bool:
    """Whether probed audio is the audio that was transcribed (unknown → no)."""
    return transcribed_s is not None and abs(transcribed_s - probed_s) <= _SAME_AUDIO_TOLERANCE_S


def _cached_raw_audio(cache_dir: Path, guid: str) -> Path | None:
    """Return the downloader's ``{guid}.{ext}`` in ``cache_dir``, or None.

    Derived files (``{guid}.mono.m4a``, ``{guid}.chunk0001.mono.m4a``) and unfinished
    downloads (``{guid}.mp3.part``) have more than one suffix after the GUID and are
    ignored; glob metacharacters in the GUID match literally.
    """
    name = PurePath(guid).name
    for path in cache_dir.glob(glob.escape(guid) + ".*"):
        rest = path.name[len(name) + 1:]
        if rest and "." not in rest:
            return path
    return None


# ── Per-feed shared state ──────────────────────────────────────────────────────

@dataclass(slots=True)
class _Stores:
    """Groups all DB stores and their cached GUID sets for one feed run.

    The GUID sets are loaded once at the start of a feed and mutated in-place
    as episodes complete each stage, avoiding repeated DB round-trips.
    """

    episode: EpisodeStore
    transcription: TranscriptionStore
    audio_metadata: AudioMetadataStore
    cost: CostTrackingStore
    topic: TopicStore
    ad: AdStore
    transcribed_guids: set[str]   # mutated per episode; shared across all episodes in feed
    extracted_guids: set[str]
    ad_detected_guids: set[str]
    episodes_total: int
    episodes_done: int = 0
    episodes_failed: int = 0


# ── Pipeline ───────────────────────────────────────────────────────────────────

class Pipeline:
    """Coordinates each stage of the podcast ad-cutting workflow.

    Pipeline is the sole owner of :class:`Config`.  It extracts the plain
    data each component needs and passes it through their APIs — no component
    below Pipeline imports from the config module.

    Each episode is processed by a while-loop state machine that checks what
    is missing and performs exactly one step per iteration, persisting results
    to the database so subsequent iterations pick up from the new state.

    Args:
        config: Validated application config.
        feed_name: When set, process only the feed whose title matches this
            string exactly, regardless of its ``enabled`` flag.  When
            ``None`` (default), only feeds marked ``enabled: true`` are
            processed.

    """

    def __init__(
        self,
        config: Config,
        feed_name: str | None = None,
        *,
        event_bus: EventBus | None = None,
        stop_event: asyncio.Event | None = None,
        run_state: RunState | None = None,
    ) -> None:
        self._config = config
        self._feed_name = feed_name
        self._event_bus = event_bus
        self._stop_event = stop_event
        self._run_state = run_state
        self._db_path: Path = config.app.paths.data_dir / "data.db"

        # ── Feed-level components ──────────────────────────────────────────────
        self._feed_downloader = FeedDownloader()
        self._feed_parser = FeedParser()
        self._feed_publisher = FeedPublisher(config.app.paths.output_dir)

        # ── Episode-level components ───────────────────────────────────────────
        self._episode_downloader = EpisodeDownloader(config.app.paths.cache_dir)
        self._audio_prober = AudioProber()
        self._audio_preprocessor = AudioPreprocessor(config.app.paths.cache_dir)
        self._silence_detector = SilenceDetector()

        # ── ML components (transcription → topic extraction → ad detection) ───
        transcription_cfg = config.app.models.transcription
        self._transcriptor = EpisodeTranscriptor(
            provider=transcription_cfg.provider,
            model=transcription_cfg.model,
            api_key=getattr(config.credentials, PROVIDER_KEY_MAP[transcription_cfg.provider]),
            params=transcription_cfg.params,
        )
        context_cfg = config.app.models.context_extraction
        self._topic_extractor = TopicExtractor(
            provider=context_cfg.provider,
            model=context_cfg.model,
            api_key=getattr(config.credentials, PROVIDER_KEY_MAP[context_cfg.provider]),
            context_window=context_cfg.context_window,
            params=context_cfg.params,
        )
        ad_cfg = config.app.models.ad_detection
        self._ad_detector = AdDetector(
            provider=ad_cfg.provider,
            model=ad_cfg.model,
            api_key=getattr(config.credentials, PROVIDER_KEY_MAP[ad_cfg.provider]),
            context_window=ad_cfg.context_window,
            params=ad_cfg.params,
            stop_event=stop_event,
        )

        # ── Post-processing components ─────────────────────────────────────────
        self._ad_parser = AdParser()
        self._audio_editor = AudioEditor(
            output_dir=config.app.paths.output_dir,
            file_type=config.app.output.file_type,
            bitrate=config.app.output.bitrate,
        )
        self._episode_copier = EpisodeCopier(
            output_dir=config.app.paths.output_dir,
            base_url=config.app.base_url,
        )

        # ── Logging config ─────────────────────────────────────────────────────
        self._per_episode_log: bool = config.app.log.per_episode
        self._log_dir: Path = config.app.paths.log_dir
        self._log_file_level: str = config.app.log.file_level
        self._log_rotate: bool = config.app.log.rotate
        self._log_keep_last: int = config.app.log.keep_last

    # ── Public entry point ─────────────────────────────────────────────────────

    async def run(self) -> list[ParsedFeed]:  # noqa: C901, PLR0912, PLR0915
        """Execute the pipeline for the selected feeds.

        High-level flow:
            1. Select feeds (filter by enabled flag or explicit ``feed_name``).
            2. Download RSS XML for each feed concurrently.
            3. Parse feeds into structured :class:`ParsedFeed` objects.
            4. For each feed: check staleness, save new episodes, publish RSS.
            5. For each episode: run the per-episode state machine until done.

        Returns:
            List of parsed feeds for every feed that was downloaded and
            parsed successfully, in config order.

        Raises:
            ValueError: If ``feed_name`` was supplied but no feed with that
                exact title exists in the config.

        """
        # ── Phase 1: Select, download, and parse feeds ─────────────────────────
        selected = self._select_feeds()
        download_results = await self._download(selected)
        parse_inputs = self._build_parse_inputs(selected, download_results)
        parsed_feeds = self._feed_parser.parse_all(parse_inputs)

        feed_cfg_map = {f.title: f for f in selected}

        # ── Phase 2: Per-feed processing ───────────────────────────────────────
        async with Database(self._db_path) as db:
            store = EpisodeStore(db.conn)

            # Pre-count pass: save all episodes and fetch episode lists to compute total.
            for feed in parsed_feeds:
                await store.save_episodes(feed.config_title, feed.episodes)
            feed_episodes_map: dict[str, list] = {
                feed.config_title: list(await store.get_episodes_for_feed(
                    feed.config_title, feed_cfg_map[feed.config_title].episodes_to_keep
                ))
                for feed in parsed_feeds
            }
            total_episodes = sum(len(v) for v in feed_episodes_map.values())
            if self._event_bus is not None:
                self._event_bus.emit(PipelineEvent(
                    type=PipelineEventType.RUN_STARTED,
                    payload={
                        "feeds": [feed.config_title for feed in parsed_feeds],
                        "total_episodes": total_episodes,
                    },
                ))

            for feed in parsed_feeds:
                if self._stop_event is not None and self._stop_event.is_set():
                    logger.info("Graceful stop requested — skipping remaining feeds")
                    break
                cfg = feed_cfg_map[feed.config_title]
                feed_slug = slugify(feed.title)
                output_feed_dir = self._config.app.paths.output_dir / feed_slug

                # ── Publish RSS ────────────────────────────────────────────────
                episodes = feed_episodes_map[feed.config_title]

                output_path = await self._publish_feed(feed, episodes)
                logger.info(f"Feed '{feed.config_title}' published to {output_path}")

                if not episodes:
                    continue

                # ── Build per-feed shared state ────────────────────────────────

                ad_store = AdStore(db.conn)
                ad_detected_guids = await ad_store.get_detected_guids()
                t_store = TranscriptionStore(db.conn)
                topic_store = TopicStore(db.conn)
                stores = _Stores(
                    episode=store,
                    transcription=t_store,
                    audio_metadata=AudioMetadataStore(db.conn),
                    cost=CostTrackingStore(db.conn),
                    topic=topic_store,
                    ad=ad_store,
                    transcribed_guids=await t_store.get_transcribed_guids(),
                    extracted_guids=await topic_store.get_extracted_guids(),
                    ad_detected_guids=ad_detected_guids,
                    episodes_total=len(episodes),
                )

                # ── Phase 3: Per-episode processing ───────────────────────────
                for episode in episodes:
                    if self._stop_event is not None and self._stop_event.is_set():
                        logger.info("Graceful stop requested — halting before next episode")
                        break
                    if await stores.episode.is_skipped(episode.guid):
                        logger.info(f"Episode {episode.guid!r}: skipped (permanently marked); skipping")
                        continue
                    handler = None
                    log_path = None
                    if self._per_episode_log:
                        _, handler, log_path = open_episode_log(
                            guid=episode.guid,
                            podcast_title=feed.config_title,
                            episode_title=episode.title,
                            log_dir=self._log_dir,
                            file_level=self._log_file_level,
                        )
                    if self._run_state is not None:
                        self._run_state.current_episode_guid = episode.guid
                    try:
                        outcome = await self._process_episode_until_final(
                            episode=episode,
                            feed=feed,
                            feed_slug=feed_slug,
                            output_feed_dir=output_feed_dir,
                            stores=stores,
                        )
                        stores.episodes_done += 1
                        if self._run_state is not None:
                            self._run_state.feeds[feed_slug] = FeedRunCounts(
                                episodes_total=stores.episodes_total,
                                episodes_done=stores.episodes_done,
                                episodes_failed=stores.episodes_failed,
                            )
                        if self._event_bus is not None:
                            self._event_bus.emit(PipelineEvent(
                                type=PipelineEventType.EPISODE_COMPLETED,
                                payload={
                                    "guid": episode.guid,
                                    "feed_slug": feed_slug,
                                    "outcome": outcome,
                                    "feed_done": stores.episodes_done,
                                    "feed_failed": stores.episodes_failed,
                                    "feed_total": stores.episodes_total,
                                },
                            ))
                    except Exception as exc:
                        logger.exception(f"Episode '{episode.guid}': error, skipping")
                        stores.episodes_failed += 1
                        if self._run_state is not None:
                            self._run_state.feeds[feed_slug] = FeedRunCounts(
                                episodes_total=stores.episodes_total,
                                episodes_done=stores.episodes_done,
                                episodes_failed=stores.episodes_failed,
                            )
                        if self._event_bus is not None:
                            self._event_bus.emit(PipelineEvent(
                                type=PipelineEventType.EPISODE_FAILED,
                                payload={
                                    "guid": episode.guid,
                                    "feed_slug": feed_slug,
                                    "error": str(exc),
                                    "feed_done": stores.episodes_done,
                                    "feed_failed": stores.episodes_failed,
                                    "feed_total": stores.episodes_total,
                                },
                            ))
                    finally:
                        if handler is not None:
                            close_episode_log(handler)
                        if log_path is not None and self._log_rotate:
                            rotate_episode_logs(log_path.parent, self._log_keep_last)
                        if self._run_state is not None:
                            self._run_state.current_episode_guid = None
                    if self._stop_event is not None and self._stop_event.is_set():
                        logger.info(f"Graceful stop requested — halting after episode {episode.guid!r}")
                        break

                # ── Trim output folder to episodes_to_keep ────────────────────
                await self._trim_output_dir(output_feed_dir, cfg.episodes_to_keep)

            if self._event_bus is not None:
                self._event_bus.emit(PipelineEvent(
                    type=PipelineEventType.RUN_COMPLETED,
                    payload={"feeds": [feed.config_title for feed in parsed_feeds]},
                ))

        return parsed_feeds

    # ── Feed helpers ───────────────────────────────────────────────────────────

    async def _publish_feed(self, feed: ParsedFeed, episodes: list[Episode]) -> Path:
        """Build a PublisherInput from feed metadata and publish the RSS file.

        Args:
            feed: Parsed feed supplying channel metadata.
            episodes: Episode list to include in the published feed.

        Returns:
            Path to the written RSS file.

        """
        logger.debug(
            f"Building publisher input for '{feed.config_title}': "
            f"{len(episodes)} episode(s), image_url={'set' if feed.image_url else 'absent'}, "
            f"categories={feed.categories}"
        )
        publisher_input = PublisherInput(
            base_url=self._config.app.base_url,
            title=feed.title,
            episodes=episodes,
            description=feed.description,
            link=feed.link,
            language=feed.language,
            copyright=feed.copyright,
            author=feed.author,
            image_url=feed.image_url,
            categories=feed.categories,
            explicit=feed.explicit,
            pub_date=feed.pub_date,
            last_build_date=datetime.now().astimezone(),
            itunes_type=feed.itunes_type,
            itunes_subtitle=feed.itunes_subtitle,
            itunes_summary=feed.itunes_summary,
            owner_name=feed.owner_name,
            owner_email=None,
            image_title=feed.image_title,
            image_link=feed.image_link,
            content_encoded=feed.content_encoded,
            itunes_new_feed_url=feed.itunes_new_feed_url,
            itunes_complete=feed.itunes_complete,
            podcast_guid=str(uuid.uuid5(uuid.NAMESPACE_DNS, slugify(feed.title))),
        )
        return await self._feed_publisher.publish(publisher_input)

    def _select_feeds(self) -> list[FeedConfig]:
        """Return the feeds to process for this run.

        When ``feed_name`` is set, returns the single matching feed regardless
        of its ``enabled`` flag.  Otherwise returns all enabled feeds in config
        order.

        Raises:
            ValueError: If ``feed_name`` was supplied but no feed with that
                exact title exists in the config.

        """
        all_feeds = self._config.app.feeds

        if self._feed_name is not None:
            selected = [f for f in all_feeds if f.title == self._feed_name]
            if not selected:
                available = [f.title for f in all_feeds]
                msg = f"No feed titled {self._feed_name!r}. Available titles: {available}"
                raise ValueError(msg)
            logger.info(f"Forcing feed '{self._feed_name}' (enabled override)")
            return selected

        selected = [f for f in all_feeds if f.enabled]
        logger.info(
            f"Processing {len(selected)} enabled feed(s) of {len(all_feeds)} total"
        )
        return selected

    async def _download(self, feeds: list[FeedConfig]) -> list[tuple[str, str]]:
        """Extract (title, url) pairs and fetch the RSS XML for each feed.

        Args:
            feeds: Feeds selected for this run.

        Returns:
            ``(title, xml_text)`` pairs for every feed fetched successfully.

        """
        requests = [(f.title, f.url) for f in feeds]
        results = await self._feed_downloader.download_all(requests)
        logger.info(f"Feed download complete: {len(results)} feed(s) retrieved")
        return results

    def _build_parse_inputs(
        self,
        feeds: list[FeedConfig],
        download_results: list[tuple[str, str]],
    ) -> list[FeedParseInput]:
        """Join download results with config metadata to form parser inputs.

        Args:
            feeds: The feeds that were selected for this run (used as a lookup
                for ``episodes_to_keep`` and ``url``).
            download_results: ``(title, xml_text)`` pairs returned by the
                downloader.

        Returns:
            One :class:`FeedParseInput` per successful download, in result order.

        """
        feed_map = {f.title: f for f in feeds}
        return [
            FeedParseInput(
                config_title=title,
                feed_url=feed_map[title].url,
                episodes_to_keep=feed_map[title].episodes_to_keep,
                xml_text=xml_text,
            )
            for title, xml_text in download_results
        ]

    # ── Episode state machine ──────────────────────────────────────────────────

    async def _process_episode_until_final(  # noqa: C901, PLR0912, PLR0915
        self,
        *,
        episode: Episode,
        feed: ParsedFeed,
        feed_slug: str,
        output_feed_dir: Path,
        stores: _Stores,
    ) -> None:
        """Process one episode via a while-loop state machine.

        Each iteration evaluates the guards below in order, executes exactly
        one step, persists its result, then loops.  The loop exits as soon as
        a terminal guard fires (return) or all stages complete naturally.

        State machine guard order (evaluated top-to-bottom every iteration):
        ┌──────┬──────────────────────────────────┬────────────────────────────────────────────┐
        │ Guard│ Condition                        │ Action                                     │
        ├──────┼──────────────────────────────────┼────────────────────────────────────────────┤
        │  1   │ Output file exists on disk       │ Update URL in DB → return                  │
        │  1b  │ Transcript/ads cached, no audio  │ Re-download; reset if audio differs → cont.│
        │  2   │ Ad detection result in DB        │ Parse cuts, export → return                │
        │  3   │ Topic extracted                  │ Run ad detection → continue                │
        │  4   │ Transcript exists                │ Extract topic    → continue                │
        │  5   │ Audio on disk (cached or fresh)  │ Probe + preprocess + transcribe → continue │
        │  —   │ (none of the above)              │ Download audio   → continue                │
        └──────┴──────────────────────────────────┴────────────────────────────────────────────┘

        The ``raw_path`` and ``meta`` locals accumulate across iterations so
        that a file downloaded in one pass is reused by the next without a
        second disk read.  Both are cleaned up in the ``finally`` block.

        """
        pub_date_str = episode.pub_date.astimezone().strftime("%d.%m.%Y")
        title_slug = slugify(episode.title)
        cache_dir = self._config.app.paths.cache_dir
        raw_path: Path | None = None
        meta: AudioMetadata | None = None

        logger.info(f"Processing episode '{episode.title}' [{episode.guid}]")

        fresh_urls = {ep.guid: ep.url for ep in feed.episodes}

        async def _on_dl_progress(guid: str, percent: float) -> None:
            await self._on_download_progress(guid, percent)
            if self._event_bus is not None:
                self._event_bus.emit(PipelineEvent(
                    type=PipelineEventType.DOWNLOAD_PROGRESS,
                    payload={"guid": guid, "feed_slug": feed_slug, "percent": percent},
                ))

        async def _on_pp_progress(guid: str, percent: float) -> None:
            await self._on_preprocess_progress(guid, percent)
            if self._event_bus is not None:
                self._event_bus.emit(PipelineEvent(
                    type=PipelineEventType.ENCODE_PROGRESS,
                    payload={"guid": guid, "feed_slug": feed_slug, "percent": percent},
                ))

        try:
            while True:

                # ── Guard 1: output file already exists ────────────────────────
                # Glob matches any extension so a re-encoded file is found even
                # if the configured file_type changed between runs.
                existing_audio = next(
                    (p for p in output_feed_dir.glob(f"{pub_date_str}-{title_slug}.*")),  # noqa: ASYNC240
                    None,
                )
                if existing_audio is not None:
                    logger.info(
                        f"Episode '{episode.guid}': output already exists at {existing_audio}, skipping"
                    )
                    ext = existing_audio.suffix.lstrip(".")
                    new_url = FeedPublisher.episode_url(
                        self._config.app.base_url, feed_slug, episode.pub_date, episode.title, ext
                    )
                    await self._record_output(stores, feed.title, episode.guid, existing_audio, new_url)
                    return "skipped"

                # ── Guard 1b: cached transcript or ads, no audio → re-download, verify ─
                # Cached transcripts and ad detections only fit the audio they were made from;
                # dynamically inserted ads make each download differ. Checked before any guard
                # uses them, so nothing is detected or cut against another download.
                if raw_path is None and (
                    episode.guid in stores.transcribed_guids or episode.guid in stores.ad_detected_guids
                ):
                    stored = await stores.audio_metadata.get_all_for_guids([episode.guid])
                    transcribed_s = stored[0].duration if stored else None
                    # Audio left in the cache by an interrupted run is the transcribed audio if
                    # its length matches; reuse it instead of downloading a possibly different copy.
                    cached = _cached_raw_audio(cache_dir, episode.guid)
                    if cached is not None:
                        try:
                            cached_meta = await self._audio_prober.probe(episode.guid, cached)
                        except AudioProbeError:
                            cached_meta = None
                        if cached_meta is not None and _same_audio(transcribed_s, cached_meta.duration):
                            logger.info(f"Episode '{episode.guid}': reusing cached audio {cached}")
                            raw_path, meta = cached, cached_meta
                            continue
                        logger.info(
                            f"Episode '{episode.guid}': cached audio {cached} is not the transcribed audio; discarding"
                        )
                        cached.unlink(missing_ok=True)
                    logger.info(f"Episode '{episode.guid}': no cached audio; re-downloading")
                    download_url = (
                        fresh_urls.get(episode.guid)
                        or episode.source_url
                        or episode.url
                    )
                    self._emit_stage(episode.guid, "download", "started", feed_slug)
                    raw_path = await self._episode_downloader.download(
                        episode.guid, download_url, on_progress=_on_dl_progress
                    )
                    meta = await self._audio_prober.probe(episode.guid, raw_path)
                    self._emit_stage(episode.guid, "download", "completed", feed_slug)
                    if meta is None:
                        msg = f"Episode '{episode.guid}': expected audio metadata but got None"
                        raise RuntimeError(msg)
                    if not _same_audio(transcribed_s, meta.duration):
                        logger.warning(
                            f"Episode '{episode.guid}': re-downloaded audio is {meta.duration:.1f}s, "
                            f"transcribed audio was "
                            f"{f'{transcribed_s:.1f}s' if transcribed_s is not None else 'unknown'}; re-transcribing"
                        )
                        await stores.episode.reset_episode(episode.guid, from_stage="transcribe")
                        stores.transcribed_guids.discard(episode.guid)
                        stores.extracted_guids.discard(episode.guid)
                        stores.ad_detected_guids.discard(episode.guid)
                    continue

                # ── Guard 2: ad detection result cached → export audio ─────────
                if episode.guid in stores.ad_detected_guids:
                    ad_segments = await stores.ad.get_segments_for_guid(episode.guid)
                    logger.info(
                        f"Episode '{episode.guid}': ad detection cached, "
                        f"loading {len(ad_segments)} segment(s) from DB"
                    )

                    total_ms = round(meta.duration * 1000)
                    cut_ranges = (
                        self._ad_parser.parse(
                            ad_segments,
                            min_duration_ms=self._config.app.ad_detection.min_duration,
                            min_confidence=self._config.app.ad_detection.min_confidence,
                            episode_ms=total_ms,
                        )
                        if ad_segments
                        else []
                    )

                    if cut_ranges:
                        speech = await stores.transcription.get_segments_for_guid(episode.guid)
                        cut_ranges = extend_to_file_edges(
                            cut_ranges, [(t.start_ms, t.end_ms) for t in speech], total_ms
                        )
                        # Move cut edges into nearby pauses; an optimisation, never fatal.
                        try:
                            silences = await self._silence_detector.detect(episode.guid, raw_path, meta.duration)
                        except FfmpegError as exc:
                            reason = "; ".join([exc.message, *exc.stderr.strip().splitlines()[-1:]])
                            logger.warning(
                                f"Episode '{episode.guid}': silence detection failed ({reason}); cutting unsnapped"
                            )
                            silences = []
                        cut_ranges = snap_to_silence(cut_ranges, silences, total_ms)
                        share = cut_share(cut_ranges, total_ms)
                        if share > _MAX_CUT_SHARE:
                            logger.warning(
                                f"Episode '{episode.guid}': ads would remove {share:.0%} of the episode "
                                f"(limit {_MAX_CUT_SHARE:.0%}); copying the original"
                            )
                            cut_ranges = []

                    if cut_ranges:
                        self._emit_stage(episode.guid, "edit", "started", feed_slug)
                        output_path = await self._audio_editor.edit(
                            episode.guid,
                            raw_path,
                            cut_ranges,
                            feed_slug,
                            episode.pub_date,
                            episode.title,
                            total_duration_s=meta.duration,
                        )
                        if output_path is not None:
                            new_url = FeedPublisher.episode_url(
                                self._config.app.base_url, feed_slug, episode.pub_date, episode.title,
                                self._config.app.output.file_type,
                            )
                            await self._record_output(stores, feed.title, episode.guid, output_path, new_url)
                            self._emit_stage(episode.guid, "edit", "completed", feed_slug)
                            return "edited"

                    # No qualifying cuts (or all audio classified as ads) — copy original.
                    logger.info(
                        f"Episode '{episode.guid}': no qualifying ad cuts — copying original audio to output"
                    )
                    _, dest_path, new_url = await self._episode_copier.copy(
                        episode.guid, raw_path, feed_slug, episode.pub_date, episode.title
                    )
                    await self._record_output(stores, feed.title, episode.guid, dest_path, new_url)
                    return "copied"

                # ── Guard 3: topic extracted → run ad detection ────────────────
                if episode.guid in stores.extracted_guids:
                    topic = await stores.topic.get_topic_for_guid(episode.guid)
                    t_segments = await stores.transcription.get_segments_for_guid(episode.guid)
                    logger.info(
                        f"Episode '{episode.guid}': loaded {len(t_segments)} transcription segment(s) from DB"
                    )
                    logger.info(
                        f"Episode '{episode.guid}': topic context "
                        f"{'available' if topic else 'unavailable'}"
                    )
                    segment_map = dict(enumerate(t_segments))
                    self._emit_stage(episode.guid, "ad-detect", "started", feed_slug)
                    try:
                        _, detections, ad_cost = await self._ad_detector.detect(
                            episode.guid, t_segments, topic,
                            episode_title=episode.title, description=episode.description,
                        )
                    except AdDetectionError as exc:
                        if exc.cost:  # the calls made before the failure were still billed
                            ad_cfg = self._config.app.models.ad_detection
                            await stores.cost.save_cost(
                                AdDetectionCost(provider=ad_cfg.provider, model=ad_cfg.model, cost=exc.cost),
                                guid=episode.guid,
                            )
                        raise
                    ad_segments = [
                        AdSegment(
                            guid=episode.guid,
                            start_ms=min(segment_map[i].start_ms for i in valid_indices),
                            end_ms=max(segment_map[i].end_ms for i in valid_indices),
                            confidence=d.confidence,
                            sponsor=d.sponsor,
                            ad_topic=d.ad_topic,
                            indices=valid_indices,
                        )
                        for d in detections
                        if (valid_indices := [i for i in d.indices if i in segment_map])
                    ]
                    await stores.ad.save_segments(episode.guid, ad_segments)
                    await stores.ad.mark_detected(episode.guid)
                    await stores.cost.save_cost(ad_cost, guid=episode.guid)
                    stores.ad_detected_guids.add(episode.guid)
                    self._emit_stage(episode.guid, "ad-detect", "completed", feed_slug)
                    continue

                # ── Guard 4: transcript exists → extract topic ─────────────────
                if episode.guid in stores.transcribed_guids:
                    transcription_text = await stores.transcription.get_transcription_text(episode.guid)
                    if transcription_text is None:
                        msg = f"Episode '{episode.guid}': transcription row exists but text is None"
                        raise RuntimeError(msg)
                    self._emit_stage(episode.guid, "topic", "started", feed_slug)
                    _, topic_obj, topic_cost = await self._topic_extractor.extract(
                        episode.guid,
                        feed.config_title,
                        episode.title,
                        feed.title,
                        transcription_text,
                        episode.description,
                    )
                    await stores.topic.save_topic(topic_obj)
                    await stores.cost.save_cost(topic_cost, guid=episode.guid)
                    stores.extracted_guids.add(episode.guid)
                    self._emit_stage(episode.guid, "topic", "completed", feed_slug)
                    continue

                # ── Guard 5: audio on disk → probe + preprocess + transcribe ───
                # Matches audio downloaded earlier this run (raw_path) or left
                # in the cache dir from a previous interrupted run.
                cached_audio = _cached_raw_audio(cache_dir, episode.guid)
                if raw_path is not None or cached_audio is not None:
                    if raw_path is None:
                        raw_path = cached_audio
                        logger.info(
                            f"Episode '{episode.guid}': cached audio found, transcription missing"
                        )
                    meta = await self._audio_prober.probe(episode.guid, raw_path)
                    await stores.audio_metadata.save_all([meta])
                    self._emit_stage(episode.guid, "preprocess", "started", feed_slug)
                    mono_path = await self._audio_preprocessor.preprocess(
                        episode.guid, raw_path, meta.duration, on_progress=_on_pp_progress
                    )
                    self._emit_stage(episode.guid, "preprocess", "completed", feed_slug)
                    self._emit_stage(episode.guid, "transcribe", "started", feed_slug)
                    try:
                        _, transcription, t_segments, cost = await self._transcriptor.transcribe(
                            episode.guid, mono_path
                        )
                    finally:
                        mono_path.unlink(missing_ok=True)
                        logger.debug(f"Episode '{episode.guid}': removed mono file {mono_path}")
                    await stores.transcription.save_transcription(transcription)
                    await stores.transcription.save_segments(t_segments)
                    await stores.cost.save_cost(cost, guid=episode.guid)
                    stores.transcribed_guids.add(episode.guid)
                    self._emit_stage(episode.guid, "transcribe", "completed", feed_slug)
                    continue

                # ── Bottom: no audio yet → download ───────────────────────────
                # Prefer the URL from the current-run RSS parse (fresh signed URL)
                # over the potentially stale URL stored in the database.
                logger.info(f"Episode '{episode.guid}' is new")
                url = fresh_urls.get(episode.guid, episode.url)
                self._emit_stage(episode.guid, "download", "started", feed_slug)
                raw_path = await self._episode_downloader.download(
                    episode.guid, url, on_progress=_on_dl_progress
                )
                self._emit_stage(episode.guid, "download", "completed", feed_slug)
                # Next iteration → guard 5 fires.

        finally:
            if raw_path is not None:
                raw_path.unlink(missing_ok=True)
                logger.debug(f"Episode '{episode.guid}': removed cached audio {raw_path}")

    async def _record_output(
        self, stores: _Stores, feed_title: str, guid: str, output_path: Path, url: str
    ) -> None:
        """Point the stored episode and the published feed item at an output file.

        The duration is probed from the file itself, so a cut episode advertises its
        shortened length rather than the source feed's.
        """
        file_size = output_path.stat().st_size  # noqa: ASYNC240
        meta = await self._audio_prober.probe(guid, output_path)
        duration = str(round(meta.duration))
        await stores.episode.update_episode_url(guid, url, file_size, duration=duration)
        await self._feed_publisher.update_episode_url(feed_title, guid, url, file_size, duration=duration)

    # ── Event helpers ─────────────────────────────────────────────────────────

    def _emit_stage(self, guid: str, stage: str, status: str, feed_slug: str) -> None:
        if self._event_bus is not None:
            self._event_bus.emit(PipelineEvent(
                type=PipelineEventType.EPISODE_STAGE_CHANGED,
                payload={"guid": guid, "stage": stage, "status": status, "feed_slug": feed_slug},
            ))

    # ── Progress callbacks ─────────────────────────────────────────────────────

    async def _on_download_progress(self, guid: str, percent: float) -> None:
        """Log episode download progress.

        Args:
            guid: Episode GUID being downloaded.
            percent: Progress in ``[0.0, 1.0]``.  ``0.0`` means starting;
                ``1.0`` means complete.

        """
        if percent == 0.0:
            logger.debug(f"Downloading episode '{guid}' \u2026")
        elif percent == 1.0:
            if sys.stderr.isatty():
                sys.stderr.write("\n")
                sys.stderr.flush()
            logger.debug(f"Episode '{guid}' downloaded.")
        elif sys.stderr.isatty():
            sys.stderr.write(f"\r  Episode '{guid}': {percent:.0%}")
            sys.stderr.flush()

    async def _on_preprocess_progress(self, guid: str, percent: float) -> None:
        """Log episode preprocessing progress.

        Args:
            guid: Episode GUID being preprocessed.
            percent: Progress in ``[0.0, 1.0]``.  ``0.0`` means starting;
                ``1.0`` means complete.

        """
        if percent == 0.0:
            logger.debug(f"Preprocessing episode '{guid}' \u2026")
        elif percent == 1.0:
            if sys.stderr.isatty():
                sys.stderr.write("\n")
                sys.stderr.flush()
            logger.debug(f"Episode '{guid}' preprocessed.")
        elif sys.stderr.isatty():
            sys.stderr.write(f"\r  Episode '{guid}': {percent:.0%}")
            sys.stderr.flush()

    async def _trim_output_dir(self, output_feed_dir: Path, episodes_to_keep: int) -> None:
        if not output_feed_dir.is_dir():  # noqa: ASYNC240
            return

        def _pub_date_from_stem(stem: str) -> datetime:
            try:
                return datetime.strptime(stem[:10], "%d.%m.%Y")  # noqa: DTZ007
            except ValueError:
                return datetime.min  # noqa: DTZ901

        files = [f for f in output_feed_dir.iterdir() if f.is_file()]  # noqa: ASYNC240
        # ".<date>-<slug>.<ext>" files are partial writes from a crashed encode/copy (the feed's
        # episodes are processed by now, so none is in flight): remove them. Other dotfiles
        # (e.g. sync markers) belong to someone else: keep them. No dotfile counts as an episode.
        for partial in [
            f for f in files if f.name.startswith(".") and _pub_date_from_stem(f.name[1:]) != datetime.min  # noqa: DTZ901
        ]:
            partial.unlink()
            logger.info(f"[{output_feed_dir.name}] removed partial output file: {partial.name}")
        files = sorted(
            [f for f in files if not f.name.startswith(".")],
            key=lambda f: _pub_date_from_stem(f.stem),
            reverse=True,
        )
        for file in files[episodes_to_keep:]:
            file.unlink()
            logger.info(f"[{output_feed_dir.name}] trimmed orphaned episode file: {file.name}")
