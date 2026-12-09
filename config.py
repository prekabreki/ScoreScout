import os
import sys
from pathlib import Path

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_TOKENS = 4096


def _default_export_dir() -> Path:
    """Anchor for ScoreScout's export scratch space.

    Annotated exports no longer land here directly: CLI exports go to the
    exact --export path and web exports render into a per-request temp dir
    that is deleted afterwards. This directory instead anchors the
    ``.scorescout-tmp`` scratch dir under home (see
    ``export.render.musescore_tempdir``), which a Flatpak MuseScore can see.
    Windows keeps the existing OneDrive\\Piano layout; other platforms default
    under ~/Piano. Override on any OS with the SCORESCOUT_EXPORT_DIR env var
    (the old PIANO_FORMATTER_EXPORT_DIR name is still honoured as a fallback).
    """
    if sys.platform == "win32":
        return Path.home() / "OneDrive" / "Piano" / "annotated"
    return Path.home() / "Piano" / "annotated"


EXPORT_DIR = Path(
    os.environ.get("SCORESCOUT_EXPORT_DIR")
    or os.environ.get("PIANO_FORMATTER_EXPORT_DIR")
    or _default_export_dir()
)
CACHE_DIR = Path(__file__).parent / ".cache"
