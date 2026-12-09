"""Tests for direct .mscz annotation injection (export/mscz_inject.py).

Fixtures are tiny .mscz archives built from hand-written MuseScore XML, so
these run without MuseScore installed. They pin the beat counter that drives
(measure, beat)-keyed chord-name lookups: a tuplet and a grace note must not
drift the running beat. The guided chord-symbol and difficulty-marker writers
are pinned against the music21 path (same selection, same measures).
"""

import xml.etree.ElementTree as ET
import zipfile

from music21 import chord, expressions, harmony, meter, note, stream

from export import annotate, labeling, mscz_inject
from export.profiles import get_profile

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

# Same header, but the placeholder is a sequence of complete <Measure> blocks.
_MSCX_MEASURES_TEMPLATE = (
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

_DUR_QUARTERS = {"whole": 4.0, "half": 2.0, "quarter": 1.0, "eighth": 0.5, "16th": 0.25}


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
# Guided chord symbols / difficulty markers (#24)
# ---------------------------------------------------------------------------

def _build_mscx_from_measures(spec) -> str:
    """Build multi-measure .mscx XML from ``[[(duration_type, midis), ...]]``."""
    measures = []
    for items in spec:
        voice = "".join(
            "<Chord><durationType>%s</durationType>%s</Chord>" % (
                duration_type,
                "".join("<Note><pitch>%d</pitch></Note>" % m for m in midis),
            )
            for duration_type, midis in items
        )
        measures.append("<Measure><voice>%s</voice></Measure>" % voice)
    return _MSCX_MEASURES_TEMPLATE % "".join(measures)


def _build_score_from_measures(spec):
    """Build the music21 twin of ``spec`` (see _build_mscx_from_measures)."""
    part = stream.Part()
    part.append(meter.TimeSignature("4/4"))
    for number, items in enumerate(spec, start=1):
        measure = stream.Measure(number=number)
        for duration_type, midis in items:
            names = [labeling.spell_midi(m).nameWithOctave for m in midis]
            ql = _DUR_QUARTERS[duration_type]
            if len(names) == 1:
                measure.append(note.Note(names[0], quarterLength=ql))
            else:
                measure.append(chord.Chord(names, quarterLength=ql))
        part.append(measure)
    score = stream.Score()
    score.insert(0, part)
    return score


def _harmony_text(harmony_el) -> str:
    """Reconstruct MuseScore's displayed chord-symbol text from harmonyInfo."""
    info = harmony_el.find("harmonyInfo")
    root = int(info.find("root").text)
    name_el = info.find("name")
    suffix = name_el.text if name_el is not None and name_el.text else ""
    return labeling.pitch_from_tpc(root, 60).name.replace("-", "b") + suffix


def _mscz_chord_symbols(path) -> list[tuple[int, str]]:
    with zipfile.ZipFile(str(path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    staff = [c for c in root.find(".//Score") if c.tag == "Staff"][0]
    out = []
    for measure_num, measure in enumerate(
        (c for c in staff if c.tag == "Measure"), start=1
    ):
        for harm in measure.iter("Harmony"):
            out.append((measure_num, _harmony_text(harm)))
    return out


def _music21_chord_symbols(score) -> list[tuple[int, str]]:
    return [
        (h.measureNumber, h.figure)
        for h in score.recurse().getElementsByClass(harmony.ChordSymbol)
    ]


def _mscz_markers(path) -> list[tuple[int, str]]:
    with zipfile.ZipFile(str(path)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    staff = [c for c in root.find(".//Score") if c.tag == "Staff"][0]
    out = []
    for measure_num, measure in enumerate(
        (c for c in staff if c.tag == "Measure"), start=1
    ):
        for staff_text in measure.iter("StaffText"):
            bold = staff_text.find("text/b")
            out.append((measure_num, bold.text if bold is not None else None))
    return out


def _music21_markers(score) -> list[tuple[int, str]]:
    return [
        (te.measureNumber, te.content)
        for te in score.recurse().getElementsByClass(expressions.TextExpression)
    ]


def _four_quarter_measures() -> list:
    """Four 4/4 measures of plain quarter chords."""
    return [[("quarter", [60, 64, 67])] * 4 for _ in range(4)]


def test_guided_chord_symbols_match_music21_path(tmp_path):
    """A guided .mscz export writes the same symbols at the same measures."""
    chord_info = {"chord_progression_full": [
        {"measure": 1, "beat": 1.0, "name": "C"},
        {"measure": 1, "beat": 3.0, "name": "G"},   # second chord, same measure
        {"measure": 2, "beat": 1.0, "name": "C"},   # unchanged since measure 1
        {"measure": 2, "beat": 2.0, "name": "Am"},
        {"measure": 3, "beat": 1.0, "name": "F"},
        {"measure": 4, "beat": 1.0, "name": "G7"},
    ]}

    src = tmp_path / "chords.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("chords.mscx", _build_mscx_from_measures(_four_quarter_measures()))
    out = tmp_path / "chords_out.mscz"
    mscz_inject.inject_mscz(str(src), str(out), profile_name="guided", chord_info=chord_info)

    annotated = annotate.annotate_score(
        _build_score_from_measures(_four_quarter_measures()),
        get_profile("guided"), chord_info=chord_info,
    )

    mscz_symbols = _mscz_chord_symbols(out)
    assert mscz_symbols == _music21_chord_symbols(annotated)
    assert mscz_symbols == [(1, "C"), (2, "Am"), (3, "F"), (4, "G7")]


def test_guided_chord_symbol_lands_on_requested_beat(tmp_path):
    """A mid-measure symbol precedes the chord at that beat (XML order matters)."""
    spec = [[("quarter", [60]), ("quarter", [64]), ("quarter", [67]), ("quarter", [69])]]
    src = tmp_path / "beat.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("beat.mscx", _build_mscx_from_measures(spec))
    out = tmp_path / "beat_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out), profile_name="guided",
        chord_info={"chord_progression_full": [
            {"measure": 1, "beat": 3.0, "name": "G7"},
        ]},
    )

    with zipfile.ZipFile(str(out)) as z:
        name = next(n for n in z.namelist() if n.endswith(".mscx"))
        root = ET.fromstring(z.read(name))
    voice = [c for c in root.find(".//Score") if c.tag == "Staff"][0].find("Measure").find("voice")

    harmony_index = next(i for i, c in enumerate(voice) if c.tag == "Harmony")
    chords_before = sum(1 for c in voice[:harmony_index] if c.tag == "Chord")
    assert chords_before == 2  # beat 3 = after the first two quarter notes


def _dense_wide_measures() -> list:
    """Two measures of 14 sixteenths; the first note is a two-octave chord."""
    measure = [("16th", [60, 84])] + [("16th", [60 + i % 12]) for i in range(13)]
    return [measure, measure]


def test_guided_difficulty_markers_match_music21_path(tmp_path):
    """A guided .mscz export writes difficulty markers at the music21 measures."""
    difficulty_info = {"overall_difficulty": 7}

    src = tmp_path / "markers.mscz"
    with zipfile.ZipFile(str(src), "w") as z:
        z.writestr("markers.mscx", _build_mscx_from_measures(_dense_wide_measures()))
    out = tmp_path / "markers_out.mscz"
    mscz_inject.inject_mscz(
        str(src), str(out),
        profile_name="guided", difficulty_info=difficulty_info,
    )

    annotated = annotate.annotate_score(
        _build_score_from_measures(_dense_wide_measures()),
        get_profile("guided"), difficulty_info=difficulty_info,
    )

    mscz_markers = _mscz_markers(out)
    assert mscz_markers == _music21_markers(annotated)
    assert mscz_markers == [(1, "!! Hard")]
