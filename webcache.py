"""Content-addressed analysis cache for the web UI.

A cache key is the SHA-256 of the source file's bytes combined with
``ANALYZER_VERSION``. Content addressing means identical scores share one entry
regardless of folder, and bumping ``ANALYZER_VERSION`` invalidates everything.
The same key doubles as the ``cache_id`` the web page uses for exports.

In-memory: key -> entry (score, analysis, explanation, cache_id, timestamp,
source_path, source_name).
On disk (.cache/): <key>.json (analysis + explanation) plus <key>.source<ext>
(a copy of the source score) so an upload can still be re-exported after its
temporary file is deleted.
"""

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import traceback
from pathlib import Path

from analyzer.parser import parse_score
from llm.explain import generate_explanation
from core.pipeline import run_analysis

log = logging.getLogger("sheet_music_analyzer")

ANALYZER_VERSION = 2

_analysis_cache: dict[str, dict] = {}
# Flask's dev server is threaded by default, so "Analyze All" can interleave
# with a manual analyze/export. Guard mutations of the cache dict.
_cache_lock = threading.RLock()


def _is_cache_key(key: str) -> bool:
    """True if ``key`` looks like one of our 64-char hex content keys."""
    return len(key) == 64 and all(c in "0123456789abcdef" for c in key)


def _cache_key_from_bytes(source_bytes: bytes) -> str:
    """Return the content+version cache key for the given source bytes."""
    h = hashlib.sha256()
    h.update(str(ANALYZER_VERSION).encode("utf-8"))
    h.update(source_bytes)
    return h.hexdigest()


def _cache_key(filepath: str) -> str:
    """Return the content+version cache key for a file on disk."""
    with open(filepath, "rb") as f:
        return _cache_key_from_bytes(f.read())


def _disk_json_path(key: str) -> Path:
    from config import CACHE_DIR
    return CACHE_DIR / f"{key}.json"


def _disk_source_path(key: str, suffix: str) -> Path:
    from config import CACHE_DIR
    return CACHE_DIR / f"{key}.source{(suffix or '').lower()}"


def _atomic_write(path: Path, data: bytes):
    """Write ``data`` to ``path`` atomically (temp file + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cache_save_disk(key: str, entry: dict):
    """Persist analysis + explanation to disk (skip score — not serializable)."""
    try:
        source_path = entry.get("source_path")
        disk_data = {
            "analyzer_version": ANALYZER_VERSION,
            "analysis": entry["analysis"],
            "explanation": entry.get("explanation"),
            "cache_id": key,
            "timestamp": entry.get("timestamp", 0),
            "source_name": entry.get("source_name"),
            "source_filename": Path(source_path).name if source_path else None,
        }
        payload = json.dumps(disk_data, default=str, ensure_ascii=False).encode("utf-8")
        _atomic_write(_disk_json_path(key), payload)
        log.debug("Cache saved to disk: %s.json", key)
    except Exception as e:
        log.warning("Failed to save cache to disk: %s", e)


def _cache_store(key: str, score, analysis, explanation, source_bytes: bytes,
                 source_name: str, suffix: str) -> dict:
    """Store an analysis in memory + on disk (JSON plus a source-score copy)."""
    source_path = _disk_source_path(key, suffix)
    entry = {
        "score": score,
        "analysis": analysis,
        "explanation": explanation,
        "cache_id": key,
        "timestamp": time.time(),
        "source_path": str(source_path),
        "source_name": source_name,
    }
    try:
        _atomic_write(source_path, source_bytes)
    except Exception as e:
        log.warning("Failed to store source copy: %s", e)
        entry["source_path"] = None

    with _cache_lock:
        _analysis_cache[key] = entry
    _cache_save_disk(key, entry)
    log.debug("Cached analysis as %s (key=%s, %d entries)",
              key[:12], key, len(_analysis_cache))
    return entry


def _cache_get_entry(key: str) -> dict | None:
    """Return the cache entry for ``key`` (memory, else lazily from disk)."""
    if not _is_cache_key(key):
        return None
    with _cache_lock:
        entry = _analysis_cache.get(key)
    if entry is not None:
        return entry

    path = _disk_json_path(key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("Failed to load cache file %s: %s", path.name, e)
        return None
    if data.get("analyzer_version") != ANALYZER_VERSION:
        return None

    source_filename = data.get("source_filename")
    entry = {
        "score": None,  # lazy — re-parsed from the cached source copy when needed
        "analysis": data["analysis"],
        "explanation": data.get("explanation"),
        "cache_id": key,
        "timestamp": data.get("timestamp", 0),
        "source_path": str(path.parent / source_filename) if source_filename else None,
        "source_name": data.get("source_name"),
    }
    with _cache_lock:
        _analysis_cache[key] = entry
    return entry


def _cache_load_disk():
    """Load current-format cached analyses from disk on startup.

    Anything from the old path-keyed format (or another analyzer version) is
    ignored and removed rather than crashing the load.
    """
    from config import CACHE_DIR
    if not CACHE_DIR.is_dir():
        return
    count = 0
    for f in CACHE_DIR.glob("*.json"):
        if not _is_cache_key(f.stem):
            log.debug("Removing legacy cache file: %s", f.name)
            f.unlink(missing_ok=True)
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("analyzer_version") != ANALYZER_VERSION:
                log.debug("Removing cache from another analyzer version: %s", f.name)
                f.unlink(missing_ok=True)
                continue
        except Exception as e:
            log.warning("Failed to load cache file %s: %s", f.name, e)
            continue
        if _cache_get_entry(f.stem) is not None:
            count += 1
    if count:
        log.info("Loaded %d cached analyses from disk", count)


def _cache_entry_for_path(filepath: str) -> dict | None:
    """Return the cache entry for a source file, keyed by its current bytes."""
    try:
        return _cache_get_entry(_cache_key(filepath))
    except OSError:
        return None


def _entry_score(entry: dict):
    """Ensure the entry has a parsed score. Returns None if parsing fails."""
    if entry.get("score") is not None:
        return entry["score"]
    source = entry.get("source_path")
    if source and Path(source).is_file():
        try:
            log.info("Re-parsing score for export: %s", Path(source).name)
            entry["score"] = parse_score(source)
        except Exception as e:
            log.error("Failed to re-parse score: %s", e)
    return entry.get("score")


def analyze_and_cache(path: str, skip_llm: bool, force: bool = False,
                      original_name: str | None = None) -> dict:
    """Analyze a source file (or reuse its content-addressed cache entry).

    Returns the cache entry. ``entry["cached"]`` reports whether this call hit
    the cache. Set ``force=True`` to ignore any existing entry and re-analyze.
    """
    with open(path, "rb") as f:
        source_bytes = f.read()
    key = _cache_key_from_bytes(source_bytes)
    name = original_name or Path(path).name

    entry = None if force else _cache_get_entry(key)
    if entry is None:
        analysis, score = run_analysis(
            path, use_llm=not skip_llm, title_fallback=name,
        )
        explanation = None
        if not skip_llm:
            try:
                explanation = generate_explanation(analysis)
            except Exception as e:
                log.warning("LLM explanation failed: %s", e)
                log.debug(traceback.format_exc())
        entry = _cache_store(
            key, score, analysis, explanation,
            source_bytes=source_bytes, source_name=name,
            suffix=Path(name).suffix,
        )
        entry["cached"] = False
    else:
        entry["cached"] = True
        # Fill in a missing explanation if LLM output is now requested.
        if entry.get("explanation") is None and not skip_llm:
            try:
                entry["explanation"] = generate_explanation(entry["analysis"])
                _cache_save_disk(key, entry)
            except Exception as e:
                log.warning("LLM explanation failed: %s", e)
                log.debug(traceback.format_exc())
    return entry
