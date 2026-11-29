"""Filesystem-safe file names derived from episode GUIDs."""

from __future__ import annotations

import hashlib
import re

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_GUID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_READABLE_MAX = 60


def cache_stem(guid: str) -> str:
    """Return the file-name stem used for an episode's cache files.

    GUIDs come from someone else's feed: URLs (``https://…/?p=1``), tag URIs
    (``tag:soundcloud,2010:tracks/1``) or anything else, including ``../``.  A GUID made
    only of letters, digits, ``.``, ``_`` and ``-`` (not starting with ``.``) is used
    unchanged; any other becomes its safe characters plus a short hash of the full
    GUID, so it is one plain file name and distinct GUIDs never share one.
    """
    if _SAFE_GUID.match(guid):
        return guid
    readable = _UNSAFE.sub("_", guid).strip("._-")[:_READABLE_MAX] or "episode"
    digest = hashlib.sha256(guid.encode()).hexdigest()[:12]
    return f"{readable}-{digest}"
