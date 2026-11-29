"""Read-only DB viewer routes — GET /api/v1/db/episodes|transcriptions|ads|costs."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

import yaml
from aiohttp import web
from pydantic import ValidationError
from slugify import slugify

from components.feed_publisher import FeedPublisher
from config.config_loader import AppConfig, FeedConfig
from database.connection import ReadOnlyDatabase

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

logger = logging.getLogger(__name__)

_SQL_EPISODES = """
SELECT
    e.id, e.podcast, e.guid, e.title, e.pubdate, e.skipped,
    e.url, e.description, e.explicit, e.duration, e.image_url,
    e.episode_type, e.itunes_author, e.itunes_subtitle, e.itunes_summary,
    e.content_encoded, e.link, e.author, e.itunes_title,
    e.episode_number, e.season_number, e.itunes_block, e.length, e.source_url,
    eam.duration AS audio_duration,
    CASE
        WHEN e.skipped = 1 THEN 'skipped'
        WHEN adr.guid IS NOT NULL THEN 'processed'
        WHEN t.guid IS NOT NULL THEN 'transcribed'
        WHEN eam.guid IS NOT NULL THEN 'downloaded'
        ELSE 'pending'
    END AS pipeline_state_db
FROM episodes e
LEFT JOIN episode_audio_metadata eam ON e.guid = eam.guid
LEFT JOIN transcriptions t ON e.guid = t.guid
LEFT JOIN ad_detection_runs adr ON e.guid = adr.guid
{where}
ORDER BY e.pubdate IS NULL ASC, e.pubdate DESC
LIMIT ? OFFSET ?
"""

_EPISODE_COLUMNS = [
    "id", "podcast", "guid", "title", "pubdate", "skipped",
    "url", "description", "explicit", "duration", "image_url",
    "episode_type", "itunes_author", "itunes_subtitle", "itunes_summary",
    "content_encoded", "link", "author", "itunes_title",
    "episode_number", "season_number", "itunes_block", "length", "source_url",
    "audio_duration",
    "pipeline_state_db",
]


def _resolve_slug(slug: str, feeds: list) -> str | None:
    """Return the feed title whose slugified name matches slug, or None."""
    for feed in feeds:
        if slugify(feed.title) == slug:
            return feed.title
    return None


def _load_feeds(config_path: Path) -> list[FeedConfig]:
    """Read the feed list from config.yaml; empty when the file is missing or invalid."""
    try:
        with config_path.open() as f:
            raw = yaml.safe_load(f)
        return AppConfig.model_validate(raw).feeds
    except (OSError, ValidationError):
        return []


def _is_complete(row_pubdate: str | None, title: str | None, podcast: str | None, output_dir: Path) -> bool:
    """Return True if the episode's output file exists on disk."""
    if row_pubdate is None or title is None or podcast is None:
        return False
    return bool(FeedPublisher.find_episode_files(output_dir, datetime.fromisoformat(row_pubdate), title))


def _row_to_episode_dict(row: Sequence, output_dir: Path) -> dict:  # type: ignore[type-arg]
    """Map an `_SQL_EPISODES` row to the API episode shape, resolving `complete` from disk."""
    row_dict = dict(zip(_EPISODE_COLUMNS, row, strict=False))
    pipeline_state_db: str = row_dict.pop("pipeline_state_db")

    if pipeline_state_db != "skipped":
        pipeline_state = (
            "complete"
            if _is_complete(row_dict["pubdate"], row_dict["title"], row_dict["podcast"], output_dir)
            else pipeline_state_db
        )
    else:
        pipeline_state = "skipped"

    row_dict["feed_slug"] = slugify(row_dict["podcast"])
    row_dict["pipeline_state"] = pipeline_state
    return row_dict


def create_db_router(db_path: Path, output_dir: Path, config_path: Path) -> web.RouteTableDef:  # noqa: C901, PLR0915
    """Build and return a RouteTableDef with 4 read-only GET handlers registered.

    Args:
        db_path: Path to the SQLite database file.
        output_dir: Path to the processed audio output directory.
        config_path: Path to the config.yaml file on disk (for slug reverse-lookup).

    Returns:
        RouteTableDef with DB viewer handlers registered.

    """
    routes = web.RouteTableDef()

    @routes.get("/api/v1/db/episodes")
    async def get_episodes(request: web.Request) -> web.Response:
        try:
            limit = int(request.rel_url.query.get("limit", 50))
            offset = int(request.rel_url.query.get("offset", 0))
        except ValueError:
            raise web.HTTPBadRequest(
                text='{"error": "offset and limit must be integers"}',
                content_type="application/json",
            ) from None
        if not (1 <= limit <= 200) or offset < 0:  # noqa: PLR2004
            raise web.HTTPBadRequest(
                text='{"error": "limit must be 1-200 and offset must be >= 0"}',
                content_type="application/json",
            )

        conditions: list[str] = []
        params: list[object] = []

        skipped = request.rel_url.query.get("skipped")
        if skipped is not None:
            if skipped not in ("true", "false"):
                raise web.HTTPBadRequest(
                    text='{"error": "skipped must be true or false"}',
                    content_type="application/json",
                )
            conditions.append("e.skipped = ?")
            params.append(1 if skipped == "true" else 0)

        feed_slug = request.rel_url.query.get("feed")
        if feed_slug is not None:
            podcast_title = _resolve_slug(feed_slug, _load_feeds(config_path))
            if podcast_title is None:
                return web.json_response([], headers={"X-Total-Count": "0"})
            conditions.append("e.podcast = ?")
            params.append(podcast_title)

        q = request.rel_url.query.get("q")
        if q:
            # instr, not LIKE: '%' and '_' in the search text match literally
            conditions.append("instr(lower(e.title), lower(?)) > 0")
            params.append(q)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        async with ReadOnlyDatabase(db_path) as db:
            cursor = await db.conn.execute(_SQL_EPISODES.format(where=where), (*params, limit, offset))
            rows = await cursor.fetchall()
            cursor = await db.conn.execute(f"SELECT COUNT(*) FROM episodes e {where}", params)  # noqa: S608
            total_row = await cursor.fetchone()

        result = [_row_to_episode_dict(row, output_dir) for row in rows]
        total = total_row[0] if total_row is not None else 0

        return web.json_response(result, headers={"X-Total-Count": str(total)})

    @routes.get("/api/v1/db/episodes/{guid}")
    async def get_episode(request: web.Request) -> web.Response:
        guid = request.match_info["guid"]
        async with ReadOnlyDatabase(db_path) as db:
            cursor = await db.conn.execute(_SQL_EPISODES.format(where="WHERE e.guid = ?"), (guid, 1, 0))
            row = await cursor.fetchone()
        if row is None:
            raise web.HTTPNotFound(
                text='{"error": "not found"}',
                content_type="application/json",
            )
        return web.json_response(_row_to_episode_dict(row, output_dir))

    @routes.get("/api/v1/db/transcriptions/{guid}")
    async def get_transcription(request: web.Request) -> web.Response:
        guid = request.match_info["guid"]
        async with ReadOnlyDatabase(db_path) as db:
            async with db.conn.execute(
                "SELECT transcription FROM transcriptions WHERE guid = ?", (guid,)
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise web.HTTPNotFound(
                    text='{"error": "not found"}',
                    content_type="application/json",
                )
            async with db.conn.execute(
                "SELECT start_ms, end_ms, text FROM transcription_segments WHERE guid = ? ORDER BY start_ms ASC",
                (guid,),
            ) as cursor:
                segments = await cursor.fetchall()

        return web.json_response({
            "guid": guid,
            "text": row[0],
            "segments": [{"start": r[0], "end": r[1], "text": r[2]} for r in segments],
        })

    @routes.get("/api/v1/db/topics/{guid}")
    async def get_topic(request: web.Request) -> web.Response:
        guid = request.match_info["guid"]
        async with ReadOnlyDatabase(db_path) as db, db.conn.execute(
            "SELECT topic, hosts, show FROM topic_extractions WHERE guid = ?", (guid,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise web.HTTPNotFound(
                text='{"error": "not found"}',
                content_type="application/json",
            )
        return web.json_response({"guid": guid, "topic": row[0], "hosts": row[1], "show": row[2]})

    @routes.get("/api/v1/db/ads/{guid}")
    async def get_ads(request: web.Request) -> web.Response:
        guid = request.match_info["guid"]
        async with ReadOnlyDatabase(db_path) as db:
            async with db.conn.execute(
                "SELECT id FROM ad_detection_runs WHERE guid = ?", (guid,)
            ) as cursor:
                run_row = await cursor.fetchone()
            if run_row is None:
                raise web.HTTPNotFound(
                    text='{"error": "not found"}',
                    content_type="application/json",
                )
            async with db.conn.execute(
                "SELECT start_ms, end_ms, confidence, sponsor, ad_topic "
                "FROM ad_segments WHERE guid = ? ORDER BY start_ms ASC",
                (guid,),
            ) as cursor:
                segs = await cursor.fetchall()

        return web.json_response({
            "guid": guid,
            "detected": True,
            "segments": [
                {"start_ms": r[0], "end_ms": r[1], "confidence": r[2], "sponsor": r[3], "ad_topic": r[4]}
                for r in segs
            ],
        })

    @routes.get("/api/v1/db/costs")
    async def get_costs(request: web.Request) -> web.Response:
        feed_slug = request.rel_url.query.get("feed")
        podcast_title: str | None = None
        if feed_slug is not None:
            podcast_title = _resolve_slug(feed_slug, _load_feeds(config_path))
            if podcast_title is None:
                return web.json_response({"total": 0.0, "by_model": [], "by_episode": []})

        async with ReadOnlyDatabase(db_path) as db:
            if podcast_title is not None:
                # Feed-filtered queries
                cursor = await db.conn.execute(
                    "SELECT SUM(ct.cost) AS total "
                    "FROM cost_tracking ct "
                    "JOIN episodes e ON ct.guid = e.guid "
                    "WHERE e.podcast = ?",
                    (podcast_title,),
                )
                total_row = await cursor.fetchone()
                total = total_row[0] if total_row and total_row[0] is not None else 0.0

                cursor = await db.conn.execute(
                    "SELECT ct.provider, ct.model, SUM(ct.cost) AS cost "
                    "FROM cost_tracking ct "
                    "JOIN episodes e ON ct.guid = e.guid "
                    "WHERE e.podcast = ? "
                    "GROUP BY ct.provider, ct.model",
                    (podcast_title,),
                )
                by_model_rows = await cursor.fetchall()

                cursor = await db.conn.execute(
                    "SELECT ct.guid, SUM(ct.cost) AS cost "
                    "FROM cost_tracking ct "
                    "JOIN episodes e ON ct.guid = e.guid "
                    "WHERE e.podcast = ? AND ct.guid IS NOT NULL "
                    "GROUP BY ct.guid",
                    (podcast_title,),
                )
                by_episode_rows = await cursor.fetchall()
            else:
                # Unfiltered queries
                cursor = await db.conn.execute("SELECT SUM(cost) AS total FROM cost_tracking")
                total_row = await cursor.fetchone()
                total = total_row[0] if total_row and total_row[0] is not None else 0.0

                cursor = await db.conn.execute(
                    "SELECT provider, model, SUM(cost) AS cost "
                    "FROM cost_tracking "
                    "GROUP BY provider, model",
                )
                by_model_rows = await cursor.fetchall()

                cursor = await db.conn.execute(
                    "SELECT guid, SUM(cost) AS cost "
                    "FROM cost_tracking "
                    "WHERE guid IS NOT NULL "
                    "GROUP BY guid",
                )
                by_episode_rows = await cursor.fetchall()

        return web.json_response({
            "total": total,
            "by_model": [{"provider": r[0], "model": r[1], "cost": r[2]} for r in by_model_rows],
            "by_episode": [{"guid": r[0], "cost": r[1]} for r in by_episode_rows],
        })

    return routes
