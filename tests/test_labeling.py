"""Tests for the shared labeling core (issue #3).

The two export paths used to compute a beginner label twice: over music21 in
``export.annotate`` and over raw .mscx XML with a fixed MIDI-to-name table in
``export.mscz_inject``. These pin the one core both now use, and that a
flat-key piece gets the same spelling and the same guided selection through
either path.
"""

import xml.etree.ElementTree as ET
import zipfile

import pytest
from music21 import meter, note, pitch, stream

from export import annotate, labeling, mscz_inject
from export.profiles import get_profile

# ---------------------------------------------------------------------------
# Shared function / policy
# ---------------------------------------------------------------------------

def test_both_paths_label_through_one_core():
    """Both export paths call the same label function and selection policy."""
    assert annotate.label_for is labeling.label_for
    assert annotate.select_labels is labeling.select_labels
    assert mscz_inject.label_for is labeling.label_for
    assert mscz_inject.select_labels is labeling.select_labels


def test_accidental_helper_has_one_home():
    """The out-of-key test lives in analyzer and labeling re-exports it (#23)."""
    from analyzer.key_analysis import _is_accidental_outside_key as analyzer_fn

    assert labeling._is_accidental_outside_key is analyzer_fn


# ---------------------------------------------------------------------------
# label_for
# ---------------------------------------------------------------------------

def test_label_for_single_note():
    assert labeling.label_for([pitch.Pitch("B-4")]) == "Bb"


def test_label_for_dyad_collapses_octave_duplicate():
    dyad = [pitch.Pitch("C4"), pitch.Pitch("C5")]
    assert labeling.label_for(dyad) == "C"


def test_label_for_dyad_keeps_octave_duplicate_when_octaves_shown():
    dyad = [pitch.Pitch("G5"), pitch.Pitch("G6")]
    assert labeling.label_for(dyad, octaves=True) == "G5/G6"


def test_label_for_dyad_shows_both_pitches():
    dyad = [pitch.Pitch("C4"), pitch.Pitch("E4")]
    assert labeling.label_for(dyad) == "C/E"


def test_label_for_triad_prefers_analyzed_chord_name():
    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "name": "C"},
    ]}
    pitches = [pitch.Pitch("C4"), pitch.Pitch("E4"), pitch.Pitch("G4")]
    assert labeling.label_for(pitches, chord_info, 1, 1.0) == "C"


def test_label_for_many_notes_falls_back_to_three_plus():
    pitches = [pitch.Pitch(n) for n in ("C4", "E4", "G4", "B4", "D5")]
    assert labeling.label_for(pitches) == "C/E/G+"


def test_label_for_empty_is_none():
    assert labeling.label_for([]) is None


# ---------------------------------------------------------------------------
# label_for: Icelandic note names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("B4", "H"),      # natural B -> H
    ("B-4", "B"),     # B-flat -> B (flats are mapped before naturals)
    ("A-4", "As"),
    ("E-4", "Es"),
    ("D-4", "Des"),
    ("G-4", "Ges"),
    ("C-4", "Ces"),
    ("F-4", "Fes"),
    ("F#4", "Fís"),
    ("B#4", "Hís"),
    ("C#4", "Cís"),
    ("G#4", "Gís"),
    ("A4", "A"),      # naturals other than B are unchanged
])
def test_label_for_icelandic_mapping(name, expected):
    assert labeling.label_for([pitch.Pitch(name)], note_names="icelandic") == expected


def test_label_for_icelandic_keeps_octave_numbers():
    assert labeling.label_for(
        [pitch.Pitch("B4")], octaves=True, note_names="icelandic",
    ) == "H4"
    assert labeling.label_for(
        [pitch.Pitch("F#5")], octaves=True, note_names="icelandic",
    ) == "Fís5"


def test_label_for_icelandic_slash_label():
    ps = [pitch.Pitch("B3"), pitch.Pitch("F4"), pitch.Pitch("A-4")]
    assert labeling.label_for(
        ps, octaves=True, note_names="icelandic",
    ) == "H3/F4/As4"


def test_label_for_icelandic_chord_root():
    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "name": "Bø7"},
    ]}
    ps = [pitch.Pitch("B4"), pitch.Pitch("D5"), pitch.Pitch("F5")]
    assert labeling.label_for(
        ps, chord_info, 1, 1.0, note_names="icelandic",
    ) == "Hø7"


def test_label_for_icelandic_chord_flat_root_and_quality():
    # Bb root becomes B; the quality letters ("maj", "dim") are never treated
    # as note letters.
    maj = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "name": "B-maj7"},
    ]}
    dim = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "name": "Bdim"},
    ]}
    triad = [pitch.Pitch("B-4"), pitch.Pitch("D5"), pitch.Pitch("F5")]
    assert labeling.label_for(
        triad, maj, 1, 1.0, note_names="icelandic",
    ) == "Bmaj7"
    assert labeling.label_for(
        triad, dim, 1, 1.0, note_names="icelandic",
    ) == "Hdim"


# ---------------------------------------------------------------------------
# spell_midi
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("midi,key_sharps,expected", [
    (68, -3, "Ab"),   # Ab in Eb major (3 flats)
    (63, -3, "Eb"),
    (70, -2, "Bb"),   # Bb in Bb major (2 flats)
    (66, 2, "F#"),    # F# in D major (2 sharps)
    (61, 0, "C#"),    # no key signature: music21 default spelling
])
def test_spell_midi_follows_key_signature(midi, key_sharps, expected):
    assert labeling.spell_midi(midi, key_sharps).name.replace("-", "b") == expected


def test_spell_midi_keeps_chromatic_spelling():
    # Ab (pc 8) is not diatonic in Bb major, so its default sharp spelling stays.
    assert labeling.spell_midi(68, -2).name == "G#"


# ---------------------------------------------------------------------------
# pitch_from_tpc
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tpc,midi,expected", [
    (14, 60, "C4"),
    (15, 67, "G4"),
    (13, 65, "F4"),
    (12, 70, "Bb4"),    # tpc 12 = Bb
    (11, 63, "Eb4"),
    (10, 68, "Ab4"),
    (9, 61, "Db4"),     # chromatic flat keeps Db, not C#
    (20, 66, "F#4"),
    (21, 61, "C#4"),
    (0, 58, "Cbb4"),    # double flat; sounds as Bb3
    (28, 62, "C##4"),   # double sharp; sounds as D4
    (26, 60, "B#3"),    # B#3 sounds as MIDI 60 (C4)
    (7, 59, "Cb4"),     # Cb4 sounds as MIDI 59 (B3)
])
def test_pitch_from_tpc_spells_exactly(tpc, midi, expected):
    p = labeling.pitch_from_tpc(tpc, midi)
    assert p.nameWithOctave.replace("-", "b") == expected
    # The spelled pitch still sounds at the given MIDI int.
    assert p.midi == midi


# ---------------------------------------------------------------------------
# select_labels guided policy
# ---------------------------------------------------------------------------

def _events(pitches_by_part):
    parts = []
    for part_pitches in pitches_by_part:
        parts.append([
            labeling.PartEvent([pitch.Pitch(p)], measure=1, beat=float(i + 1), target=i)
            for i, p in enumerate(part_pitches)
        ])
    return parts


def test_guided_keeps_first_note_and_accidental():
    # Ten notes (cap = 2): the first, then the first chromatic G# in C major.
    parts = _events([["C4", "D4", "E4", "F4", "G#4", "A4", "B4", "C5", "D5", "E5"]])
    selected = labeling.select_labels(parts, "guided", key_sharps=0)
    targets = [ev.target for ev in selected]
    assert targets == [0, 4]


def test_guided_drops_everything_under_cap():
    # 20% of 4 notes is 0, so even the first note is capped out.
    parts = _events([["C4", "D4", "E4", "F4"]])
    assert labeling.select_labels(parts, "guided", key_sharps=0) == []


def test_none_profile_labels_nothing():
    parts = _events([["C4", "D4"]])
    assert labeling.select_labels(parts, "none") == []


def test_guided_reentry_rest_is_tracked_per_voice():
    """A rest in one voice must not label a re-entry in another voice (#15)."""
    events = [
        labeling.PartEvent([pitch.Pitch("C4")], measure=1, beat=1.0,
                           quarter_length=1.0, target="v1-beat1", voice="1"),
        labeling.PartEvent([], measure=1, beat=1.0, quarter_length=2.0,
                           is_rest=True, voice="2"),
        labeling.PartEvent([pitch.Pitch("D4")], measure=1, beat=2.0,
                           quarter_length=1.0, target="v1-beat2", voice="1"),
        labeling.PartEvent([pitch.Pitch("C3")], measure=1, beat=3.0,
                           quarter_length=1.0, target="v2-beat3", voice="2"),
    ]
    # Filler brings the total to 10, so the 20% cap keeps two labels.
    events += [
        labeling.PartEvent([pitch.Pitch("E4")], measure=1, beat=float(i + 4),
                           quarter_length=1.0, target="filler%d" % i, voice="1")
        for i in range(7)
    ]

    selected = labeling.select_labels([events], "guided", key_sharps=0)

    # The voice-2 rest is not a re-entry for voice 1, so "v1-beat2" is not
    # labelled. Voice 2's own re-entry after its rest is.
    assert [ev.target for ev in selected] == ["v1-beat1", "v2-beat3"]


# ---------------------------------------------------------------------------
# Cross-path parity
# ---------------------------------------------------------------------------

_MSCX_MULTI = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<museScore version="4.20">\n'
    '  <Score>\n'
    '    <Division>480</Division>\n'
    '    <Staff id="1">\n'
    '%s'
    '    </Staff>\n'
    '  </Score>\n'
    '</museScore>\n'
)


def _chord_xml(midi, duration_type, tpc=None):
    inner = "<pitch>%d</pitch>" % midi
    if tpc is not None:
        inner += "<tpc>%d</tpc>" % tpc
    return "<Chord><durationType>%s</durationType><Note>%s</Note></Chord>" % (
        duration_type, inner,
    )


def _rest_xml(duration_type):
    return "<Rest><durationType>%s</durationType></Rest>" % duration_type


def _flat_key_mscx():
    """Three 4/4 measures in Eb major: a re-entry after a half rest, no leaps."""
    m1 = "<Measure><voice>%s%s%s</voice></Measure>" % (
        _chord_xml(63, "quarter"), _chord_xml(70, "quarter"), _rest_xml("half"),
    )
    m2 = "<Measure><voice>%s</voice></Measure>" % "".join(
        _chord_xml(m, "quarter") for m in (68, 67, 65, 63)
    )
    m3 = "<Measure><voice>%s</voice></Measure>" % "".join(
        _chord_xml(m, "quarter") for m in (58, 63, 65, 67)
    )
    return _MSCX_MULTI % (m1 + m2 + m3)


def _flat_key_score():
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))

    def measure(number, items):
        m = stream.Measure(number=number)
        for name, ql in items:
            if name is None:
                m.append(note.Rest(quarterLength=ql))
            else:
                m.append(note.Note(name, quarterLength=ql))
        return m

    part.append(measure(1, [("E-4", 1), ("B-4", 1), (None, 2)]))
    part.append(measure(2, [("A-4", 1), ("G4", 1), ("F4", 1), ("E-4", 1)]))
    part.append(measure(3, [("B-3", 1), ("E-4", 1), ("F4", 1), ("G4", 1)]))
    score = stream.Score()
    score.insert(0, part)
    return score


def _build_score(measure_specs):
    """Build a single-part 4/4 score from per-measure note/rest specs."""
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))

    def measure(number, items):
        m = stream.Measure(number=number)
        for name, ql in items:
            if name is None:
                m.append(note.Rest(quarterLength=ql))
            else:
                m.append(note.Note(name, quarterLength=ql))
        return m

    for i, items in enumerate(measure_specs, start=1):
        part.append(measure(i, items))
    score = stream.Score()
    score.insert(0, part)
    return score


def _chromatic_flat_mscx():
    """Three 4/4 measures in Eb major; the second note is a chromatic Db."""
    def m(chords):
        return "<Measure><voice>%s</voice></Measure>" % "".join(
            _chord_xml(midi, "quarter", tpc) for midi, tpc in chords
        )

    return _MSCX_MULTI % (
        m([(63, 11), (61, 9), (60, 14), (58, 12)])
        + m([(63, 11), (65, 13), (67, 15), (68, 10)])
        + m([(58, 12), (60, 14), (62, 16), (63, 11)])
    )


def _chromatic_flat_score():
    return _build_score([
        [("E-4", 1), ("D-4", 1), ("C4", 1), ("B-3", 1)],
        [("E-4", 1), ("F4", 1), ("G4", 1), ("A-4", 1)],
        [("B-3", 1), ("C4", 1), ("D4", 1), ("E-4", 1)],
    ])


def _chromatic_sharp_mscx():
    """Three 4/4 measures in D major; the second note is a chromatic E#."""
    def m(chords):
        return "<Measure><voice>%s</voice></Measure>" % "".join(
            _chord_xml(midi, "quarter", tpc) for midi, tpc in chords
        )

    return _MSCX_MULTI % (
        m([(62, 16), (65, 25), (66, 20), (67, 15)])
        + m([(69, 17), (71, 19), (73, 21), (74, 16)])
        + m([(76, 18), (78, 20), (79, 15), (81, 17)])
    )


def _chromatic_sharp_score():
    return _build_score([
        [("D4", 1), ("E#4", 1), ("F#4", 1), ("G4", 1)],
        [("A4", 1), ("B4", 1), ("C#5", 1), ("D5", 1)],
        [("E5", 1), ("F#5", 1), ("G5", 1), ("A5", 1)],
    ])


def _music21_labels(score):
    out = []
    for n in score.recurse().notes:
        if not n.lyrics:
            continue
        midis = tuple(p.midi for p in (n.pitches if n.isChord else [n.pitch]))
        out.append((n.measureNumber, round(float(n.beat), 3), midis, n.lyrics[0].text))
    return out


def _mscz_labels(path, key_sharps):
    with zipfile.ZipFile(str(path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    score_el = root.find(".//Score")
    staves = [c for c in score_el if c.tag == "Staff"]
    parts = mscz_inject._collect_events(staves, key_sharps)
    out = []
    for ev in parts[0]:
        if ev.is_rest:
            continue
        text = ev.target.find("Lyrics/text")
        if text is not None:
            midis = tuple(p.midi for p in ev.pitches)
            out.append((ev.measure, round(ev.beat, 3), midis, text.text))
    return out


def test_guided_labels_same_notes_and_spelling_both_paths(tmp_path):
    key_info = {"sharps_flats_count": -3}

    annotated = annotate.annotate_score(
        _flat_key_score(), get_profile("guided"), key_info=key_info,
    )
    m21_labels = _music21_labels(annotated)

    src = tmp_path / "flat.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("flat.mscx", _flat_key_mscx())
    out = tmp_path / "flat_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided", key_info=key_info,
    )

    assert _mscz_labels(out, -3) == m21_labels
    # First note and the re-entry, spelled as flats in a flat key.
    assert [text for *_, text in m21_labels] == ["Eb", "Ab"]


def test_chromatic_flat_spells_same_both_paths(tmp_path):
    """A Db in Eb major stays Db through both paths (acceptance criterion 2)."""
    key_info = {"sharps_flats_count": -3}

    src = tmp_path / "chromatic_flat.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("chromatic_flat.mscx", _chromatic_flat_mscx())

    out = tmp_path / "chromatic_flat_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided", key_info=key_info,
    )
    mscz_labels = _mscz_labels(out, -3)

    annotated = annotate.annotate_score(
        _chromatic_flat_score(), get_profile("guided"), key_info=key_info,
    )
    m21_labels = _music21_labels(annotated)

    assert mscz_labels == m21_labels
    # First note plus the first chromatic flat: Db, never C#.
    assert [text for *_, text in mscz_labels] == ["Eb", "Db"]


def test_chromatic_sharp_spells_same_both_paths(tmp_path):
    """An E# in D major stays E# through both paths."""
    key_info = {"sharps_flats_count": 2}

    src = tmp_path / "chromatic_sharp.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("chromatic_sharp.mscx", _chromatic_sharp_mscx())

    out = tmp_path / "chromatic_sharp_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided", key_info=key_info,
    )
    mscz_labels = _mscz_labels(out, 2)

    annotated = annotate.annotate_score(
        _chromatic_sharp_score(), get_profile("guided"), key_info=key_info,
    )
    m21_labels = _music21_labels(annotated)

    assert mscz_labels == m21_labels
    # First note plus the first chromatic sharp: E#, never F.
    assert [text for *_, text in mscz_labels] == ["D", "E#"]


# ---------------------------------------------------------------------------
# Same-onset voices on one staff merge into one label (#15)
# ---------------------------------------------------------------------------

def _two_voice_measure(voice_one, voice_two, measure_number=1):
    """One staff, one measure, two voices starting together."""
    score = stream.Score()
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))

    measure = stream.Measure(number=measure_number)
    upper = stream.Voice(id="1")
    lower = stream.Voice(id="2")
    upper.append(note.Note(voice_one, quarterLength=4))
    lower.append(note.Note(voice_two, quarterLength=4))
    measure.insert(0, upper)
    measure.insert(0, lower)
    part.append(measure)

    score.insert(0, part)
    return score


def test_same_onset_voices_merge_into_one_label():
    """A D6 and a B5 on one beat read as one 'B5/D6' label on one note."""
    annotated = annotate.annotate_score(
        _two_voice_measure("D6", "B5"),
        get_profile("full", include_octaves=True),
    )
    notes = {n.nameWithOctave: n for n in annotated.recurse().notes}

    assert notes["B5"].lyrics[0].text == "B5/D6"
    assert not notes["D6"].lyrics


def test_same_onset_duplicate_labels_collapse():
    """Two voices singing the same note produce one label, not 'E5/E5'."""
    annotated = annotate.annotate_score(
        _two_voice_measure("E5", "E5"),
        get_profile("full", include_octaves=True),
    )
    labelled = [n for n in annotated.recurse().notes if n.lyrics]

    assert len(labelled) == 1
    assert labelled[0].lyrics[0].text == "E5"


def test_different_staves_never_merge():
    """A C5 on one staff and an E4 on another keep their own labels."""
    score = stream.Score()
    for name in ("C5", "E4"):
        part = stream.Part()
        part.append(meter.TimeSignature("4/4"))
        measure = stream.Measure(number=1)
        measure.append(note.Note(name, quarterLength=4))
        part.append(measure)
        score.insert(0, part)

    annotated = annotate.annotate_score(
        score, get_profile("full", include_octaves=True),
    )
    notes = {n.nameWithOctave: n for n in annotated.recurse().notes}

    assert notes["C5"].lyrics[0].text == "C5"
    assert notes["E4"].lyrics[0].text == "E4"


def test_same_onset_merge_same_both_paths(tmp_path):
    """The .mscz path merges same-onset voices exactly like the music21 path."""
    measure_xml = "<Measure><voice>%s</voice><voice>%s</voice></Measure>" % (
        _chord_xml(86, "whole"),   # D6
        _chord_xml(83, "whole"),   # B5
    )
    src = tmp_path / "two_voice.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("two_voice.mscx", _MSCX_MULTI % measure_xml)
    out = tmp_path / "two_voice_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="full", octaves=True,
    )

    mscz_labels = _mscz_labels(out, 0)

    annotated = annotate.annotate_score(
        _two_voice_measure("D6", "B5"),
        get_profile("full", include_octaves=True),
    )
    m21_labels = _music21_labels(annotated)

    assert mscz_labels == m21_labels
    assert [text for *_, text in mscz_labels] == ["B5/D6"]


def test_location_fraction_jump_moves_voice_to_beat_three(tmp_path):
    """A <location> cursor jump places a voice's notes on the right beat (#15).

    Voice 1 plays D6 then C6 (half notes). Voice 2 declares
    ``<location><fractions>1/2</fractions></location>`` before its B4 half, so
    B4 enters on beat 3 where C6 sounds: D6 alone on beat 1, then B4/C6 merged.
    """
    voice_one = _chord_xml(86, "half") + _chord_xml(84, "half")  # D6, C6
    voice_two = "<location><fractions>1/2</fractions></location>" + _chord_xml(71, "half")
    measure_xml = "<Measure><voice>%s</voice><voice>%s</voice></Measure>" % (
        voice_one, voice_two,
    )
    src = tmp_path / "location.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("location.mscx", _MSCX_MULTI % measure_xml)
    out = tmp_path / "location_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="full", octaves=True,
    )

    assert _mscz_labels(out, 0) == [
        (1, 1.0, (86,), "D6"),
        (1, 3.0, (71,), "B4/C6"),
    ]


def test_triplet_onset_merges_exactly(tmp_path):
    """Same-onset notes after a triplet merge (onsets compared exactly) (#15).

    Voice 1 plays two eighth triplets on C5 then a D6 half; voice 2 plays
    C4, D4, E4. The first note of the second triplet lands exactly on beat 2,
    where voice 2's D4 sits, so they merge into one ``D4/C5`` label instead of
    drifting apart through accumulated floats.
    """
    triplet = (
        "<Tuplet><normalNotes>2</normalNotes><actualNotes>3</actualNotes>"
        "<baseNote>eighth</baseNote></Tuplet>"
    )
    voice_one = (
        triplet
        + "".join(_chord_xml(72, "eighth") for _ in range(3))  # C5 triplet 1
        + "<endTuplet/>"
        + triplet
        + "".join(_chord_xml(72, "eighth") for _ in range(3))  # C5 triplet 2
        + "<endTuplet/>"
        + _chord_xml(86, "half")  # D6
    )
    voice_two = (
        _chord_xml(60, "quarter") + _chord_xml(62, "quarter") + _chord_xml(64, "half")
    )
    measure_xml = "<Measure><voice>%s</voice><voice>%s</voice></Measure>" % (
        voice_one, voice_two,
    )
    src = tmp_path / "triplet.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("triplet.mscx", _MSCX_MULTI % measure_xml)
    out = tmp_path / "triplet_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="full", octaves=True,
    )

    labels = _mscz_labels(out, 0)
    # Voice 2's D4 (midi 62) is the carrier of the merged label on beat 2.
    assert (1, 2.0, (62,), "D4/C5") in labels
    # D4 no longer carries its own separate label.
    assert not any(text == "D4" for *_, text in labels)
