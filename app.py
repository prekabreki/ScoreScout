#!/usr/bin/env python3
"""Sheet Music Analyzer — Web interface."""

import logging
import os
import sys
import tempfile
import traceback
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template

from analyzer.parser import SUPPORTED_EXTENSIONS
from output.html import render_html
from export.render import get_available_formats
from core import export as core_export
from webcache import (
    _cache_entry_for_path, _cache_get_entry, _cache_load_disk,
    _cache_save_disk, _entry_score, analyze_and_cache,
)

log = logging.getLogger("sheet_music_analyzer")


def _path_within(resolved: Path, lib: Path) -> bool:
    """True if ``resolved`` lies inside ``lib`` (Path containment, not str prefix)."""
    try:
        return resolved.is_relative_to(lib.resolve())
    except ValueError:
        return False


# ── Library folders ──
# PIANO_FORMATTER_LIBRARY_DIRS overrides; otherwise a per-OS default.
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
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB


@app.route("/library", methods=["GET"])
def library_json():
    """Return fresh library file list as JSON."""
    files = scan_library()
    return jsonify(files)


@app.route("/")
def index():
    files = scan_library()
    return render_template("index.html", library=files)


@app.route("/analyze", methods=["POST"])
def analyze_library():
    """Analyze a file from the hardcoded library folders."""
    data = request.get_json(force=True)
    filepath = data.get("path", "")
    skip_llm = data.get("skip_llm") == "1"
    force = data.get("force") == "1"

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
