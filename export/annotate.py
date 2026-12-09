"""Inject annotations into a music21 Score for export.

Two annotation modes:
- Full: every note labeled, chords get simplified names, no theory jargon
- Guided: sparse labels on tricky spots only, chord symbols at changes, difficulty markers
"""

import copy
import logging

from music21.stream import Score
from music21 import expressions, harmony, tempo
from music21.exceptions21 import StreamException

from export.labeling import (
    events_from_music21,
    label_for,
    merge_same_onset_labels,
    select_chord_symbols,
    select_difficulty_markers,
    select_labels,
)
from export.profiles import AnnotationProfile

log = logging.getLogger(__name__)

# --- Granular-tempo cleanup tuning (see _strip_granular_tempos) -------------
# Below this many metronome marks a score isn't "granular" — leave it alone.
TEMPO_CLEANUP_MIN_MARKS = 5
# A monotonic run of at least this many marks is an accel/rit ramp: keep only
# its first and last mark, drop the interpolated middle.
TEMPO_RUN_MIN_LEN = 3
# Proximity filter: drop a mark within this many BPM of the last kept one...
TEMPO_PROXIMITY_BPM = 10
# ...unless it is at least this many measures away (preserves real changes).
TEMPO_PROXIMITY_MEASURES = 4


def annotate_score(
    score: Score,
    profile: AnnotationProfile,
    chord_info: dict | None = None,
    difficulty_info: dict | None = None,
    key_info: dict | None = None,
) -> Score:
    """Return a deep copy of the score with annotations injected."""
    log.info("Annotating score with profile '%s' (octaves=%s)...",
             profile.name, profile.include_octaves)
    annotated = copy.deepcopy(score)

    # Clean up granular tempo marks (accel/rit interpolation) before any annotation
    _strip_granular_tempos(annotated)

    if profile.note_letters == "all":
        _inject_full_labels(
            annotated, chord_info, profile.include_octaves, profile.note_names,
        )
    elif profile.note_letters == "guided":
        _inject_guided_labels(
            annotated, key_info, chord_info, profile.include_octaves,
            profile.note_names,
        )

    if profile.chord_symbols and chord_info:
        _inject_guided_chord_symbols(annotated, chord_info)

    if profile.difficulty_markers and difficulty_info:
        _inject_difficulty_markers(annotated, difficulty_info)

    log.info("Annotation complete")
    return annotated


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _bpm(mark):
    """The mark's tempo in quarter notes per minute, or None for text-only marks.

    ``getQuarterBPM`` reads the sounding number when there is no written one
    (MuseScore exports hidden playback tempos that way, so ``.number`` alone is
    None for most marks in such scores) and converts non-quarter referents.
    """
    return mark.getQuarterBPM()


def _strip_granular_tempos(score: Score) -> None:
    """Remove fractional-BPM metronome marks (interpolated accel/rit) and
    collapse monotonic runs of 3+ integer-BPM marks to just first and last."""
    marks = list(score.recurse().getElementsByClass(tempo.MetronomeMark))
    if len(marks) <= TEMPO_CLEANUP_MIN_MARKS:
        return

    removed = 0
    # Pass 1: remove fractional BPM marks (e.g. 127.5, 110.3)
    for m in marks:
        bpm = _bpm(m)
        if bpm is not None and bpm != int(bpm):
            removed += _remove_mark(m)

    # Pass 2: collapse monotonic runs of integer marks
    remaining = list(score.recurse().getElementsByClass(tempo.MetronomeMark))
    if len(remaining) <= TEMPO_CLEANUP_MIN_MARKS:
        log.debug("Tempo cleanup: removed %d fractional marks, %d remain", removed, len(remaining))
        return

    i = 0
    while i < len(remaining):
        run = [remaining[i]]
        j = i + 1
        while j < len(remaining):
            prev_bpm = _bpm(run[-1])
            curr_bpm = _bpm(remaining[j])
            if prev_bpm is None or curr_bpm is None:
                break
            if len(run) >= 2:
                prev_dir = prev_bpm - _bpm(run[-2])
                curr_dir = curr_bpm - prev_bpm
                if (prev_dir > 0 and curr_dir > 0) or (prev_dir < 0 and curr_dir < 0):
                    run.append(remaining[j])
                    j += 1
                    continue
            else:
                run.append(remaining[j])
                j += 1
                continue
            break
        if len(run) >= TEMPO_RUN_MIN_LEN:
            for m in run[1:-1]:
                removed += _remove_mark(m)
        i = j

    # Pass 3: proximity filter — remove marks within ±TEMPO_PROXIMITY_BPM of the
    # last kept one, unless TEMPO_PROXIMITY_MEASURES+ measures apart (catches
    # rubato micro-fluctuations).
    remaining = list(score.recurse().getElementsByClass(tempo.MetronomeMark))
    if len(remaining) > TEMPO_RUN_MIN_LEN:
        last_kept = remaining[0]
        for mark in remaining[1:]:
            if _bpm(mark) is None:
                continue  # text-only mark: nothing to compare, keep it
            if _bpm(last_kept) is None:
                last_kept = mark
                continue
            bpm_diff = abs(_bpm(mark) - _bpm(last_kept))
            measure_diff = abs(mark.measureNumber - last_kept.measureNumber)
            if bpm_diff <= TEMPO_PROXIMITY_BPM and measure_diff < TEMPO_PROXIMITY_MEASURES:
                removed += _remove_mark(mark)
            else:
                last_kept = mark

    log.debug("Tempo cleanup: removed %d marks total", removed)


def _remove_mark(mark) -> int:
    """Remove a MetronomeMark from its active stream. Returns 1 on success, 0 otherwise.

    The only expected failures are a mark with no ``activeSite`` (AttributeError)
    or a stream that rejects the removal (StreamException); anything else
    propagates so genuine bugs aren't swallowed.
    """
    try:
        mark.activeSite.remove(mark)
        return 1
    except (AttributeError, StreamException):
        return 0


def _find_free_lyric_number(note_obj) -> int:
    used = {ly.number for ly in note_obj.lyrics if ly.number is not None}
    num = 1
    while num in used:
        num += 1
    return num


# ---------------------------------------------------------------------------
# Full mode: label every note
# ---------------------------------------------------------------------------

def _apply_note_labels(
    parts, selected, chord_info: dict | None, octaves: bool,
    note_names: str = "english",
) -> int:
    """Label each selected event through the shared ``label_for`` core.

    Same-onset notes on one staff are merged into a single combined label so
    the printed page has no overprint (see ``merge_same_onset_labels``).
    """
    def label_for_event(ev):
        return label_for(
            ev.pitches, chord_info, ev.measure, ev.beat, octaves, note_names,
        )

    count = 0
    for n, label in merge_same_onset_labels(parts, selected, label_for_event):
        lyric_num = _find_free_lyric_number(n)
        n.addLyric(label, lyricNumber=lyric_num)
        count += 1
    return count


def _inject_full_labels(
    score: Score, chord_info: dict | None, octaves: bool,
    note_names: str = "english",
) -> None:
    """Full profile: every note gets a letter. Chords 3+ get chord name."""
    parts = [events_from_music21(p) for p in (score.parts or [score])]
    count = _apply_note_labels(
        parts, select_labels(parts, "all"), chord_info, octaves, note_names,
    )
    log.debug("Full mode: injected labels on %d notes/chords", count)


# ---------------------------------------------------------------------------
# Guided mode: sparse labels on tricky spots only
# ---------------------------------------------------------------------------

def _inject_guided_labels(
    score: Score, key_info: dict | None, chord_info: dict | None, octaves: bool,
    note_names: str = "english",
) -> None:
    """Guided profile: annotate ~15-20% of notes — only the genuinely tricky ones."""
    key_sharps = key_info.get("sharps_flats_count", 0) if key_info else 0
    parts = [events_from_music21(p) for p in (score.parts or [score])]
    selected = select_labels(parts, "guided", key_sharps=key_sharps)
    count = _apply_note_labels(
        parts, selected, chord_info, octaves, note_names,
    )

    total = sum(1 for part in parts for ev in part if not ev.is_rest and ev.pitches)
    pct = round(count / max(total, 1) * 100, 1)
    log.debug("Guided mode: labeled %d/%d notes (%.1f%%)", count, total, pct)


# ---------------------------------------------------------------------------
# Guided mode: chord symbols (sparse, simplified)
# ---------------------------------------------------------------------------

def _inject_guided_chord_symbols(score: Score, chord_info: dict) -> None:
    """Add simplified chord symbols above staff, max 1 per measure, only on changes."""
    top_part = score.parts[0] if score.parts else None
    if top_part is None:
        return

    count = 0
    for entry in select_chord_symbols(chord_info):
        simple = entry["name"]
        measure_num = entry["measure"]
        offset = entry["offset"]

        try:
            measure = top_part.measure(measure_num)
            if measure is None:
                continue

            try:
                cs = harmony.ChordSymbol(simple)
                measure.insert(offset, cs)
                count += 1
            except Exception:
                log.debug("Could not create ChordSymbol for '%s'", simple)
        except Exception:
            continue

    log.debug("Guided mode: injected %d chord symbols", count)


# ---------------------------------------------------------------------------
# Guided mode: difficulty markers (text labels, not colors)
# ---------------------------------------------------------------------------

def _inject_difficulty_markers(score: Score, difficulty_info: dict) -> None:
    """Add text markers at the windows flagged by the analyzer.

    All scoring happens in ``analyzer/difficulty.py`` over every part; this
    only turns its per-window scores into labels on the score.
    """
    if not score.parts:
        return

    count = 0
    for marker in select_difficulty_markers(difficulty_info):
        label = marker["label"]
        m_num = marker["measure"]

        marker_measure = None
        for part in score.parts:
            try:
                marker_measure = part.measure(m_num)
            except Exception:
                marker_measure = None
            if marker_measure is not None:
                break
        if marker_measure is None:
            continue

        te = expressions.TextExpression(label)
        te.style.fontSize = 9
        te.style.fontWeight = "bold"
        marker_measure.insert(0, te)
        count += 1

    log.debug("Guided mode: placed %d difficulty markers", count)
