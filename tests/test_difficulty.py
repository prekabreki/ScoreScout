"""Regression test for analyzer/difficulty (audit H9: difficulty clamping).

A purely-melodic score has no chords, so the raw avg_chord_size computation
yields round(-1) == -1 for chord_density; that component must floor at 0, and
nothing may drag overall or any component below zero.
"""

from music21 import key as m21key
from music21 import meter, note, stream

from analyzer.difficulty import analyze_difficulty
from analyzer.rhythm_analysis import analyze_rhythm
from analyzer.stats import analyze_stats
from analyzer.key_analysis import analyze_key


def test_melodic_difficulty_all_components_nonnegative(melodic_score):
    rhythm = analyze_rhythm(melodic_score)
    stats = analyze_stats(melodic_score)
    key = analyze_key(melodic_score)

    diff = analyze_difficulty(melodic_score, rhythm, stats, key)

    assert diff["overall_difficulty"] >= 0
    assert diff["component_scores"], "expected component scores"
    for name, value in diff["component_scores"].items():
        assert value >= 0, f"component {name} is negative: {value}"
    # chord_density specifically is the H9 regression point.
    assert diff["component_scores"]["chord_density"] == 0


def test_grand_staff_difficulty_well_formed(grand_staff_score):
    rhythm = analyze_rhythm(grand_staff_score)
    stats = analyze_stats(grand_staff_score)
    key = analyze_key(grand_staff_score)

    diff = analyze_difficulty(grand_staff_score, rhythm, stats, key)

    assert 1 <= diff["overall_difficulty"] <= 10
    for name, value in diff["component_scores"].items():
        assert 0 <= value <= 10, f"{name} out of range: {value}"


def _scale_score(names, key_sharps):
    score = stream.Score()
    part = stream.Part()
    part.append(m21key.KeySignature(key_sharps))
    part.append(meter.TimeSignature("4/4"))
    for name in names:
        part.append(note.Note(name, quarterLength=1.0))
    score.insert(0, part)
    return score


def _accidentals_component(score):
    rhythm = analyze_rhythm(score)
    stats = analyze_stats(score)
    key = analyze_key(score)
    return analyze_difficulty(score, rhythm, stats, key)["component_scores"]["accidentals"]


def test_diatonic_accidentals_not_counted_in_sharp_key():
    """A G-major scale's F# is diatonic, so it scores like a C-major scale (0)."""
    g_major = _scale_score(
        ["G4", "A4", "B4", "C5", "D5", "E5", "F#5", "G5"], 1,
    )
    c_major = _scale_score(
        ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5"], 0,
    )

    assert _accidentals_component(g_major) == 0
    assert _accidentals_component(c_major) == 0


def test_out_of_key_accidental_raises_score():
    """A C-major melody with one F# scores above zero on accidentals."""
    score = _scale_score(
        ["C4", "D4", "E4", "F#4", "G4", "A4", "B4", "C5"], 0,
    )

    assert _accidentals_component(score) > 0
