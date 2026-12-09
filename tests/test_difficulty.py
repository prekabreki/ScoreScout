"""Regression test for analyzer/difficulty (audit H9: difficulty clamping).

A purely-melodic score has no chords, so the raw avg_chord_size computation
yields round(-1) == -1 for chord_density; that component must floor at 0, and
nothing may drag overall or any component below zero.
"""

from music21 import chord as m21chord
from music21 import expressions, meter, note, stream

from analyzer.difficulty import analyze_difficulty
from analyzer.rhythm_analysis import analyze_rhythm
from analyzer.stats import analyze_stats
from analyzer.key_analysis import analyze_key
from export.annotate import annotate_score
from export.profiles import get_profile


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


def _left_hand_only_hard_score() -> stream.Score:
    """Grand staff whose easy right hand hides a wide, dense left hand."""
    score = stream.Score()

    treble = stream.Part()
    treble.append(meter.TimeSignature("4/4"))
    bass = stream.Part()
    bass.append(meter.TimeSignature("4/4"))

    for number in range(1, 5):
        right = stream.Measure(number=number)
        right.append(note.Note("C5", quarterLength=4.0))
        treble.append(right)

        left = stream.Measure(number=number)
        for _ in range(7):
            # C3 -> C5 spans two octaves: wider than a comfortable reach.
            left.append(m21chord.Chord(["C3", "G3", "C5"], quarterLength=0.5))
        bass.append(left)

    score.insert(0, treble)
    score.insert(0, bass)
    return score


def test_left_hand_wide_spans_and_density_get_marker():
    score = _left_hand_only_hard_score()
    rhythm = analyze_rhythm(score)
    stats = analyze_stats(score)
    key = analyze_key(score)

    diff = analyze_difficulty(score, rhythm, stats, key)

    assert diff["section_scores"], "expected per-window scores"
    first = diff["section_scores"][0]
    assert first["start_measure"] == 1
    assert first["end_measure"] == 4
    assert first["score"] >= 2

    annotated = annotate_score(score, get_profile("guided"), difficulty_info=diff)
    labels = [
        te.content
        for part in annotated.parts
        for te in part.recurse().getElementsByClass(expressions.TextExpression)
    ]
    assert "!! Hard" in labels
