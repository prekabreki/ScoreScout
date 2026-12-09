"""Library folder discovery and scanning for the web UI."""

import logging
import sys
from pathlib import Path

from analyzer.parser import SUPPORTED_EXTENSIONS
from webcache import _cache_entry_for_path

log = logging.getLogger("sheet_music_analyzer")


def _path_within(resolved: Path, lib: Path) -> bool:
    """True if ``resolved`` lies inside ``lib`` (containment, not str-prefix).

    Uses Path.is_relative_to so a sibling directory whose name merely starts
    with the library path (e.g. ".../Piano_backup" vs ".../Piano") is rejected.
    """
    try:
        return resolved.is_relative_to(lib.resolve())
    except ValueError:
        return False


def default_library_dirs() -> list[Path]:
    """Per-OS default library folders (home-relative, so any user works)."""
    if sys.platform == "win32":
        return [Path.home() / "OneDrive" / "Piano" / "mscz"]
    return [Path.home() / "Piano" / "mscz"]


def scan_library(dirs: list[Path]) -> list[dict]:
    """Scan ``dirs`` for supported score files."""
    files = []
    for folder in dirs:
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
    log.info("Library scan: found %d files across %d folders", len(files), len(dirs))
    return files
