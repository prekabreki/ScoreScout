#!/usr/bin/env python3
"""Sheet Music Analyzer — Web interface."""

import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, request, jsonify, send_file

from analyzer.parser import parse_score, SUPPORTED_EXTENSIONS
from llm.explain import generate_explanation
from output.html import render_html
from export.render import get_available_formats
from core.pipeline import run_analysis
from core import export as core_export

log = logging.getLogger("sheet_music_analyzer")

# ── Analysis cache (in-memory + disk persistence) ──
# A cache key is the SHA-256 of the source file's bytes combined with
# ANALYZER_VERSION. Content addressing means identical scores share one entry
# regardless of folder, and bumping ANALYZER_VERSION invalidates everything.
# The same key doubles as the ``cache_id`` the web page uses for exports.
#
# In-memory: key -> entry (score, analysis, explanation, cache_id, timestamp,
# source_path, source_name).
# On disk (.cache/): <key>.json (analysis + explanation) plus <key>.source<ext>
# (a copy of the source score) so an upload can still be re-exported after its
# temporary file is deleted.
ANALYZER_VERSION = 1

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


def _path_within(resolved: Path, lib: Path) -> bool:
    """True if ``resolved`` lies inside ``lib`` (containment, not str-prefix).

    Uses Path.is_relative_to so a sibling directory whose name merely starts
    with the library path (e.g. ".../Piano_backup" vs ".../Piano") is rejected.
    """
    try:
        return resolved.is_relative_to(lib.resolve())
    except ValueError:
        return False


# ── Library folders ──
# Override with PIANO_FORMATTER_LIBRARY_DIRS (os.pathsep-separated); otherwise
# fall back to a sensible per-OS default. Windows keeps the OneDrive\Piano
# layout (home-relative, so it works for any user account).
def _default_library_dirs() -> list[Path]:
    if sys.platform == "win32":
        return [Path.home() / "OneDrive" / "Piano" / "mscz"]
    return [Path.home() / "Piano" / "mscz"]


_env_library_dirs = os.environ.get("PIANO_FORMATTER_LIBRARY_DIRS", "")
LIBRARY_DIRS = (
    [Path(p) for p in _env_library_dirs.split(os.pathsep) if p]
    if _env_library_dirs
    else _default_library_dirs()
)


def _is_mscz_source(filepath: str) -> bool:
    """Check if the source file is a .mscz."""
    return Path(filepath).suffix.lower() == ".mscz"


def setup_logging():
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)-35s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler("analyzer_debug.log", mode="w", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    ch = logging.StreamHandler(sys.stderr)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(levelname)-8s  %(message)s"))
    root.addHandler(ch)
    logging.getLogger("music21").setLevel(logging.WARNING)


def scan_library() -> list[dict]:
    """Scan the hardcoded library dirs for supported files."""
    files = []
    for folder in LIBRARY_DIRS:
        if not folder.is_dir():
            log.warning("Library folder not found: %s", folder)
            continue
        for f in sorted(folder.iterdir()):
            if f.suffix.lower() in SUPPORTED_EXTENSIONS:
                cached = _cache_entry_for_path(str(f)) is not None
                files.append({
                    "name": f.stem,
                    "ext": f.suffix.lower(),
                    "path": str(f),
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "folder": folder.name,
                    "cached": cached,
                })
    log.info("Library scan: found %d files across %d folders", len(files), len(LIBRARY_DIRS))
    return files


app = Flask(__name__)
# Cap upload size — scores are small (MusicXML/.mxl/.mscz rarely exceed a few MB).
# Anything larger is rejected with HTTP 413 before it is read into memory.
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB

UPLOAD_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sheet Music Analyzer</title>
<style>
:root {
    --bg: #0f1117;
    --surface: #1a1d27;
    --surface2: #242836;
    --border: #2e3348;
    --text: #e2e4ed;
    --text-muted: #8b8fa3;
    --accent: #7c6ef0;
    --accent-hover: #6a5bd6;
    --accent-glow: rgba(124, 110, 240, 0.2);
    --green: #4ade80;
    --red: #f87171;
    --yellow: #facc15;
    --radius: 14px;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    padding: 2rem;
}
.page {
    max-width: 720px;
    margin: 0 auto;
}
h1 {
    font-size: 2.2rem;
    font-weight: 800;
    text-align: center;
    margin-bottom: 0.3rem;
    background: linear-gradient(135deg, var(--accent), #a78bfa);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
}
.subtitle {
    color: var(--text-muted);
    font-size: 0.95rem;
    text-align: center;
    margin-bottom: 2rem;
}

/* ── Tabs ── */
.tabs {
    display: flex;
    border-bottom: 1px solid var(--border);
    margin-bottom: 1.5rem;
    gap: 0;
}
.tab {
    padding: 0.6rem 1.5rem;
    font-size: 0.9rem;
    font-weight: 600;
    color: var(--text-muted);
    background: none;
    border: none;
    border-bottom: 2px solid transparent;
    cursor: pointer;
    transition: all 0.2s;
}
.tab:hover { color: var(--text); }
.tab.active {
    color: var(--accent);
    border-bottom-color: var(--accent);
}
.tab-panel { display: none; }
.tab-panel.active { display: block; }

/* ── Library file list ── */
.search-box {
    width: 100%;
    padding: 0.65rem 1rem;
    font-size: 0.95rem;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    color: var(--text);
    outline: none;
    margin-bottom: 1rem;
    transition: border-color 0.2s;
}
.search-box:focus { border-color: var(--accent); }
.search-box::placeholder { color: var(--text-muted); opacity: 0.5; }

.file-list {
    max-height: 420px;
    overflow-y: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--surface);
}
.file-list::-webkit-scrollbar { width: 6px; }
.file-list::-webkit-scrollbar-track { background: transparent; }
.file-list::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }

.file-item {
    display: flex;
    align-items: center;
    padding: 0.7rem 1rem;
    cursor: pointer;
    border-bottom: 1px solid var(--border);
    transition: background 0.15s;
    gap: 0.75rem;
}
.file-item:last-child { border-bottom: none; }
.file-item:hover { background: var(--surface2); }
.file-item.selected {
    background: var(--accent-glow);
    border-left: 3px solid var(--accent);
}
.file-item .fi-name {
    flex: 1;
    font-size: 0.9rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.file-item .fi-ext {
    font-size: 0.7rem;
    font-weight: 600;
    color: var(--accent);
    background: var(--accent-glow);
    padding: 0.15rem 0.45rem;
    border-radius: 4px;
    text-transform: uppercase;
    flex-shrink: 0;
}
.file-item .fi-folder {
    font-size: 0.75rem;
    color: var(--text-muted);
    flex-shrink: 0;
}
.file-item .fi-cached {
    font-size: 0.65rem;
    font-weight: 600;
    color: #22c55e;
    background: rgba(34, 197, 94, 0.1);
    padding: 0.1rem 0.4rem;
    border-radius: 4px;
    flex-shrink: 0;
}
.file-item .fi-size {
    font-size: 0.75rem;
    color: var(--text-muted);
    flex-shrink: 0;
    width: 55px;
    text-align: right;
}
.empty-msg {
    padding: 2rem;
    text-align: center;
    color: var(--text-muted);
    font-size: 0.9rem;
}

/* ── Drop zone ── */
.dropzone {
    border: 2px dashed var(--border);
    border-radius: var(--radius);
    padding: 3rem 2rem;
    cursor: pointer;
    transition: all 0.25s ease;
    background: var(--surface);
    position: relative;
    text-align: center;
}
.dropzone:hover, .dropzone.dragover {
    border-color: var(--accent);
    background: rgba(124, 110, 240, 0.05);
    box-shadow: 0 0 30px var(--accent-glow);
}
.dropzone-icon { font-size: 3rem; margin-bottom: 1rem; opacity: 0.6; }
.dropzone-text { font-size: 1.05rem; color: var(--text-muted); margin-bottom: 0.3rem; }
.dropzone-hint { font-size: 0.8rem; color: var(--text-muted); opacity: 0.6; }
.dropzone input[type="file"] {
    position: absolute; inset: 0; opacity: 0; cursor: pointer;
}
.file-name-display {
    margin-top: 1rem;
    font-size: 0.9rem;
    color: var(--green);
    min-height: 1.4em;
    text-align: center;
}

/* ── Shared bottom section ── */
.bottom {
    text-align: center;
    margin-top: 1.5rem;
}
.options {
    display: flex;
    gap: 1.5rem;
    justify-content: center;
    margin-bottom: 1.2rem;
    flex-wrap: wrap;
}
.option {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-size: 0.9rem;
    color: var(--text-muted);
    cursor: pointer;
}
.option input[type="checkbox"] {
    accent-color: var(--accent);
    width: 16px; height: 16px;
}
.analyze-btn {
    display: inline-flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.85rem 2.5rem;
    font-size: 1.05rem;
    font-weight: 600;
    color: white;
    background: var(--accent);
    border: none;
    border-radius: 10px;
    cursor: pointer;
    transition: all 0.2s;
}
.analyze-btn:hover:not(:disabled) {
    background: var(--accent-hover);
    box-shadow: 0 4px 20px var(--accent-glow);
    transform: translateY(-1px);
}
.analyze-btn:disabled { opacity: 0.4; cursor: not-allowed; }

.progress {
    margin-top: 1.5rem;
    min-height: 2.5rem;
    text-align: center;
}
.spinner {
    display: inline-block;
    width: 20px; height: 20px;
    border: 2.5px solid var(--border);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
    vertical-align: middle;
    margin-right: 0.5rem;
}
@keyframes spin { to { transform: rotate(360deg); } }
.status-text { color: var(--text-muted); font-size: 0.9rem; }
.error-text {
    color: var(--red); font-size: 0.9rem;
    max-width: 580px; margin: 0 auto; text-align: left;
    background: rgba(248, 113, 113, 0.08);
    border: 1px solid rgba(248, 113, 113, 0.2);
    border-radius: 8px; padding: 0.8rem 1rem;
    white-space: pre-wrap; word-break: break-word;
}
</style>
</head>
<body>

<div class="page">
    <h1>Sheet Music Analyzer</h1>
    <p class="subtitle">Pick a .mscz from your library or drop a file in</p>

    <!-- Tabs -->
    <div class="tabs">
        <button class="tab active" data-tab="library">My Library</button>
        <button class="tab" data-tab="upload">Upload File</button>
    </div>

    <!-- Library tab -->
    <div class="tab-panel active" id="panel-library">
        <div style="display:flex;gap:0.5rem;align-items:center;">
            <input type="text" class="search-box" id="searchBox"
                   placeholder="Search your files..." autocomplete="off" style="flex:1;">
            <button id="refreshBtn" title="Rescan library folders"
                    style="padding:0.5rem 0.75rem;background:var(--surface2);color:var(--text-muted);border:1px solid var(--border);border-radius:8px;cursor:pointer;font-size:0.85rem;flex-shrink:0;transition:all 0.15s;"
                    onmouseover="this.style.background='var(--accent)';this.style.color='white';this.style.borderColor='var(--accent)'"
                    onmouseout="this.style.background='var(--surface2)';this.style.color='var(--text-muted)';this.style.borderColor='var(--border)'">&#x21bb; Refresh</button>
        </div>
        <div class="file-list" id="fileList"></div>
    </div>

    <!-- Upload tab -->
    <div class="tab-panel" id="panel-upload">
        <div class="dropzone" id="dropzone">
            <div class="dropzone-icon">&#119070;</div>
            <div class="dropzone-text">Drop your sheet music here, or click to browse</div>
            <div class="dropzone-hint">.mscz &middot; .musicxml &middot; .mxl &middot; .mscx</div>
            <input type="file" id="fileInput" name="file"
                   accept=".musicxml,.mxl,.xml,.mscz,.mscx">
        </div>
        <div class="file-name-display" id="uploadFileName"></div>
    </div>

    <!-- Shared bottom -->
    <div class="bottom">
        <div class="options">
            <label class="option">
                <input type="checkbox" id="skipLlm">
                Skip AI explanation
            </label>
        </div>
        <button class="analyze-btn" id="analyzeBtn" disabled>Analyze</button>
        <button class="analyze-btn" id="reanalyzeBtn" disabled style="background:var(--surface2);color:var(--text);border:1px solid var(--border);">Re-analyze</button>
        <button class="analyze-btn" id="analyzeAllBtn" style="background:var(--surface2);color:var(--text);border:1px solid var(--border);">Analyze All</button>
        <div class="progress" id="progress"></div>
    </div>
</div>

<script>
// ── Library data injected by server ──
const LIBRARY = {{ library_json }};

// ── State ──
let selectedPath = null;   // library file path
let uploadedFile = null;   // File object from drag/drop
let mode = 'library';      // 'library' | 'upload'

// ── Tabs ──
document.querySelectorAll('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
        document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
        document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
        tab.classList.add('active');
        const panel = document.getElementById('panel-' + tab.dataset.tab);
        panel.classList.add('active');
        mode = tab.dataset.tab;
        updateButton();
    });
});

// ── Library list ──
const fileListEl = document.getElementById('fileList');
const searchBox  = document.getElementById('searchBox');

function renderList(filter) {
    const q = (filter || '').toLowerCase();
    const matches = LIBRARY.filter(f =>
        f.name.toLowerCase().includes(q) || f.folder.toLowerCase().includes(q)
    );
    if (!matches.length) {
        fileListEl.innerHTML = '<div class="empty-msg">' +
            (LIBRARY.length ? 'No matches' : 'No supported files found in library folders') +
            '</div>';
        return;
    }
    fileListEl.innerHTML = matches.map(f =>
        `<div class="file-item${f.path === selectedPath ? ' selected' : ''}" data-path="${escAttr(f.path)}">
            <span class="fi-ext">${esc(f.ext.replace('.',''))}</span>
            <span class="fi-name">${esc(f.name)}</span>
            ${f.cached ? '<span class="fi-cached">Analyzed</span>' : ''}
            <span class="fi-folder">${esc(f.folder)}</span>
            <span class="fi-size">${f.size_kb} KB</span>
        </div>`
    ).join('');

    fileListEl.querySelectorAll('.file-item').forEach(el => {
        el.addEventListener('click', async () => {
            selectedPath = el.dataset.path;
            uploadedFile = null;
            renderList(searchBox.value);
            updateButton();

            // If already analyzed, open results immediately on click
            const f = LIBRARY.find(f => f.path === el.dataset.path);
            if (f && f.cached) {
                analyzeBtn.disabled = true;
                progress.innerHTML = '<span class="spinner"></span><span class="status-text">Loading cached results...</span>';
                const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
                try {
                    const resp = await fetch('/analyze', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm })
                    });
                    if (resp.ok) {
                        const html = await resp.text();
                        document.open();
                        document.write(html);
                        document.close();
                        return;
                    }
                } catch (e) {}
                progress.textContent = '';
                analyzeBtn.disabled = false;
            }
        });
    });
}

searchBox.addEventListener('input', () => renderList(searchBox.value));
renderList('');

// ── Refresh library ──
document.getElementById('refreshBtn').addEventListener('click', async () => {
    const btn = document.getElementById('refreshBtn');
    btn.disabled = true;
    btn.textContent = '...';
    try {
        const resp = await fetch('/library');
        if (resp.ok) {
            const fresh = await resp.json();
            LIBRARY.length = 0;
            fresh.forEach(f => LIBRARY.push(f));
            selectedPath = null;
            renderList(searchBox.value);
            updateButton();
        }
    } catch (e) {}
    btn.innerHTML = '&#x21bb; Refresh';
    btn.disabled = false;
});

// ── Upload / drag-drop ──
const dropzone  = document.getElementById('dropzone');
const fileInput = document.getElementById('fileInput');
const uploadFN  = document.getElementById('uploadFileName');

['dragenter','dragover'].forEach(e =>
    dropzone.addEventListener(e, ev => { ev.preventDefault(); dropzone.classList.add('dragover'); }));
['dragleave','drop'].forEach(e =>
    dropzone.addEventListener(e, ev => { ev.preventDefault(); dropzone.classList.remove('dragover'); }));

dropzone.addEventListener('drop', ev => {
    if (ev.dataTransfer.files.length) {
        fileInput.files = ev.dataTransfer.files;
        onUploadFile();
    }
});
fileInput.addEventListener('change', onUploadFile);

function onUploadFile() {
    const f = fileInput.files[0];
    if (f) {
        uploadedFile = f;
        selectedPath = null;
        uploadFN.textContent = f.name + ' (' + (f.size / 1024).toFixed(1) + ' KB)';
        updateButton();
    }
}

// ── Button state ──
const analyzeBtn = document.getElementById('analyzeBtn');
const reanalyzeBtn = document.getElementById('reanalyzeBtn');
function updateButton() {
    if (mode === 'library') {
        analyzeBtn.disabled = !selectedPath;
        // Re-analyze enabled only for already-cached library files
        const sel = LIBRARY.find(f => f.path === selectedPath);
        reanalyzeBtn.disabled = !(selectedPath && sel && sel.cached);
        reanalyzeBtn.style.display = 'inline-block';
    } else {
        analyzeBtn.disabled = !uploadedFile;
        reanalyzeBtn.disabled = true;
        reanalyzeBtn.style.display = 'none';
    }
}

// ── Submit ──
const progress = document.getElementById('progress');

analyzeBtn.addEventListener('click', async () => {
    analyzeBtn.disabled = true;
    progress.innerHTML = '<span class="spinner"></span><span class="status-text">Analyzing — this may take a moment...</span>';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';

    try {
        let resp;
        if (mode === 'library' && selectedPath) {
            // Send path to server
            resp = await fetch('/analyze', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm })
            });
        } else if (uploadedFile) {
            const data = new FormData();
            data.append('file', uploadedFile);
            data.append('skip_llm', skipLlm);
            resp = await fetch('/analyze/upload', { method: 'POST', body: data });
        } else {
            return;
        }

        if (!resp.ok) {
            const err = await resp.json();
            progress.innerHTML = '<div class="error-text">' + esc(err.error || 'Unknown error') + '</div>';
            analyzeBtn.disabled = false;
            return;
        }
        const html = await resp.text();
        document.open();
        document.write(html);
        document.close();
    } catch (e) {
        progress.innerHTML = '<div class="error-text">Request failed: ' + esc(e.message) + '</div>';
        analyzeBtn.disabled = false;
    }
});

// ── Re-analyze (force) ──
reanalyzeBtn.addEventListener('click', async () => {
    if (!selectedPath) return;
    reanalyzeBtn.disabled = true;
    analyzeBtn.disabled = true;
    progress.innerHTML = '<span class="spinner"></span><span class="status-text">Re-analyzing (cache cleared)...</span>';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
    try {
        const resp = await fetch('/analyze', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm, force: '1' })
        });
        if (!resp.ok) {
            const err = await resp.json();
            progress.innerHTML = '<div class="error-text">' + esc(err.error || 'Unknown error') + '</div>';
            reanalyzeBtn.disabled = false;
            analyzeBtn.disabled = false;
            return;
        }
        const html = await resp.text();
        document.open();
        document.write(html);
        document.close();
    } catch (e) {
        progress.innerHTML = '<div class="error-text">Request failed: ' + esc(e.message) + '</div>';
        reanalyzeBtn.disabled = false;
        analyzeBtn.disabled = false;
    }
});

// ── Analyze All ──
const analyzeAllBtn = document.getElementById('analyzeAllBtn');
let batchRunning = false;

analyzeAllBtn.addEventListener('click', async () => {
    if (batchRunning) return;
    batchRunning = true;
    analyzeAllBtn.disabled = true;
    analyzeBtn.disabled = true;
    analyzeAllBtn.textContent = 'Running...';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
    const pending = LIBRARY.filter(f => !f.cached);
    const total = pending.length;

    if (total === 0) {
        progress.innerHTML = '<span style="color:#22c55e;font-weight:600;">All files already analyzed!</span>';
        batchRunning = false;
        analyzeAllBtn.disabled = false;
        analyzeAllBtn.textContent = 'Analyze All';
        updateButton();
        return;
    }

    let done = 0;
    let failed = 0;

    for (const f of pending) {
        done++;
        progress.innerHTML =
            '<span class="spinner"></span>' +
            '<span class="status-text">Batch: ' + done + '/' + total + ' — ' + esc(f.name) + '</span>' +
            (failed ? '<span style="color:var(--red);margin-left:8px;">(' + failed + ' failed)</span>' : '');

        try {
            const resp = await fetch('/analyze/batch-one', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ path: f.path, skip_llm: skipLlm })
            });
            if (resp.ok) {
                f.cached = true;
            } else {
                const err = await resp.json().catch(() => ({}));
                console.warn('Failed:', f.name, err.error || resp.status);
                failed++;
            }
        } catch (e) {
            console.warn('Failed:', f.name, e.message);
            failed++;
        }
    }

    progress.innerHTML = '<span style="color:#22c55e;font-weight:600;">Batch complete: ' +
        (total - failed) + '/' + total + ' analyzed' +
        (failed ? ' (' + failed + ' failed)' : '') + '</span>';

    renderList(searchBox.value);  // refresh badges
    batchRunning = false;
    analyzeAllBtn.disabled = false;
    analyzeAllBtn.textContent = 'Analyze All';
    updateButton();
});

function esc(s) { return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function escAttr(s) { return s.replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
</script>
</body>
</html>"""


@app.route("/library", methods=["GET"])
def library_json():
    """Return fresh library file list as JSON."""
    files = scan_library()
    return jsonify(files)


@app.route("/")
def index():
    files = scan_library()
    page = UPLOAD_PAGE.replace("{{ library_json }}", json.dumps(files))
    return page, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/analyze", methods=["POST"])
def analyze_library():
    """Analyze a file from the hardcoded library folders."""
    data = request.get_json(force=True)
    filepath = data.get("path", "")
    skip_llm = data.get("skip_llm") == "1"
    force = data.get("force") == "1"

    # Security: only allow files inside the library dirs. Use is_relative_to
    # (not str-prefix matching) so a sibling dir like ".../Piano_backup" can't
    # masquerade as an allowed ".../Piano" path.
    resolved = Path(filepath).resolve()
    allowed = any(
        _path_within(resolved, lib) for lib in LIBRARY_DIRS
    )
    if not allowed:
        log.warning("Blocked path outside library dirs: %s", filepath)
        return jsonify(error="File is not inside an allowed library folder."), 403

    if not resolved.is_file():
        return jsonify(error=f"File not found: {filepath}"), 404

    try:
        log.info("Analyzing library file: %s%s", filepath, " (force)" if force else "")
        entry = analyze_and_cache(
            str(resolved), skip_llm, force=force, original_name=resolved.name,
        )
        html = render_html(
            entry["analysis"], entry.get("explanation"),
            cache_id=entry["cache_id"], export_formats=get_available_formats(),
        )
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}
    except Exception as e:
        log.error("Analysis failed: %s", e)
        log.debug(traceback.format_exc())
        return jsonify(error=str(e)), 500


@app.route("/analyze/batch-one", methods=["POST"])
def analyze_batch_one():
    """Lightweight analysis for batch mode — analyze + cache, return JSON (no HTML)."""
    data = request.get_json(force=True)
    filepath = data.get("path", "")
    skip_llm = data.get("skip_llm") == "1"

    resolved = Path(filepath).resolve()
    allowed = any(
        _path_within(resolved, lib) for lib in LIBRARY_DIRS
    )
    if not allowed:
        return jsonify(error="Not in library"), 403
    if not resolved.is_file():
        return jsonify(error="File not found"), 404

    try:
        log.info("Batch analyzing: %s", resolved.name)
        entry = analyze_and_cache(
            str(resolved), skip_llm, original_name=resolved.name,
        )
        if entry.get("cached"):
            return jsonify(status="cached")
        title = entry["analysis"].get("metadata", {}).get("title", "")
        return jsonify(status="ok", title=title)
    except Exception as e:
        log.error("Batch analysis failed for %s: %s", resolved.name, e)
        return jsonify(error=str(e)), 500


@app.route("/analyze/upload", methods=["POST"])
def analyze_upload():
    """Analyze an uploaded file."""
    if "file" not in request.files:
        return jsonify(error="No file uploaded"), 400

    uploaded = request.files["file"]
    if not uploaded.filename:
        return jsonify(error="Empty filename"), 400

    ext = Path(uploaded.filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return jsonify(
            error=f"Unsupported file type '{ext}'.\nSupported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        ), 400

    skip_llm = request.form.get("skip_llm") == "1"

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    try:
        uploaded.save(tmp)
        tmp.close()
        log.info("Uploaded file saved to %s (%s)", tmp.name, uploaded.filename)
        entry = analyze_and_cache(
            tmp.name, skip_llm, original_name=uploaded.filename,
        )
        html = render_html(
            entry["analysis"], entry.get("explanation"),
            cache_id=entry["cache_id"], export_formats=get_available_formats(),
        )
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}
    except Exception as e:
        log.error("Analysis failed: %s", e)
        log.debug(traceback.format_exc())
        return jsonify(error=str(e)), 500
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


@app.route("/export", methods=["POST"])
def export_annotated():
    """Export annotated sheet music as MusicXML, PDF, or PNG."""
    data = request.get_json(force=True)
    cache_id = data.get("cache_id", "")
    profile_name = data.get("profile", "full")
    fmt = data.get("format", "musicxml")
    include_octaves = data.get("octaves", False)
    note_names = data.get("note_names", "english")
    include_chord_guide = data.get("chord_guide", False)
    include_text_guide = data.get("text_guide", False)

    entry = _cache_get_entry(cache_id)
    score = _entry_score(entry) if entry is not None else None
    if entry is None or score is None:
        return jsonify(error="Analysis expired or not found. Please re-analyze the file."), 404

    analysis = entry["analysis"]

    # The cache keeps a copy of the source score alongside its JSON so exports
    # (including uploads, whose temp file is gone) can still use the original
    # .mscz render path. May be None if the cached copy is missing.
    source_path = entry.get("source_path")
    if source_path is not None and not Path(source_path).is_file():
        source_path = None

    if source_path is None and _is_mscz_source(entry.get("source_name") or ""):
        log.warning(
            "Original .mscz source for cache key %r not found - "
            "falling back to music21 export path", cache_id,
        )

    title = analysis.get("metadata", {}).get("title", "annotated")
    safe_title = "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip()

    # On-disk filenames carry a per-request token so concurrent web requests
    # for the same title can't clobber each other's intermediate/output files
    # in the shared EXPORT_DIR (M5). The user-facing download name stays clean.
    token = uuid.uuid4().hex[:8]
    disk_stem = f"{safe_title}_{profile_name}_{token}"

    from config import EXPORT_DIR
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)

    # Reuse a cached explanation for the optional text guide; persist any newly
    # generated one so we never call Claude twice for the same score.
    explanation = entry.get("explanation")

    def _store_explanation(text: str):
        entry["explanation"] = text
        _cache_save_disk(cache_id, entry)

    try:
        result = core_export.export_annotated(
            score, analysis, fmt,
            out_path=str(EXPORT_DIR / f"{disk_stem}.{fmt}"),
            profile_name=profile_name,
            include_octaves=include_octaves,
            note_names=note_names,
            source_path=source_path,
            include_chord_guide=include_chord_guide,
            include_text_guide=include_text_guide,
            explanation=explanation,
            on_explanation=_store_explanation,
        )
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log.error("Export failed: %s", e)
        log.debug(traceback.format_exc())
        return jsonify(error=str(e)), 500

    filename = f"{safe_title}_{profile_name}.{result.fmt}"
    return send_file(result.path, as_attachment=True, download_name=filename)


if __name__ == "__main__":
    setup_logging()
    _cache_load_disk()
    port = int(os.environ.get("PORT", 5000))
    log.info("Starting web server on http://localhost:%d", port)
    print(f"\n  Sheet Music Analyzer running at: http://localhost:{port}\n")
    webbrowser.open(f"http://localhost:{port}")
    app.run(host="127.0.0.1", port=port, debug=False)
