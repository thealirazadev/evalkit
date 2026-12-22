"""Disk cache under .evalkit/cache/: key hash, read, write.

Responses are cached so an unchanged suite re-runs with zero provider calls. The key
is a SHA-256 over the canonical JSON of the request identity, so any change to the
endpoint (base URL), model, system/prompt text, params, or sample index produces a
different key and a fresh call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("evalkit")

CACHE_VERSION = 1

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(text: str) -> int:
    """Parse a duration like '7d' or '12h' into whole seconds; raise ValueError if malformed."""
    match = _DURATION_RE.match(text)
    if not match:
        raise ValueError("expected a whole number followed by s, m, h, d, or w (e.g. 7d)")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]


def cache_key(
    base_url: str | None,
    model: str,
    system: str | None,
    prompt: str,
    params: dict[str, Any],
    sample: int,
) -> str:
    """SHA-256 of the canonical request identity; stable across runs, sensitive to any change.

    ``base_url`` is part of the identity: the same model id served by two different
    endpoints can return different responses, so keying without it would let one endpoint
    silently serve another's cached result.
    """
    payload = {
        "base_url": base_url,
        "model": model,
        "system": system,
        "prompt": prompt,
        "params": params,
        "sample": sample,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class CacheEntry:
    """A stored provider response with the accounting captured at fetch time."""

    response_text: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    created_at: str
    model: str
    version: int = CACHE_VERSION
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def _entry_path(cache_root: Path, key: str) -> Path:
    return cache_root / key[:2] / f"{key}.json"


def _is_count(value: object) -> bool:
    """True for a non-negative int; bool is excluded even though it subclasses int."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_tool_call(value: object) -> bool:
    return isinstance(value, dict) and isinstance(value.get("name"), str)


def _entry_from_dict(data: Any) -> CacheEntry | None:
    """Build a ``CacheEntry`` from decoded JSON, or None when any field has the wrong type.

    A file can be valid JSON yet hold the wrong shape (a hand edit, a partial write from
    another tool, a stale format). Every field the runner does arithmetic or string work
    on is checked here, so a bad entry is a cache miss rather than a crash mid-run.
    """
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return None
    response_text = data.get("response_text")
    prompt_tokens = data.get("prompt_tokens")
    completion_tokens = data.get("completion_tokens")
    latency_ms = data.get("latency_ms")
    created_at = data.get("created_at", "")
    model = data.get("model", "")
    tool_calls = data.get("tool_calls")
    if tool_calls is None:
        tool_calls = []
    if not (
        isinstance(response_text, str)
        and (prompt_tokens is None or _is_count(prompt_tokens))
        and (completion_tokens is None or _is_count(completion_tokens))
        and _is_count(latency_ms)
        and isinstance(created_at, str)
        and isinstance(model, str)
        and isinstance(tool_calls, list)
        and all(_is_tool_call(call) for call in tool_calls)
    ):
        return None
    return CacheEntry(
        response_text=response_text,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        created_at=created_at,
        model=model,
        version=CACHE_VERSION,
        tool_calls=tool_calls,
    )


def read_cache(cache_root: Path, key: str) -> CacheEntry | None:
    """Return the stored entry, or None on a miss or a corrupt/version-mismatched file.

    Corruption is self-healing: unreadable JSON, a version mismatch, or a field of the
    wrong type is treated as a miss so the caller refetches (and overwrites the entry),
    and the run never crashes on cache damage.
    """
    path = _entry_path(cache_root, key)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("cache read treated as miss (corrupt) key=%s error=%s", key, exc)
        return None
    entry = _entry_from_dict(data)
    if entry is None:
        logger.debug("cache read treated as miss (invalid entry) key=%s", key)
    return entry


def write_cache(cache_root: Path, key: str, entry: CacheEntry) -> None:
    """Write an entry atomically; a write failure degrades to no caching, never a crash.

    The bytes are staged in a temp file unique to this write and then moved into place, so
    concurrent writers of the same key (two cases with the same request, or two processes
    sharing a cache) each land a whole entry; the last one to finish wins.
    """
    path = _entry_path(cache_root, key)
    tmp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(entry), ensure_ascii=False))
        os.replace(tmp, path)
        tmp = None
    except (OSError, UnicodeError) as exc:  # UnicodeError: text that cannot be UTF-8
        logger.debug("cache write failed key=%s error=%s", key, exc)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def clear_cache(cache_root: Path, older_than_seconds: int | None = None) -> int:
    """Delete cached response entries under ``cache_root``; return how many were removed.

    With ``older_than_seconds`` set, only entries whose modification time is older than that
    many seconds are removed. A missing cache directory removes nothing and returns 0.
    """
    if not cache_root.exists():
        return 0
    cutoff = time.time() - older_than_seconds if older_than_seconds is not None else None
    removed = 0
    for entry in cache_root.glob("*/*.json"):
        try:
            if cutoff is not None and entry.stat().st_mtime > cutoff:
                continue
            entry.unlink()
            removed += 1
        except OSError as exc:
            logger.debug("cache clear skipped path=%s error=%s", entry, exc)
    # Temp files left by an interrupted write are not entries and are not counted, but they
    # go too (subject to the same age filter) so the shard directories can be pruned.
    for leftover in cache_root.glob("*/*.tmp"):
        try:
            if cutoff is not None and leftover.stat().st_mtime > cutoff:
                continue
            leftover.unlink()
        except OSError as exc:
            logger.debug("cache clear skipped path=%s error=%s", leftover, exc)
    _prune_empty_shards(cache_root)
    return removed


def _prune_empty_shards(cache_root: Path) -> None:
    """Remove now-empty shard directories left behind after clearing entries."""
    try:
        shards = list(cache_root.iterdir())
    except OSError:
        return
    for shard in shards:
        if shard.is_dir():
            try:
                shard.rmdir()  # only succeeds when the shard is empty
            except OSError:
                pass
