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

# MuseScore "tonal pitch class" (line of fifths, C=14) for each natural letter.
# A sharp adds 7, a flat subtracts 7, matching MuseScore's <Harmony> roots.
_CHORD_ROOT_TPC = {"C": 14, "D": 16, "E": 18, "F": 13, "G": 15, "A": 17, "B": 19}

# A simplified chord symbol as produced by labeling._simplify_chord_name:
# a root letter with optional #/b accidentals, then the chord suffix.
_CHORD_SYMBOL_RE = re.compile(r"^([A-G])([#b]*)(.*)$")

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
    difficulty_info: dict | None = None,
) -> str:
    """Inject lyric annotations into a .mscz file.

    Args:
        mscz_path: Path to the original .mscz file.
        output_path: Where to write the modified .mscz.
        profile_name: 'full', 'guided', or 'clean'.
        octaves: Include octave numbers in labels.
        chord_info: Chord analysis dict for chord name lookup.
        key_info: Key analysis dict; its signed sharps/flats count spells
            MuseScore MIDI ints the same way the music21 path spells notes.
        difficulty_info: Difficulty analysis dict; when present, the guided
            profile also writes difficulty markers, matching the music21 path.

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
        )

        harmony_count = 0
        if profile.chord_symbols and chord_info:
            harmony_count = _inject_chord_symbols(content_staves, chord_info, division)
        marker_count = 0
        if profile.difficulty_markers and difficulty_info:
            marker_count = _inject_difficulty_markers(content_staves, division)

        log.info(
            "Injected %d lyric labels, %d chord symbols, %d difficulty markers into %s",
            total_injected, harmony_count, marker_count, Path(mscz_path).name,
        )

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
                            float(dur), is_rest=True, target=elem, voice=voice_index,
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
) -> int:
    """Label the selected notes/chords through the shared core, writing lyrics."""
    parts = _collect_events(content_staves, key_sharps, division)
    selected = select_labels(parts, profile, key_sharps=key_sharps)

    def label_for_event(ev):
        return label_for(ev.pitches, chord_info, ev.measure, ev.beat, octaves)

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
# Guided chord symbols / difficulty markers (same selection as music21 path)
# ---------------------------------------------------------------------------

def _measures_by_number(staff: ET.Element) -> dict[int, ET.Element]:
    """Map 1-based document-order measure numbers to their ``<Measure>``.

    Mirrors the counter in :func:`_collect_events`.
    """
    measures = [c for c in staff if c.tag == "Measure"]
    return {i + 1: measure for i, measure in enumerate(measures)}


def _voice_containers(measure: ET.Element) -> list[ET.Element]:
    """The measure's ``<voice>`` children, or the measure itself if none."""
    voices = [c for c in measure if c.tag == "voice"]
    return voices if voices else [measure]


def _child_parent_map(content_staves: list[ET.Element]) -> dict[int, ET.Element]:
    """Map ``id(child)`` to the voice/measure element that holds it."""
    parents: dict[int, ET.Element] = {}
    for staff in content_staves:
        for measure in staff.findall("Measure"):
            for voice in _voice_containers(measure):
                for child in list(voice):
                    parents[id(child)] = voice
    return parents


def _insert_before(parent: ET.Element, target: ET.Element, new_child: ET.Element) -> bool:
    """Insert ``new_child`` immediately before ``target`` in ``parent``."""
    for i, child in enumerate(list(parent)):
        if child is target:
            parent.insert(i, new_child)
            return True
    return False


def _harmony_from_symbol(symbol: str) -> ET.Element | None:
    """Build a MuseScore ``<Harmony>`` for a simplified chord symbol.

    MuseScore stores the root as a ``tpc`` plus an optional suffix ``<name>``
    (``C`` -> root 14; ``Am`` -> root 17, name ``m``); a plain ``<text>`` is
    ignored. Returns ``None`` when the symbol has no parseable root.
    """
    match = _CHORD_SYMBOL_RE.match(symbol)
    if not match:
        return None

    letter, accidental, suffix = match.groups()
    alter = accidental.count("#") - accidental.count("b")
    root_tpc = _CHORD_ROOT_TPC[letter] + 7 * alter

    harmony = ET.Element("Harmony")
    info = ET.SubElement(harmony, "harmonyInfo")
    if suffix:
        name_el = ET.SubElement(info, "name")
        name_el.text = suffix
    root_el = ET.SubElement(info, "root")
    root_el.text = str(root_tpc)
    return harmony


def _staff_text_from_label(label: str) -> ET.Element:
    """Build a MuseScore ``<StaffText>`` matching the music21 marker styling."""
    staff_text = ET.Element("StaffText")
    text_el = ET.SubElement(staff_text, "text")
    font_el = ET.SubElement(text_el, "font")
    font_el.set("size", "9")
    bold_el = ET.SubElement(text_el, "b")
    bold_el.text = label
    return staff_text


def _insert_before_first_note(container: ET.Element, new_child: ET.Element) -> bool:
    """Insert before the first ``<Chord>``/``<Rest>`` (after clefs/keys/times)."""
    for i, child in enumerate(list(container)):
        if child.tag in ("Chord", "Rest"):
            container.insert(i, new_child)
            return True
    return False


def _inject_chord_symbols(
    content_staves: list[ET.Element],
    chord_info: dict,
    division: int = 480,
) -> int:
    """Write the shared chord-symbol selection as ``<Harmony>`` elements."""
    selected = select_chord_symbols(chord_info)
    if not selected or not content_staves:
        return 0

    top_staff = content_staves[0]
    measures = _measures_by_number(top_staff)
    events = _collect_events([top_staff], 0, division)[0]
    parents = _child_parent_map([top_staff])

    count = 0
    for measure_num, beat, symbol in selected:
        measure = measures.get(measure_num)
        if measure is None:
            continue
        harmony = _harmony_from_symbol(symbol)
        if harmony is None:
            continue

        # The event at or immediately after the requested beat owns the segment
        # the symbol should precede. ``beat`` and ``PartEvent.beat`` are both
        # 1-based. Fall back to the measure's first voice.
        floor = beat - 1e-6
        chosen = min(
            (ev for ev in events if ev.measure == measure_num and ev.beat >= floor),
            key=lambda ev: ev.beat,
            default=None,
        )
        if chosen is not None and chosen.target is not None:
            parent = parents.get(id(chosen.target))
            if parent is not None and _insert_before(parent, chosen.target, harmony):
                count += 1
                continue
        _voice_containers(measure)[0].append(harmony)
        count += 1

    return count


def _inject_difficulty_markers(
    content_staves: list[ET.Element],
    division: int = 480,
) -> int:
    """Write the shared difficulty-marker selection as ``<StaffText>``."""
    if not content_staves:
        return 0

    top_staff = content_staves[0]
    parts = _collect_events([top_staff], 0, division)
    selected = select_difficulty_markers(parts)
    if not selected:
        return 0

    measures = _measures_by_number(top_staff)
    count = 0
    for measure_num, label in selected:
        measure = measures.get(measure_num)
        if measure is None:
            continue
        staff_text = _staff_text_from_label(label)
        voice = _voice_containers(measure)[0]
        if not _insert_before_first_note(voice, staff_text):
            voice.append(staff_text)
        count += 1

    return count
