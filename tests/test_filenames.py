"""Tests for cache_stem — filesystem-safe cache file names from untrusted GUIDs."""

from __future__ import annotations

import re

import pytest

from utils.filenames import cache_stem

_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@pytest.mark.parametrize("guid", [
    "bd850134-b8ef-11f1-a392-e7633b6803d6",   # UUID
    "6b07052d37fa8fa0c47e9da1",               # hex id
    "ep.42",
    "episode_7",
])
def test_safe_guid_is_used_unchanged(guid: str) -> None:
    """Existing cache files keep their names, so nothing is downloaded again."""
    assert cache_stem(guid) == guid


@pytest.mark.parametrize("guid", [
    "tag:soundcloud,2010:tracks/123456",
    "https://example.com/?p=123",
    "../../config/config",
    "/etc/passwd",
    ".hidden",
    "a b",
    "a?b*[c]",
    "",
    "x" * 300,
    "épisode-1",
])
def test_unsafe_guid_becomes_a_single_safe_name(guid: str) -> None:
    stem = cache_stem(guid)
    assert _SAFE.match(stem), stem         # no separators, no leading dot, no metacharacters
    assert len(stem) <= 80
    assert stem == cache_stem(guid)         # stable across runs


def test_unsafe_guid_keeps_a_readable_part() -> None:
    assert cache_stem("tag:soundcloud,2010:tracks/123456").startswith("tag_soundcloud_2010_tracks_123456-")


def test_guids_that_read_alike_get_different_names() -> None:
    assert len({cache_stem(g) for g in ["a/b", "a:b", "a?b", "a b", "a_b-x/"]}) == 5
