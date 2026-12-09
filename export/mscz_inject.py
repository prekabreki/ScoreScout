"""Inject lyric annotations directly into .mscz files.

Preserves MuseScore's original layout by modifying the XML inside the
.mscz ZIP archive rather than round-tripping through music21.

Flow:
  1. The caller passes the score's key and chord analysis alongside the .mscz.
  2. This module unzips the .mscz and walks the XML, building the shared
     ``PartEvent`` stream: it spells each MuseScore note from its ``<tpc>``
     (or the key signature when absent) and tracks (measure, beat) through
     tuplets and grace notes.
  3. ``export.labeling`` selects the notes the profile wants and computes the
     label text, and this module writes them back as <Lyrics> elements.
  4. The modified .mscz is re-zipped and rendered via MuseScore CLI.

Only the XML reader/writer lives here; both label spelling and the "which
notes to label" policy are the shared core, so this path agrees with the
music21 path in ``export.annotate``.
"""

import logging
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from fractions import Fraction
from pathlib import Path

from export.labeling import (
    PartEvent,
    label_for,
    merge_same_onset_labels,
    pitch_from_tpc,
    select_chord_symbols,
    select_difficulty_markers,
    select_labels,
    spell_midi,
)
from export.profiles import AnnotationProfile, get_profile

log = logging.getLogger(__name__)

# MuseScore duration names → quarter-note lengths
_DUR_MAP = {
    "maxima": 32.0, "long": 16.0, "breve": 8.0,
    "whole": 4.0, "half": 2.0, "quarter": 1.0,
    "eighth": 0.5, "16th": 0.25, "32nd": 0.125,
    "64th": 0.0625, "128th": 0.03125,
}

# MuseScore marks a grace chord with one of these child tags; it sounds with
# zero metrical duration, so it must not advance the running beat counter.
_GRACE_TAGS = frozenset({
    "acciaccatura", "appoggiatura",
    "grace4", "grace16", "grace32",
    "grace8after", "grace16after", "grace32after",
})


def _is_grace_chord(chord_el: ET.Element) -> bool:
    """True if the chord carries a MuseScore grace-note marker."""
    return any(child.tag in _GRACE_TAGS for child in chord_el)


def _tuplet_ratio(tuplet_el: ET.Element) -> float:
    """Duration multiplier for notes inside a <Tuplet> element.

    MuseScore writes the tuplet's ``actualNotes`` (how many are played) and
    ``normalNotes`` (how many the written value would normally be) as child
    elements. A note inside a 3:2 triplet therefore lasts
    ``normalNotes / actualNotes`` of its written duration. Returns 1.0 when
    the ratio is absent or unusable.
    """
    actual_el = tuplet_el.find("actualNotes")
    normal_el = tuplet_el.find("normalNotes")
    if actual_el is None or normal_el is None:
        return 1.0
    try:
        actual = float(actual_el.text)
        normal = float(normal_el.text)
    except (TypeError, ValueError):
        return 1.0
    if actual <= 0 or normal <= 0:
        return 1.0
    return normal / actual


def _dur_quarters(chord_el: ET.Element, tuplet_ratio: float = 1.0) -> float:
    """Calculate duration in quarter-note units from a Chord/Rest element.

    Accounts for durationType + dots, scales by the enclosing tuplet ratio
    (``tuplet_ratio``, from ``_tuplet_ratio``), and returns 0.0 for grace
    notes, which carry no metrical duration. This keeps the running beat
    counter in ``_collect_events`` aligned with music21 so (measure, beat)-keyed
    chord-name lookups land on the right notes. The music21 export path
    (export/annotate.py) is unaffected.
    """
    if _is_grace_chord(chord_el):
        return 0.0
    dur_type = chord_el.find("durationType")
    if dur_type is None:
        return 1.0 * tuplet_ratio
    base = _DUR_MAP.get(dur_type.text, 1.0)
    dots_el = chord_el.find("dots")
    dots = int(dots_el.text) if dots_el is not None else 0
    total = base
    add = base
    for _ in range(dots):
        add /= 2
        total += add
    return total * tuplet_ratio


def _tuplet_ratio_frac(tuplet_el: ET.Element) -> Fraction:
    """Exact :class:`Fraction` twin of :func:`_tuplet_ratio`.

    A float ratio cannot represent 2/3, so the running onset cursor in
    ``_collect_events`` would drift after a triplet and fail to match a
    same-onset note in another voice. This keeps the ratio exact.
    """
    actual_el = tuplet_el.find("actualNotes")
    normal_el = tuplet_el.find("normalNotes")
    if actual_el is None or normal_el is None:
        return Fraction(1)
    try:
        actual = int(actual_el.text)
        normal = int(normal_el.text)
    except (TypeError, ValueError):
        return Fraction(1)
    if actual <= 0 or normal <= 0:
        return Fraction(1)
    return Fraction(normal, actual)


def _dur_quarters_frac(chord_el: ET.Element, tuplet_ratio: Fraction = Fraction(1)) -> Fraction:
    """Exact :class:`Fraction` twin of :func:`_dur_quarters` for onset tracking.

    Duration types and dots are dyadic so they are exact, and the tuplet ratio
    is a rational number, so an onset accumulated from these never drifts.
    """
    if _is_grace_chord(chord_el):
        return Fraction(0)
    dur_type = chord_el.find("durationType")
    if dur_type is None:
        return Fraction(1) * tuplet_ratio
    base = Fraction(_DUR_MAP.get(dur_type.text, 1.0))
    dots_el = chord_el.find("dots")
    dots = int(dots_el.text) if dots_el is not None else 0
    total = base
    add = base
    for _ in range(dots):
        add /= 2
        total += add
    return total * tuplet_ratio


def _location_quarters(location_el: ET.Element, division: int) -> Fraction:
    """Quarter-note cursor offset set by a MuseScore ``<location>`` element.

    MuseScore writes the position two ways that agree: ``<fractions>a/b</fractions>``
    as a fraction of a whole note (4 quarter notes), and ``<time>t</time>`` in
    ticks (``division`` ticks per quarter note). ``<fractions>`` is preferred
    because it needs no division; ``<time>`` is the fallback.
    """
    frac_el = location_el.find("fractions")
    if frac_el is not None and frac_el.text:
        try:
            return Fraction(frac_el.text.strip()) * 4
        except (ValueError, ZeroDivisionError):
            pass
    time_el = location_el.find("time")
    if time_el is not None and time_el.text and division:
        try:
            return Fraction(int(time_el.text.strip()), int(division))
        except (ValueError, ZeroDivisionError):
            pass
    return Fraction(0)


def _score_division(score_el: ET.Element) -> int:
    """Ticks per quarter note from the score's ``<Division>`` (default 480)."""
    div_el = score_el.find("Division")
    if div_el is not None and div_el.text:
        try:
            return int(div_el.text)
        except ValueError:
            pass
    return 480


def inject_mscz(
    mscz_path: str,
    output_path: str,
    profile_name: str = "full",
    octaves: bool = False,
    chord_info: dict | None = None,
    key_info: dict | None = None,
    note_names: str = "english",
    difficulty_info: dict | None = None,
) -> str:
    """Inject annotations into a .mscz file.

    Args:
        mscz_path: Path to the original .mscz file.
        output_path: Where to write the modified .mscz.
        profile_name: 'full', 'guided', or 'clean'.
        octaves: Include octave numbers in labels.
        chord_info: Chord analysis dict for chord name lookup.
        key_info: Key analysis dict; its signed sharps/flats count spells
            MuseScore MIDI ints the same way the music21 path spells notes.
        note_names: 'english' or 'icelandic' note-name spelling.
        difficulty_info: Difficulty analysis dict; its per-window scores place
            ``<StaffText>`` markers on the guided profile.

    Returns:
        Path to the output .mscz file.
    """
    if profile_name == "clean":
        # Clean = no annotations, just copy
        shutil.copy2(mscz_path, output_path)
        return output_path

    work_dir = tempfile.mkdtemp(prefix="mscz_inject_")
    try:
        # Extract
        with zipfile.ZipFile(mscz_path, "r") as z:
            z.extractall(work_dir)

        # Find the .mscx file
        mscx_name = None
        for name in os.listdir(work_dir):
            if name.endswith(".mscx"):
                mscx_name = name
                break
        if mscx_name is None:
            # Check subdirectories
            for dirpath, _, filenames in os.walk(work_dir):
                for fname in filenames:
                    if fname.endswith(".mscx"):
                        mscx_name = os.path.relpath(os.path.join(dirpath, fname), work_dir)
                        break
                if mscx_name:
                    break

        if mscx_name is None:
            raise RuntimeError("No .mscx file found inside %s" % mscz_path)

        mscx_path = os.path.join(work_dir, mscx_name)
        tree = ET.parse(mscx_path)
        root = tree.getroot()

        # Find the Score element containing content staves
        score_el = root.find(".//Score")
        if score_el is None:
            raise RuntimeError("No <Score> element in .mscx")

        content_staves = [c for c in score_el if c.tag == "Staff"]
        if not content_staves:
            raise RuntimeError("No content <Staff> elements in Score")

        key_sharps = key_info.get("sharps_flats_count", 0) if key_info else 0
        division = _score_division(score_el)
        profile = get_profile(profile_name)
        total_injected = _inject_labels(
            content_staves, profile, key_sharps, chord_info, octaves, division,
            note_names,
        )

        if profile.chord_symbols and chord_info:
            _inject_guided_chord_symbols(content_staves, chord_info, division)
        if profile.difficulty_markers and difficulty_info:
            _inject_difficulty_markers(content_staves, difficulty_info)

        log.info("Injected %d lyric labels into %s", total_injected, Path(mscz_path).name)

        # Write modified XML
        tree.write(mscx_path, xml_declaration=True, encoding="UTF-8")

        # Re-zip
        with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as z:
            for dirpath, _, filenames in os.walk(work_dir):
                for fname in filenames:
                    filepath = os.path.join(dirpath, fname)
                    arcname = os.path.relpath(filepath, work_dir)
                    z.write(filepath, arcname)

        log.info("Modified .mscz written: %s (%.1f KB)",
                 output_path, Path(output_path).stat().st_size / 1024)
        return output_path

    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _chord_pitches(chord_el: ET.Element, key_sharps: int) -> list:
    """Spell a ``<Chord>``'s notes from their ``<tpc>``, falling back to the key.

    MuseScore writes each note's exact spelling as a ``<tpc>`` child of
    ``<Note>``; using it keeps the .mscz path's enharmonics identical to the
    music21 path, which reads spelled notes out of the source. Older files with
    no ``<tpc>`` fall back to key-signature spelling via :func:`spell_midi`.
    """
    spelled = []
    for note_el in chord_el.findall("Note"):
        pitch_el = note_el.find("pitch")
        if pitch_el is None or not pitch_el.text:
            continue
        midi = int(pitch_el.text)
        tpc_el = note_el.find("tpc")
        tpc = None
        if tpc_el is not None and tpc_el.text:
            try:
                tpc = int(tpc_el.text)
            except ValueError:
                tpc = None
        spelled.append(
            pitch_from_tpc(tpc, midi) if tpc is not None
            else spell_midi(midi, key_sharps)
        )
    spelled.sort(key=lambda p: p.midi)
    return spelled


def _collect_events(
    content_staves: list[ET.Element],
    key_sharps: int,
    division: int = 480,
) -> list[list[PartEvent]]:
    """Flatten each staff's XML into the shared :class:`PartEvent` stream.

    This is the only piece of the .mscz path that knows the XML shape: it walks
    measures/voices in document order, advances a beat cursor through tuplets,
    ``<location>`` cursor jumps and grace notes, and converts each ``<pitch>``
    MIDI int to a key-spelled music21 ``Pitch``. Selection and label text are
    then the shared core.
    """
    parts: list[list[PartEvent]] = []

    # One staff becomes one part. The guided policy's per-part rules (first
    # note, first accidental, rest re-entry, next-note leap) then run per staff
    # exactly as they run per music21 Part on the other path.
    for staff in content_staves:
        events: list[PartEvent] = []
        measures = [c for c in staff if c.tag == "Measure"]
        measure_num = 0

        for measure in measures:
            measure_num += 1

            # Collect voice containers. Some .mscx files wrap notes in
            # <voice> elements, others put Chord/Rest directly in <Measure>.
            voices: list[ET.Element] = []
            has_voice_tags = any(c.tag == "voice" for c in measure)
            if has_voice_tags:
                voices = [c for c in measure if c.tag == "voice"]
            else:
                # Treat the measure itself as a single voice
                voices = [measure]

            for voice_index, voice in enumerate(voices):
                # Exact quarter-note cursor within the measure (0-indexed). The
                # float ``beat`` on each event is derived from this so same-onset
                # notes merge exactly rather than through accumulated floats.
                onset = Fraction(0)
                # Nested tuplets are written as <Tuplet> ... <Tuplet> ... and
                # closed innermost-first with <endTuplet/>; the stack multiplies
                # their ratios together.
                tuplet_stack: list[Fraction] = []

                for elem in voice:
                    if elem.tag == "Tuplet":
                        tuplet_stack.append(_tuplet_ratio_frac(elem))
                        continue
                    if elem.tag == "endTuplet":
                        if tuplet_stack:
                            tuplet_stack.pop()
                        continue
                    if elem.tag == "location":
                        # A <location> jumps the cursor to an absolute measure
                        # position, so a voice can enter mid-measure (e.g. on
                        # beat 3 with <fractions>1/2</fractions>).
                        onset = _location_quarters(elem, division)
                        continue

                    ratio = Fraction(1)
                    for tuplet in tuplet_stack:
                        ratio *= tuplet

                    if elem.tag == "Chord":
                        pitches = _chord_pitches(elem, key_sharps)
                        dur = _dur_quarters_frac(elem, ratio)
                        events.append(PartEvent(
                            pitches, measure_num, float(onset) + 1.0,
                            float(dur), target=elem, voice=voice_index,
                            onset=onset,
                        ))
                        onset += dur

                    elif elem.tag == "Rest":
                        dur = _dur_quarters_frac(elem, ratio)
                        events.append(PartEvent(
                            [], measure_num, float(onset) + 1.0,
                            float(dur), is_rest=True, voice=voice_index,
                            onset=onset,
                        ))
                        onset += dur

        parts.append(events)

    return parts


def _free_verse_number(chord: ET.Element) -> int:
    """Return the first lyric verse unused by ``chord`` (0-based).

    MuseScore verse numbers are 0-based; a ``<Lyrics>`` without a ``<no>``
    child means verse 0.
    """
    used = set()
    for lyrics in chord.findall("Lyrics"):
        no_el = lyrics.find("no")
        try:
            used.add(int(no_el.text) if no_el is not None and no_el.text else 0)
        except (TypeError, ValueError):
            used.add(0)

    verse = 0
    while verse in used:
        verse += 1
    return verse


def _inject_labels(
    content_staves: list[ET.Element],
    profile: AnnotationProfile,
    key_sharps: int,
    chord_info: dict | None,
    octaves: bool,
    division: int = 480,
    note_names: str = "english",
) -> int:
    """Label the selected notes/chords through the shared core, writing lyrics."""
    parts = _collect_events(content_staves, key_sharps, division)
    selected = select_labels(parts, profile, key_sharps=key_sharps)

    def label_for_event(ev):
        return label_for(
            ev.pitches, chord_info, ev.measure, ev.beat, octaves, note_names,
        )

    count = 0
    for target, label in merge_same_onset_labels(parts, selected, label_for_event):
        lyrics = ET.Element("Lyrics")
        verse = _free_verse_number(target)
        if verse > 0:
            no_el = ET.SubElement(lyrics, "no")
            no_el.text = str(verse)
        text_el = ET.SubElement(lyrics, "text")
        text_el.text = label

        children = list(target)
        note_idx = next(
            (i for i, c in enumerate(children) if c.tag == "Note"),
            len(children),
        )
        target.insert(note_idx, lyrics)
        count += 1

    return count


# ---------------------------------------------------------------------------
# Guided chord symbols and difficulty markers (XML writers)
# ---------------------------------------------------------------------------
#
# The selection policy (which chords, which measures) lives in
# ``export.labeling.select_chord_symbols`` / ``select_difficulty_markers`` and
# is shared with the music21 path. What lives here is only the output adapter:
# it turns a selected chord symbol into a MuseScore ``<Harmony>`` element and a
# selected difficulty window into a ``<StaffText>`` element, and places each at
# the same offset the music21 writer uses.

# Line-of-fifths offset per natural letter (C at 14), for spelling MuseScore's
# ``<root>``/``<bass>`` tpc from a chord-symbol root letter.
_LETTER_FIFTHS = {"C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F": -1}

# music21 chord-symbol extensions that MuseScore spells differently. Everything
# else ("m", "7", "maj7", "m7", "dim", "6", "m6", "9", "11", "13", "sus2",
# ...) is spelled identically by both.
_EXTENSION_MAP = {
    "o": "dim",
    "o7": "dim7",
    "ø": "m7b5",
    "ø7": "m7b5",
    "+": "aug",
    "sus": "sus4",
}

_CHORD_ROOT_RE = re.compile(r"^([A-G])([#b]{0,2})(.*)$")


def _staff_measures(staff: ET.Element) -> list[ET.Element]:
    """The ``<Measure>`` children of a staff, in document order."""
    return [c for c in staff if c.tag == "Measure"]


def _voice_of(measure: ET.Element) -> ET.Element:
    """The voice container measure-level annotations are written into.

    Some .mscx files wrap notes in ``<voice>`` elements, others place
    ``<Chord>``/``<Rest>`` directly under ``<Measure>``; annotations go into
    the first voice when present, else the measure itself.
    """
    for child in measure:
        if child.tag == "voice":
            return child
    return measure


def _location_element(fraction: Fraction) -> ET.Element:
    """A relative ``<location>`` element for an off-grid cursor jump.

    ``fraction`` is the delta in whole-note units (1 whole note == 4 quarter
    lengths), matching how MuseScore serializes a chord symbol that does not
    line up with a note boundary.
    """
    loc = ET.Element("location")
    frac = ET.SubElement(loc, "fractions")
    frac.text = "%d/%d" % (fraction.numerator, fraction.denominator)
    return loc


def _insert_at_offset(
    voice: ET.Element, offset, element: ET.Element, division: int = 480,
) -> None:
    """Insert ``element`` into ``voice`` at ``offset`` quarter lengths.

    Walks the voice with the same cursor as :func:`_collect_events` (tuplets
    scale duration, ``<location>`` jumps the cursor) and inserts the element in
    document order, which is what determines an element's tick in MuseScore's
    serialization. When the offset falls inside a sounding element, a pair of
    relative ``<location>`` elements places it there — the same layout MuseScore
    itself writes for off-grid chord symbols.
    """
    target = Fraction(offset)
    cursor = Fraction(0)
    tuplets: list[Fraction] = []

    def duration_of(elem: ET.Element) -> Fraction:
        ratio = Fraction(1)
        for tuplet in tuplets:
            ratio *= tuplet
        return _dur_quarters_frac(elem, ratio)

    for i, child in enumerate(list(voice)):
        if child.tag == "Tuplet":
            tuplets.append(_tuplet_ratio_frac(child))
            continue
        if child.tag == "endTuplet":
            if tuplets:
                tuplets.pop()
            continue
        if child.tag == "location":
            cursor = _location_quarters(child, division)
            continue
        if child.tag in ("Chord", "Rest"):
            start = cursor
            end = start + duration_of(child)
            if target <= start:
                voice.insert(i, element)
                return
            if start < target < end:
                before = target - end
                voice.insert(i + 1, _location_element(Fraction(before, 4)))
                voice.insert(i + 2, element)
                voice.insert(i + 3, _location_element(Fraction(-before, 4)))
                return
            cursor = end

    voice.append(element)


def _harmony_element(name: str) -> ET.Element | None:
    """Build a ``<Harmony>`` element for a simplified chord-symbol string.

    Returns ``None`` when ``name`` is not a plain root+extension chord symbol
    (e.g. a roman-numeral figure), mirroring the music21 writer, which skips
    symbols ``harmony.ChordSymbol`` cannot parse.
    """
    if not name:
        return None
    match = _CHORD_ROOT_RE.match(name)
    if not match:
        return None
    letter, accidental, extension = match.group(1), match.group(2), match.group(3)

    alter = 0
    if accidental:
        alter = len(accidental) if accidental[0] == "#" else -len(accidental)
    tpc = 14 + _LETTER_FIFTHS[letter] + 7 * alter

    harmony_el = ET.Element("Harmony")
    info = ET.SubElement(harmony_el, "harmonyInfo")
    mapped = _EXTENSION_MAP.get(extension, extension)
    if mapped:
        name_el = ET.SubElement(info, "name")
        name_el.text = mapped
    root_el = ET.SubElement(info, "root")
    root_el.text = str(tpc)
    return harmony_el


def _staff_text_element(label: str) -> ET.Element:
    """A ``<StaffText>`` marker, bold at size 9 like the music21 path."""
    staff_text = ET.Element("StaffText")
    text = ET.SubElement(staff_text, "text")
    font = ET.SubElement(text, "font")
    font.set("size", "9")
    bold = ET.SubElement(text, "b")
    bold.text = label
    return staff_text


def _inject_guided_chord_symbols(
    content_staves: list[ET.Element], chord_info: dict, division: int = 480,
) -> int:
    """Write selected chord symbols as ``<Harmony>`` elements on the top staff."""
    selected = select_chord_symbols(chord_info)
    if not selected or not content_staves:
        return 0

    measures = _staff_measures(content_staves[0])
    count = 0
    for entry in selected:
        harmony_el = _harmony_element(entry["name"])
        if harmony_el is None:
            continue
        idx = entry["measure"] - 1
        if idx < 0 or idx >= len(measures):
            continue
        _insert_at_offset(
            _voice_of(measures[idx]), entry["offset"], harmony_el, division,
        )
        count += 1

    log.debug("Injected %d chord symbols", count)
    return count


def _inject_difficulty_markers(
    content_staves: list[ET.Element], difficulty_info: dict, division: int = 480,
) -> int:
    """Write selected difficulty windows as ``<StaffText>`` on the top staff."""
    markers = select_difficulty_markers(difficulty_info)
    if not markers or not content_staves:
        return 0

    measures = _staff_measures(content_staves[0])
    count = 0
    for marker in markers:
        idx = marker["measure"] - 1
        if idx < 0 or idx >= len(measures):
            continue
        _insert_at_offset(
            _voice_of(measures[idx]), 0, _staff_text_element(marker["label"]),
            division,
        )
        count += 1

    log.debug("Placed %d difficulty markers", count)
    return count
