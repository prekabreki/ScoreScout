"""Export annotated scores to MusicXML, PDF, and PNG."""

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from music21.stream import Score

import config

log = logging.getLogger(__name__)


class MuseScoreNotFound(RuntimeError):
    """MuseScore is not installed; callers may fall back to MusicXML."""


# Common MuseScore install paths, by OS. PATH is checked first (below), so
# these are only the fallbacks for GUI installs that don't put a binary on PATH.
_MUSESCORE_CANDIDATES = [
    # Windows
    r"C:\Program Files\MuseScore 4\bin\MuseScore4.exe",
    r"C:\Program Files (x86)\MuseScore 4\bin\MuseScore4.exe",
    r"C:\Program Files\MuseScore 3\bin\MuseScore3.exe",
    # Linux (distro packages, Flatpak export, common AppImage drop)
    "/usr/bin/mscore",
    "/usr/bin/musescore",
    "/usr/local/bin/mscore",
    "/var/lib/flatpak/exports/bin/org.musescore.MuseScore",
    str(Path.home() / ".local/share/flatpak/exports/bin/org.musescore.MuseScore"),
    str(Path.home() / "Applications/MuseScore.AppImage"),
    # macOS
    "/Applications/MuseScore 4.app/Contents/MacOS/mscore",
    "/Applications/MuseScore 3.app/Contents/MacOS/mscore",
]


def find_musescore() -> str | None:
    """Find MuseScore CLI executable. Returns path or None."""
    # Check PATH first (covers Linux distro/Flatpak `mscore`/`musescore` too)
    for name in ["musescore4", "musescore", "mscore", "MuseScore4.exe"]:
        path = shutil.which(name)
        if path:
            log.debug("Found MuseScore on PATH: %s", path)
            return path

    # Check common install locations
    for candidate in _MUSESCORE_CANDIDATES:
        if os.path.isfile(candidate):
            log.debug("Found MuseScore at: %s", candidate)
            return candidate

    log.debug("MuseScore not found")
    return None


def musescore_tempdir() -> Path:
    """Create a temp dir under the user's home that Flatpak MuseScore can see.

    The Flatpak sandbox grants ``filesystems=home`` by default but not ``/tmp``,
    so round-trip intermediates must live under home. Callers are responsible
    for removing the returned directory (``shutil.rmtree``) on every path.
    """
    base = config.EXPORT_DIR.parent / ".scorescout-tmp"
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=base, prefix="scorescout-"))


def export_musicxml(score: Score, output_path: str) -> str:
    """Export annotated score to MusicXML file."""
    log.info("Exporting annotated MusicXML to %s", output_path)
    score.write("musicxml", fp=output_path)
    log.info("MusicXML written: %s (%.1f KB)", output_path, os.path.getsize(output_path) / 1024)
    return output_path


def export_pdf(score: Score, output_path: str) -> str:
    """Export annotated score to PDF via MuseScore CLI.

    Raises :class:`MuseScoreNotFound` if MuseScore is not found and
    ``RuntimeError`` if MuseScore is present but fails to render.
    """
    return _render_score(score, output_path)


def export_png(score: Score, output_path: str) -> str:
    """Export annotated score to PNG via MuseScore CLI.

    Raises :class:`MuseScoreNotFound` if MuseScore is not found and
    ``RuntimeError`` if MuseScore is present but fails to render.
    """
    return _render_score(score, output_path)


def _musescore_failure(result) -> RuntimeError:
    """Build an error that names the exit code and the likely cause.

    MuseScore's stderr for a rejected input often carries only a harmless
    warning (e.g. a Qt session message), so the exit code and a plain-language
    reading of it are what actually identify the failure.
    """
    detail = (result.stderr or "").strip()
    message = f"MuseScore failed with exit code {result.returncode}"
    if result.returncode == 40:
        message += ": the exported file could not be read"
    if detail:
        message += f" (stderr: {detail})"
    return RuntimeError(message)


def _run_musescore(input_path: str, output_path: str) -> str:
    """Render ``input_path`` to ``output_path`` with the MuseScore CLI.

    Raises :class:`MuseScoreNotFound` if MuseScore is not installed and
    ``RuntimeError`` if the render fails. Returns the file MuseScore actually
    wrote (see :func:`_resolve_musescore_output`).
    """
    mscore = find_musescore()
    if not mscore:
        raise MuseScoreNotFound(
            "MuseScore not found. Install MuseScore 4 and ensure it's on PATH.\n"
            "The annotated .musicxml file can be exported instead and opened in MuseScore manually."
        )

    log.info("Rendering via MuseScore: %s -> %s", input_path, output_path)
    result = subprocess.run(
        [mscore, "-o", output_path, input_path],
        capture_output=True, text=True, timeout=120,
    )

    if result.returncode != 0:
        error = _musescore_failure(result)
        log.error("%s", error)
        raise error

    produced = _resolve_musescore_output(output_path)
    log.info("Export complete: %s (%.1f KB)", produced, os.path.getsize(produced) / 1024)
    return produced


def _render_score(score: Score, output_path: str) -> str:
    """Write ``score`` to a temp MusicXML and render it via MuseScore.

    Intermediates live in :func:`musescore_tempdir` and are removed on every
    path so a Flatpak MuseScore sandbox can read them without extra access.
    """
    tmp_dir = musescore_tempdir()
    tmp_path = str(tmp_dir / "score.musicxml")

    try:
        score.write("musicxml", fp=tmp_path)
        return _run_musescore(tmp_path, output_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _resolve_musescore_output(output_path: str) -> str:
    """Return the actual file MuseScore wrote.

    For single-file formats (PDF/MusicXML) and single-page PNGs this is
    ``output_path`` unchanged. For a multi-page PNG, MuseScore writes
    ``<stem>-1<ext>``, ``<stem>-2<ext>``, ...; return the first page so callers
    get a real, sizeable path instead of a FileNotFoundError on the bare name.
    """
    if os.path.exists(output_path):
        return output_path
    stem, ext = os.path.splitext(output_path)
    first_page = f"{stem}-1{ext}"
    if os.path.exists(first_page):
        log.debug("MuseScore wrote paginated output; first page: %s", first_page)
        return first_page
    raise RuntimeError(f"MuseScore reported success but no output found at {output_path}")


def export_pdf_from_mscz(
    mscz_path: str,
    output_path: str,
    profile_name: str = "full",
    octaves: bool = False,
    chord_info: dict | None = None,
    key_info: dict | None = None,
    note_names: str = "english",
    difficulty_info: dict | None = None,
) -> str:
    """Export PDF by injecting annotations directly into a .mscz file.

    This preserves MuseScore's original layout instead of round-tripping
    through music21's MusicXML export.
    """
    from export.mscz_inject import inject_mscz

    tmp_dir = musescore_tempdir()
    tmp_mscz = str(tmp_dir / "annotated.mscz")

    try:
        inject_mscz(mscz_path, tmp_mscz, profile_name, octaves, chord_info, key_info,
                    note_names, difficulty_info)
        return _run_musescore(tmp_mscz, output_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_available_formats() -> list[str]:
    """Return list of available export formats based on installed software."""
    formats = ["musicxml"]
    if find_musescore():
        formats.extend(["pdf", "png"])
    return formats
