"""Regression tests for the medium-severity correctness audit bundle (M1-M13).

Each test pins a specific correctness fix so the behavior can't silently
regress. No network: ANTHROPIC_API_KEY is empty in CI and no LLM path runs.
"""

import pytest
from music21 import stream, note, meter, tempo, pitch, duration

from analyzer.difficulty import analyze_difficulty, DEFAULT_BPM
from analyzer.rhythm_analysis import analyze_rhythm, _estimate_duration_seconds
from analyzer.stats import analyze_stats
from analyzer.key_analysis import analyze_key
from export.labeling import _is_accidental_outside_key


# --- M1: library path containment (no str-prefix bypass) -------------------

def test_m1_path_within_rejects_sibling_dir(tmp_path):
    from app import _path_within

    lib = tmp_path / "Piano"
    lib.mkdir()
    sibling = tmp_path / "Piano_backup"
    sibling.mkdir()

    inside = lib / "song.mxl"
    outside = sibling / "song.mxl"

    assert _path_within(inside.resolve(), lib) is True
    # The old str.startswith check let "Piano_backup" pass for "Piano"; it must not.
    assert _path_within(outside.resolve(), lib) is False


# --- M2: difficulty tolerates range-shaped tempo entries -------------------

def test_m2_difficulty_reads_primary_bpm(grand_staff_score):
    """Difficulty reads the one headline tempo from ``analyze_rhythm`` instead
    of re-scanning tempo entries (including compressed accel/rit ranges)."""
    rhythm = analyze_rhythm(grand_staff_score)
    stats = analyze_stats(grand_staff_score)
    key = analyze_key(grand_staff_score)

    # A compressed accel/rit range yields a primary BPM from its first usable
    # value (what _first_usable_bpm emits).
    rhythm["primary_bpm"] = 200.0
    diff = analyze_difficulty(grand_staff_score, rhythm, stats, key)
    # With bpm=200 (>> DEFAULT_BPM 120) tempo_density should be at its max.
    assert diff["component_scores"]["tempo_density"] >= 1

    # Compare against the DEFAULT_BPM fallback: a missing primary BPM must
    # score strictly lower, proving the value was actually read.
    rhythm_default = dict(rhythm)
    rhythm_default["primary_bpm"] = None
    diff_default = analyze_difficulty(grand_staff_score, rhythm_default, stats, key)
    assert diff["component_scores"]["tempo_density"] > diff_default["component_scores"]["tempo_density"]
    assert DEFAULT_BPM == 120  # guard the assumption above


def test_analyze_rhythm_exposes_primary_bpm():
    """The headline BPM is computed once in analyze_rhythm for all consumers."""
    p = stream.Part()
    p.append(meter.TimeSignature("4/4"))
    p.append(tempo.MetronomeMark(number=90))
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))
    s = stream.Score()
    s.insert(0, p)

    assert analyze_rhythm(s)["primary_bpm"] == 90.0


# --- M7: accidental-outside-key detection actually discriminates -----------

def test_m7_accidental_outside_key_true_and_false():
    # G major = 1 sharp. F# is diatonic; G# and Bb are chromatic.
    assert _is_accidental_outside_key(pitch.Pitch("F#4"), 1) is False
    assert _is_accidental_outside_key(pitch.Pitch("G#4"), 1) is True
    # C major = 0 sharps: any sounding accidental is chromatic.
    assert _is_accidental_outside_key(pitch.Pitch("B-4"), 0) is True
    # F major = 1 flat: Bb is diatonic.
    assert _is_accidental_outside_key(pitch.Pitch("B-4"), -1) is False
    # No accidental object -> not "outside key".
    assert _is_accidental_outside_key(pitch.Pitch("C4"), 0) is False


# --- M13: duration integrates across tempo changes -------------------------

def test_m13_duration_integrates_tempo_changes():
    """A piece that is half at 60 BPM and half at 120 BPM must be longer than
    the same length taken entirely at 120 BPM (the old constant-tempo estimate)."""
    p = stream.Part()
    p.append(meter.TimeSignature("4/4"))
    p.append(tempo.MetronomeMark(number=60))
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))  # 4 quarters @ 60 bpm = 4.0s
    p.append(tempo.MetronomeMark(number=120))
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))  # 4 quarters @ 120 bpm = 2.0s
    s = stream.Score()
    s.insert(0, p)

    integrated = _estimate_duration_seconds(s, [{"bpm": 60}, {"bpm": 120}])
    constant_120 = round(float(s.highestTime) / 120 * 60, 1)

    assert integrated is not None
    # ~6.0s integrated vs 4.0s if it had wrongly used 120 BPM throughout.
    assert integrated > constant_120
    assert integrated == pytest.approx(6.0, abs=0.2)


# --- M11: chord progression dict no longer carries the duplicate _sample ----

def test_m11_no_duplicate_chord_progression_sample(grand_staff_score):
    from analyzer.chord_analysis import analyze_chords

    key = analyze_key(grand_staff_score)
    chords = analyze_chords(grand_staff_score, key, use_llm=False)
    assert "chord_progression_full" in chords
    assert "chord_progression_sample" not in chords


# --- Issue #21: every tempo is read through getQuarterBPM ------------------

def test_sounding_only_tempo_mark_yields_its_bpm():
    """MuseScore hidden playback tempos have only a sounding number; reading
    ``.number`` left them None. They must surface as real BPMs."""
    p = stream.Part()
    p.append(meter.TimeSignature("4/4"))
    mark = tempo.MetronomeMark()
    mark.numberSounding = 165
    p.append(mark)
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))
    s = stream.Score()
    s.insert(0, p)

    rhythm = analyze_rhythm(s)
    assert [t["bpm"] for t in rhythm["tempos"]] == [165.0]
    assert rhythm["primary_bpm"] == 165.0


def test_dotted_quarter_referent_converts_to_quarter_bpm():
    """A dotted-quarter = 60 mark sounds at 90 quarter BPM."""
    p = stream.Part()
    p.append(meter.TimeSignature("6/8"))
    p.append(tempo.MetronomeMark(number=60, referent=duration.Duration(1.5)))
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.5))
    s = stream.Score()
    s.insert(0, p)

    assert [t["bpm"] for t in analyze_rhythm(s)["tempos"]] == [90.0]


def test_text_only_tempo_mark_stays_listed_with_none_bpm():
    """Text-only marks (no written or sounding number) stay in the tempo list
    with ``bpm: None`` rather than being dropped."""
    p = stream.Part()
    p.append(meter.TimeSignature("4/4"))
    p.append(tempo.MetronomeMark(text="dolce"))
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))
    s = stream.Score()
    s.insert(0, p)

    tempos = analyze_rhythm(s)["tempos"]
    assert tempos[0]["bpm"] is None
    assert tempos[0]["text"] == "dolce"


def test_duration_integrates_sounding_only_marks():
    """Duration integrates hidden (sounding-only) tempo marks segment by
    segment instead of ignoring them and falling back to a constant tempo."""
    p = stream.Part()
    p.append(meter.TimeSignature("4/4"))
    fast = tempo.MetronomeMark()
    fast.numberSounding = 120
    p.append(fast)
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))  # 4 ql @ 120 = 2.0s
    slow = tempo.MetronomeMark()
    slow.numberSounding = 60
    p.append(slow)
    for _ in range(4):
        p.append(note.Note("C4", quarterLength=1.0))  # 4 ql @ 60 = 4.0s
    s = stream.Score()
    s.insert(0, p)

    integrated = _estimate_duration_seconds(s, [])
    assert integrated is not None
    assert integrated == pytest.approx(6.0, abs=0.2)
