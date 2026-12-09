"""Regression tests for analyzer/chord_analysis (the --no-llm Tier-4 bug).

When use_llm is False, NO Anthropic client may be constructed and no network
call may happen — even if ANTHROPIC_API_KEY is set. We enforce this by making
client construction raise; the analysis must still complete.
"""

import copy

import pytest
from music21 import chord as m21chord, harmony, meter, note, stream

import llm.chord_names as chord_names
import llm.client as llm_client
from analyzer.chord_analysis import (
    analyze_chords,
    _identify_chord_tiered,
    _normalize_to_pitch_classes,
)
from analyzer.key_analysis import analyze_key, key_from_string
from export.annotate import _inject_guided_chord_symbols


def _explode(*args, **kwargs):
    raise AssertionError("Anthropic client must not be constructed when use_llm=False")


def test_analyze_chords_no_llm_never_constructs_client(monkeypatch, grand_staff_score):
    # Even with a key set (and a namer supplied), client construction would
    # blow up if reached.
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "dummy-key")
    monkeypatch.setattr(llm_client.anthropic, "Anthropic", _explode)
    monkeypatch.setattr(chord_names, "ANTHROPIC_API_KEY", "dummy-key")

    key_info = analyze_key(grand_staff_score)
    result = analyze_chords(
        grand_staff_score,
        key_info,
        use_llm=False,
        chord_namer=chord_names.identify_chords,
    )

    assert isinstance(result, dict)
    assert result["total_chords"] >= 1
    # Tier 4 (claude) must have contributed nothing.
    assert result["identification_stats"].get("claude", 0) == 0


def test_identify_chords_empty_key_returns_empty_without_client(monkeypatch):
    monkeypatch.setattr(chord_names, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(llm_client.anthropic, "Anthropic", _explode)

    batch = [{
        "pitch_classes_label": "[C E G]",
        "pitches": ["C4", "E4", "G4"],
        "measure": 1,
    }]
    assert chord_names.identify_chords(batch, "C major") == {}


# music21's RomanNumeral.pitchedCommonName degrades to verbose interval prose
# for unusual voicings. These are the three real forms seen in the wild
# (issue #4); each maps back to its compact Roman figure.
@pytest.mark.parametrize(
    "pitches, verbose_name, figure",
    [
        (["Bb2", "E5"], "Augmented Eighteenth above Bb", "iiio4"),
        (["C3", "E6"], "Major 24th above C", "I"),
        (["F3", "D5", "D6"], "Major Sixth with octave doublings above F", "ii6"),
    ],
)
def test_verbose_interval_names_replaced_by_roman_figure(pitches, verbose_name, figure):
    ch = m21chord.Chord(pitches)
    # Guard the fixture: the chord really does produce the verbose prose.
    assert ch.pitchedCommonName == verbose_name

    pcs = _normalize_to_pitch_classes(ch)
    name, rn_fig, tier = _identify_chord_tiered(ch, pcs, key_from_string("C major"))

    assert tier == "roman"
    assert name == figure
    assert " above " not in name
    assert rn_fig == figure


def test_analyze_chords_excludes_verbose_interval_names():
    """No ' above ' prose reaches unique_chords or the progression."""
    s = stream.Score()
    part = stream.Part()
    for pitches in (["Bb2", "E5"], ["C3", "E6"], ["F3", "D5", "D6"]):
        part.append(m21chord.Chord(pitches, quarterLength=1.0))
    s.insert(0, part)

    result = analyze_chords(s, {"detected_key": "C major"}, use_llm=False)

    assert result["unique_chords"], "expected some identified chords"
    assert all(" above " not in n for n in result["unique_chords"])
    for entry in result["chord_progression_full"]:
        assert " above " not in entry["name"]


def test_unidentified_chord_uses_pitch_label_not_sentinel_name():
    """An unidentified chord carries name=None and its pitch label separately,
    and is excluded from the chord summaries."""
    s = stream.Score()
    part = stream.Part()
    part.append(m21chord.Chord(["C4", "C#4", "D4", "D#4", "E4"], quarterLength=1.0))
    s.insert(0, part)

    result = analyze_chords(s, {"detected_key": None}, use_llm=False)

    entry = result["chord_progression_full"][0]
    assert entry["name"] is None
    assert entry["pitch_label"] == "[C C# D Eb E]"
    assert result["unique_chords"] == []
    assert result["most_common_chords"] == []
    # Tier-5 label is still surfaced for complex chords.
    assert result["complex_chords"][0]["name"] == entry["pitch_label"]


@pytest.mark.parametrize(
    "pitches, expected",
    [
        (["C4", "E4", "G4"], "C"),
        (["F3", "A3", "C4"], "F"),
        (["G3", "B3", "D4", "F4"], "G7"),
        (["E3", "G3", "C4"], "C/E"),
        (["G4", "B4", "D5"], "G"),
        (["A4", "C5", "E5"], "Am"),
        (["E4", "G4", "C5"], "C/E"),
    ],
)
def test_tier1_names_against_real_bass(pitches, expected):
    """Tier 1 must voice above the real bass, not the lowest pitch class (#33)."""
    s = stream.Score()
    part = stream.Part()
    part.append(m21chord.Chord(pitches, quarterLength=1.0))
    s.insert(0, part)

    result = analyze_chords(s, {"detected_key": "C major"}, use_llm=False)

    assert result["unique_chords"] == [expected]


# ---------------------------------------------------------------------------
# Guided chord symbols follow measure offset, not beat (#22)
# ---------------------------------------------------------------------------

def _change_on_beat_two(ts, rest_ql, chord_ql):
    """Two measures: a full C chord, then a rest and a G chord on beat 2.

    The G chord is the first event of measure 2, so the guided injector (one
    symbol per measure) will place it at its own offset — the case #22 fixes.
    """
    measure_ql = float(meter.TimeSignature(ts).barDuration.quarterLength)
    s = stream.Score()
    part = stream.Part()
    part.append(meter.TimeSignature(ts))

    m1 = stream.Measure(number=1)
    m1.append(m21chord.Chord(["C4", "E4", "G4"], quarterLength=measure_ql))
    m2 = stream.Measure(number=2)
    m2.append(note.Rest(quarterLength=rest_ql))
    m2.append(m21chord.Chord(["G3", "B3", "D4"], quarterLength=chord_ql))
    part.append(m1)
    part.append(m2)

    s.insert(0, part)
    return s


def _chord_symbol_offsets(score):
    offsets = {}
    for m in score.parts[0].getElementsByClass(stream.Measure):
        for cs in m.getElementsByClass(harmony.ChordSymbol):
            offsets[m.number] = float(cs.getOffsetBySite(m))
    return offsets


@pytest.mark.parametrize(
    "ts, rest_ql, chord_ql, expected_offset",
    [
        ("6/8", 1.5, 1.5, 1.5),   # beat 2 is a dotted quarter == 1.5 ql
        ("2/2", 2.0, 2.0, 2.0),   # beat 2 is a half == 2.0 ql
        ("4/4", 1.0, 3.0, 1.0),   # beat 2 is a quarter == 1.0 ql (unchanged)
    ],
)
def test_guided_chord_symbol_uses_measure_offset(ts, rest_ql, chord_ql, expected_offset):
    score = _change_on_beat_two(ts, rest_ql, chord_ql)
    result = analyze_chords(score, {"detected_key": "C major"}, use_llm=False)

    # Analysis records the measure offset in quarter lengths, not just beat.
    m2_entry = next(e for e in result["chord_progression_full"] if e["measure"] == 2)
    assert m2_entry["beat"] == 2.0
    assert m2_entry["offset"] == expected_offset

    annotated = copy.deepcopy(score)
    _inject_guided_chord_symbols(annotated, result)

    assert _chord_symbol_offsets(annotated)[2] == expected_offset


def test_guided_chord_symbol_falls_back_to_beat_offset_for_old_entries():
    """Entries cached before #22 carry no ``offset``; use ``beat - 1.0``."""
    s = stream.Score()
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))
    m = stream.Measure(number=1)
    m.append(note.Rest(quarterLength=1.0))
    m.append(m21chord.Chord(["G3", "B3", "D4"], quarterLength=3.0))
    part.append(m)
    s.insert(0, part)

    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 2.0, "name": "G"},
    ]}
    _inject_guided_chord_symbols(s, chord_info)

    assert _chord_symbol_offsets(s)[1] == 1.0
