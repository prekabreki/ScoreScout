"""Tests for direct .mscz annotation injection (export/mscz_inject.py).

Fixtures are tiny .mscz archives built from hand-written MuseScore XML, so
these run without MuseScore installed. They pin the beat counter that drives
(measure, beat)-keyed chord-name lookups: a tuplet and a grace note must not
drift the running beat.
"""

import xml.etree.ElementTree as ET
import zipfile
from fractions import Fraction

from music21 import chord as m21chord
from music21 import harmony, meter, note, stream

from export import annotate, mscz_inject
from export.labeling import pitch_from_tpc

_MSCX_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<museScore version="4.20">\n'
    '  <Score>\n'
    '    <Division>480</Division>\n'
    '    <Staff id="1">\n'
    '      <Measure>\n'
    '        <voice>%s</voice>\n'
    '      </Measure>\n'
    '    </Staff>\n'
    '  </Score>\n'
    '</museScore>\n'
)


def _note(pitch: int) -> str:
    return "<Note><pitch>%d</pitch></Note>" % pitch


def _chord(duration_type: str, pitches: list[int], marker: str = "") -> str:
    notes = "".join(_note(p) for p in pitches)
    return "<Chord>%s<durationType>%s</durationType>%s</Chord>" % (
        marker, duration_type, notes,
    )


def _build_mscz(tmp_path, voice_xml: str):
    mscz_path = tmp_path / "fixture.mscz"
    with zipfile.ZipFile(str(mscz_path), "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("fixture.mscx", _MSCX_TEMPLATE % voice_xml)
    return mscz_path


def _labels(mscz_path) -> list[str | None]:
    """Return each chord's injected lyric text, in document order."""
    with zipfile.ZipFile(str(mscz_path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    result = []
    for chord in root.iter("Chord"):
        text = chord.find("Lyrics/text")
        result.append(text.text if text is not None else None)
    return result


def _lyrics_verses(mscz_path) -> list[list[tuple[int, str | None]]]:
    """Return each chord's (verse, text) lyrics, in document order.

    A ``<Lyrics>`` without a ``<no>`` child is verse 0.
    """
    with zipfile.ZipFile(str(mscz_path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    result = []
    for chord in root.iter("Chord"):
        verses = []
        for lyrics in chord.findall("Lyrics"):
            no_el = lyrics.find("no")
            verse = int(no_el.text) if no_el is not None and no_el.text else 0
            text_el = lyrics.find("text")
            verses.append((verse, text_el.text if text_el is not None else None))
        result.append(verses)
    return result


def _progression() -> dict:
    return {
        "chord_progression_full": [
            {"measure": 1, "beat": 1.0, "name": "C"},
            {"measure": 1, "beat": 2.0, "name": "G"},
            {"measure": 1, "beat": 2.0 + 1.0 / 3.0, "name": "Am"},
            {"measure": 1, "beat": 2.0 + 2.0 / 3.0, "name": "F"},
            {"measure": 1, "beat": 3.0, "name": "C7"},
            # Decoy: only a drifted beat counter can land here.
            {"measure": 1, "beat": 4.0, "name": "Dm"},
        ]
    }


def test_tuplet_and_grace_do_not_drift_beats(tmp_path):
    """Labels land on the notes their (measure, beat) analysis belongs to."""
    voice = (
        _chord("quarter", [60, 64, 67])                       # beat 1.0 -> C
        + _chord("16th", [62], marker="<grace16/>")           # grace, beat 2.0
        + "<Tuplet><normalNotes>2</normalNotes>"
          "<actualNotes>3</actualNotes><baseNote>eighth</baseNote></Tuplet>"
        + _chord("eighth", [55, 59, 62])                      # beat 2.0    -> G
        + _chord("eighth", [57, 60, 64])                      # beat 2.3333 -> Am
        + _chord("eighth", [53, 57, 60])                      # beat 2.6667 -> F
        + "<endTuplet/>"
        + _chord("quarter", [48, 52, 55])                     # beat 3.0 -> C7
    )
    src = _build_mscz(tmp_path, voice)
    out = tmp_path / "annotated.mscz"

    mscz_inject.inject_mscz(str(src), str(out), chord_info=_progression())

    assert _labels(out) == ["C", "D", "G", "Am", "F", "C7"]


def test_plain_measure_beats_unchanged(tmp_path):
    """A measure without tuplets/grace keeps the pre-fix beat behaviour."""
    voice = (
        _chord("quarter", [60, 64, 67])   # beat 1.0 -> C
        + _chord("quarter", [55, 59, 62]) # beat 2.0 -> G
        + _chord("half", [57, 60, 64])    # beat 3.0 -> C7
    )
    src = _build_mscz(tmp_path, voice)
    out = tmp_path / "annotated.mscz"

    mscz_inject.inject_mscz(str(src), str(out), chord_info=_progression())

    assert _labels(out) == ["C", "G", "C7"]


def test_label_uses_free_lyric_verse(tmp_path):
    """A chord that already has a verse-1 lyric gets the label on verse 2."""
    chord = (
        "<Chord>"
        + _note(60) + _note(64) + _note(67)
        + "<durationType>quarter</durationType>"
        + "<Lyrics><text>Hel-</text></Lyrics>"
        + "</Chord>"
    )
    src = _build_mscz(tmp_path, chord)
    out = tmp_path / "annotated.mscz"

    mscz_inject.inject_mscz(
        str(src), str(out),
        chord_info={"chord_progression_full": [
            {"measure": 1, "beat": 1.0, "name": "C"},
        ]},
    )

    assert sorted(_lyrics_verses(out)[0]) == [(0, "Hel-"), (1, "C")]


def test_label_omits_verse_number_when_zero(tmp_path):
    """A chord with no lyrics keeps its label on verse 0 with no <no> child."""
    src = _build_mscz(tmp_path, _chord("quarter", [60, 64, 67]))
    out = tmp_path / "annotated.mscz"

    mscz_inject.inject_mscz(
        str(src), str(out),
        chord_info={"chord_progression_full": [
            {"measure": 1, "beat": 1.0, "name": "C"},
        ]},
    )

    assert _lyrics_verses(out) == [[(0, "C")]]
    with zipfile.ZipFile(str(out)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    assert root.find(".//Chord/Lyrics/no") is None


def test_dur_quarters_scales_tuplet_and_zeroes_grace():
    quarter = ET.fromstring("<Chord><durationType>quarter</durationType></Chord>")
    dotted = ET.fromstring(
        "<Chord><durationType>quarter</durationType><dots>1</dots></Chord>"
    )
    grace = ET.fromstring(
        "<Chord><grace16/><durationType>16th</durationType></Chord>"
    )

    assert mscz_inject._dur_quarters(quarter) == 1.0
    assert mscz_inject._dur_quarters(dotted) == 1.5
    # 3:2 triplet: written eighth lasts 2/3 of an eighth.
    assert mscz_inject._dur_quarters(quarter, tuplet_ratio=2.0 / 3.0) == 2.0 / 3.0
    assert mscz_inject._dur_quarters(grace) == 0.0


def test_tuplet_ratio_from_element():
    triplet = ET.fromstring(
        "<Tuplet><normalNotes>2</normalNotes><actualNotes>3</actualNotes></Tuplet>"
    )
    no_ratio = ET.fromstring("<Tuplet><baseNote>eighth</baseNote></Tuplet>")
    broken = ET.fromstring(
        "<Tuplet><normalNotes>0</normalNotes><actualNotes>3</actualNotes></Tuplet>"
    )

    assert mscz_inject._tuplet_ratio(triplet) == 2.0 / 3.0
    assert mscz_inject._tuplet_ratio(no_ratio) == 1.0
    assert mscz_inject._tuplet_ratio(broken) == 1.0


# ---------------------------------------------------------------------------
# Guided chord symbols and difficulty markers (#24)
# ---------------------------------------------------------------------------

_MSCX_MULTI_MEASURE = (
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


def _build_multi_mscz(tmp_path, measure_xmls: list[str], name="multi.mscz"):
    """A .mscz with one staff and one measure per entry in ``measure_xmls``."""
    measures = "".join(
        "<Measure><voice>%s</voice></Measure>" % xml for xml in measure_xmls
    )
    mscz_path = tmp_path / name
    with zipfile.ZipFile(str(mscz_path), "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name[:-5] + ".mscx", _MSCX_MULTI_MEASURE % measures)
    return mscz_path


def _harmony_symbols(mscz_path) -> list[tuple[int, str]]:
    """Each injected <Harmony> as (measure, text), reconstructed from root tpc."""
    with zipfile.ZipFile(str(mscz_path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    result = []
    measure_num = 0
    for measure in [c for c in root.find(".//Score") if c.tag == "Staff"][0]:
        if measure.tag != "Measure":
            continue
        measure_num += 1
        for harmony_el in measure.iter("Harmony"):
            info = harmony_el.find("harmonyInfo")
            root_el = info.find("root")
            letter = pitch_from_tpc(int(root_el.text), 60).name.replace("-", "b")
            name_el = info.find("name")
            ext = name_el.text if name_el is not None else ""
            result.append((measure_num, letter + ext))
    return result


def _harmony_offsets(mscz_path) -> dict[int, list[Fraction]]:
    """Each injected <Harmony>'s measure offset, from a document-order cursor walk."""
    with zipfile.ZipFile(str(mscz_path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    staff = next(c for c in root.find(".//Score") if c.tag == "Staff")
    offsets: dict[int, list[Fraction]] = {}
    measure_num = 0
    for measure in [c for c in staff if c.tag == "Measure"]:
        measure_num += 1
        voice = next((c for c in measure if c.tag == "voice"), measure)
        cursor = Fraction(0)
        tuplets: list[Fraction] = []
        for child in voice:
            if child.tag == "Tuplet":
                tuplets.append(mscz_inject._tuplet_ratio_frac(child))
            elif child.tag == "endTuplet":
                if tuplets:
                    tuplets.pop()
            elif child.tag == "location":
                cursor = mscz_inject._location_quarters(child, 480)
            elif child.tag in ("Chord", "Rest"):
                ratio = Fraction(1)
                for tuplet in tuplets:
                    ratio *= tuplet
                cursor += mscz_inject._dur_quarters_frac(child, ratio)
            elif child.tag == "Harmony":
                offsets.setdefault(measure_num, []).append(cursor)
    return offsets


def _staff_texts(mscz_path) -> list[str]:
    with zipfile.ZipFile(str(mscz_path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    return [
        "".join(st.find("text").itertext()).strip()
        for st in root.iter("StaffText")
    ]


def _music21_chord_symbols(score) -> list[tuple[int, str]]:
    result = []
    for m in score.parts[0].getElementsByClass(stream.Measure):
        for cs in m.getElementsByClass(harmony.ChordSymbol):
            result.append((m.number, cs.figure))
    return result


def _whole_note_chord(pitches: list[int]) -> str:
    notes = "".join(_note(p) for p in pitches)
    return "<Chord>%s<durationType>whole</durationType></Chord>" % notes


def test_guided_injects_harmony_and_staff_text(tmp_path):
    """Guided .mscz writes <Harmony> and <StaffText> elements (#24)."""
    src = _build_multi_mscz(tmp_path, [
        _whole_note_chord([60, 64, 67]),
        _whole_note_chord([55, 59, 62]),
    ])
    out = tmp_path / "guided.mscz"

    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "offset": 0.0, "name": "C"},
        {"measure": 2, "beat": 1.0, "offset": 0.0, "name": "G7"},
    ]}
    difficulty_info = {"section_scores": [
        {"start_measure": 1, "end_measure": 4, "score": 5.0},
    ]}

    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided",
        chord_info=chord_info, difficulty_info=difficulty_info,
    )

    assert _harmony_symbols(out) == [(1, "C"), (2, "G7")]
    assert _staff_texts(out) == ["!! Hard"]


def test_chord_symbols_match_music21_path(tmp_path):
    """A guided .mscz carries the same chord-symbol texts/measures as music21."""
    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "offset": 0.0, "name": "C"},
        {"measure": 2, "beat": 1.0, "offset": 0.0, "name": "Am"},
        {"measure": 3, "beat": 1.0, "offset": 0.0, "name": "G7"},
    ]}

    src = _build_multi_mscz(tmp_path, [
        _whole_note_chord([60, 64, 67]),
        _whole_note_chord([57, 60, 64]),
        _whole_note_chord([55, 59, 62, 65]),
    ])
    out = tmp_path / "parity.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided", chord_info=chord_info,
    )

    score = stream.Score()
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))
    for number, pitches in enumerate(
        ([["C4", "E4", "G4"], ["A4", "C5", "E5"], ["G3", "B3", "D4", "F4"]]),
        start=1,
    ):
        m = stream.Measure(number=number)
        m.append(m21chord.Chord(pitches, quarterLength=4.0))
        part.append(m)
    score.insert(0, part)
    annotate._inject_guided_chord_symbols(score, chord_info)

    assert _harmony_symbols(out) == _music21_chord_symbols(score)
    assert [text for _, text in _harmony_symbols(out)] == ["C", "Am", "G7"]


def test_six_eight_chord_symbol_places_at_offset(tmp_path):
    """A 6/8 beat-2 change lands at offset 1.5 on both paths (#24)."""
    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "offset": 0.0, "name": "C"},
        {"measure": 2, "beat": 2.0, "offset": 1.5, "name": "G"},
    ]}

    # Measure 1: full C chord; measure 2: dotted-quarter rest + beat-2 G chord.
    src = _build_multi_mscz(tmp_path, [
        _whole_note_chord([60, 64, 67]),
        '<Rest><dots>1</dots><durationType>quarter</durationType></Rest>'
        '<Chord><durationType>quarter</durationType><dots>1</dots>'
        + "".join(_note(p) for p in [55, 59, 62]) + "</Chord>",
    ])
    out = tmp_path / "six_eight.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided", chord_info=chord_info,
    )

    assert float(_harmony_offsets(out)[2][0]) == 1.5

    score = stream.Score()
    part = stream.Part()
    part.append(meter.TimeSignature("6/8"))
    m1 = stream.Measure(number=1)
    m1.append(m21chord.Chord(["C4", "E4", "G4"], quarterLength=3.0))
    part.append(m1)
    m2 = stream.Measure(number=2)
    m2.append(note.Rest(quarterLength=1.5))
    m2.append(m21chord.Chord(["G3", "B3", "D4"], quarterLength=1.5))
    part.append(m2)
    score.insert(0, part)
    annotate._inject_guided_chord_symbols(score, chord_info)

    m21_offsets = {}
    for m in score.parts[0].getElementsByClass(stream.Measure):
        for cs in m.getElementsByClass(harmony.ChordSymbol):
            m21_offsets[m.number] = float(cs.getOffsetBySite(m))
    assert m21_offsets[2] == 1.5
