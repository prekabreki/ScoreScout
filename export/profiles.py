"""Annotation profile definitions."""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class AnnotationProfile:
    name: str
    note_letters: str  # "all", "guided", "none"
    chord_symbols: bool
    difficulty_markers: bool
    include_octaves: bool = False
    note_names: str = "english"


PROFILES: dict[str, AnnotationProfile] = {
    "full": AnnotationProfile(
        name="full",
        note_letters="all",
        chord_symbols=False,
        difficulty_markers=False,
    ),
    "guided": AnnotationProfile(
        name="guided",
        note_letters="guided",
        chord_symbols=True,
        difficulty_markers=True,
    ),
    "clean": AnnotationProfile(
        name="clean",
        note_letters="none",
        chord_symbols=False,
        difficulty_markers=False,
    ),
}

DEFAULT_PROFILE = "full"


def get_profile(
    name: str,
    include_octaves: bool = False,
    note_names: str = "english",
) -> AnnotationProfile:
    """Get a profile by name, optionally overriding octave and note-name settings."""
    base = PROFILES.get(name)
    if base is None:
        raise ValueError(f"Unknown profile: {name}. Options: {list(PROFILES.keys())}")
    changes = {}
    if include_octaves != base.include_octaves:
        changes["include_octaves"] = include_octaves
    if note_names != base.note_names:
        changes["note_names"] = note_names
    if changes:
        return replace(base, **changes)
    return base
