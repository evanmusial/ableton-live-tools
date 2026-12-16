#!/usr/bin/env python3

"""
Export Ableton arrangement locators to practical interchange formats.

The parser streams gzip-compressed or plain ALS XML and preserves tempo points,
linear tempo ramps, time signatures, pre-roll positions, and user offsets. The
same normalized locator records feed text, table, chapter, cue, and MIDI outputs
so timing behavior remains consistent across formats.

A locator is a named point on Live's arrangement timeline. Ableton stores its
position in quarter-note beats; exporters need either elapsed seconds or MIDI
ticks, so understanding the timing conversion is the central maintenance task.
Input comes from saved files rather than a running copy of Live. Parsing reads
the source XML; writers export to the caller's chosen destinations.

Read the execution flow in this order:

1. ``main`` handles CLI errors, while ``parse_args`` and ``run`` choose paths,
   options, and output files.
2. ``parse_als_locator_data`` decompresses when necessary and feeds
   ``LocatorXMLCollector`` with XML start/end events.
3. ``extract_locator_data`` normalizes timing maps, computes immutable rows,
   sorts them, and derives intervals between neighboring locators.
4. The ``write_*`` functions reuse those rows for each requested format.
   Text exports use normalized/offset seconds; MIDI uses absolute beat positions.

The collector is also used by ``extract_project_manifest.py`` during its own
XML traversal. ``diff_als_semantic.py`` and ``audit_project.py`` use the richer
extraction result when they need locator/timing signatures. Keep raw collection
separate from export normalization: manifest counts deliberately include raw
pre-zero and duplicate events that export timing maps collapse.

All work is synchronous. Parser callbacks borrow their caller's path list;
writers own their file handles through context managers. Multiple outputs are
written in sequence rather than as one transaction, so an error in a later
writer can leave earlier outputs on disk.

See ``docs/Extract Locators.md`` for CLI and format documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International
"""

import argparse
import bisect
import csv
from dataclasses import dataclass, replace
import gzip
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import NamedTuple, Optional
import xml.parsers.expat as expat
import zlib


# File/report identities are emitted into exports. They are not inferred from
# argv[0], so temporary benchmark copies still identify the original tool.
SCRIPT_NAME = "extract_locators.py"
SCRIPT_VERSION = "2026.12.16-r2"
REPORT_TITLE = "Locator Extraction Results"
# Live coordinates are quarter-note beats, and BPM is quarter notes per minute.
# Missing timing automation uses 120 BPM and the packed 4/4 enum 201. Pointee IDs
# below identify the observed global tempo/meter envelope targets, not XML node
# IDs in general; unrelated envelopes use the same event tag names.
DEFAULT_BPM = 120.0
# Four-MiB byte reads amortize Expat input overhead without retaining a document
# tree. This is a batch size; the parser still accepts arbitrarily many chunks.
LOCATOR_XML_READ_CHUNK_SIZE = 4 * 1024 * 1024
TEMPO_AUTOMATION_POINTEE_ID = "8"
TIME_SIGNATURE_AUTOMATION_POINTEE_ID = "10"
DEFAULT_TIME_SIGNATURE_VALUE = 201
TIME_SIGNATURE_DENOMINATORS = (1, 2, 4, 8, 16)

# The XML start handler is called for every element in the uncompressed ALS
# document. Most tags are irrelevant to locator extraction, so this small allow
# list lets the handler skip deeper path checks unless the current tag can
# actually affect exported timing or labels.
LOCATOR_XML_INTERESTING_TAGS = frozenset(
    (
        "AutomationEnvelope",
        "PointeeId",
        "FloatEvent",
        "EnumEvent",
        "Manual",
        "Locator",
        "Name",
        "Time",
    )
)
LOCATOR_XML_INTERESTING_END_TAGS = frozenset(("AutomationEnvelope", "Locator"))

# Canonical column names are the API shared by argument parsing, text writers,
# and JSON serialization. Their sequence controls --all-columns output order;
# headers are display labels and aliases only affect user input spellings.
DEFAULT_TIME_HEADER = "Time"
DEFAULT_LABEL_HEADER = "Locator Name"
DEFAULT_TSV_COLUMNS = ("time", "label")
OPTIONAL_TSV_COLUMNS = (
    "tempo",
    "song_position",
    "time_signature",
    "absolute_seconds",
    "normalized_seconds",
    "absolute_beats",
    "bar_number",
    "time_signature_section_start",
    "duration_seconds",
    "next_locator",
    "since_previous_seconds",
    "locator_id",
    "track_number",
)
ALL_TSV_COLUMNS = (*DEFAULT_TSV_COLUMNS, *OPTIONAL_TSV_COLUMNS)
DEFAULT_METADATA_DECIMAL_PLACES = 3
# External import formats use fixed schemas independent of selected metadata
# columns. A locator is a point marker in Audition and REAPER even when its row
# also has an interval to the next locator.
AUDITION_MARKER_HEADERS = (
    "Name",
    "Start",
    "Duration",
    "Time Format",
    "Type",
    "Description",
)
AUDITION_ZERO_DURATION = "0:00.000"
AUDITION_TIME_FORMAT = "decimal"
AUDITION_MARKER_TYPE = "Cue"
REAPER_MARKER_HEADERS = ("#", "Name", "Start", "End", "Length")
# Each option names the same SMF writer with a DAW-specific track label. These
# are interchange presets, not native proprietary project-file generators.
DAW_MIDI_PRESETS = (
    ("logic_midi", "Logic Pro Marker Map"),
    ("pro_tools_midi", "Pro Tools Marker Map"),
    ("cubase_midi", "Cubase Marker Map"),
    ("nuendo_midi", "Nuendo Marker Map"),
)
# WebVTT requires an end even when the rendered media end is unknown. CUE uses
# 75 CD frames per second; MIDI uses 480 ticks per quarter note. These are three
# independent representations and must not share rounding/offset assumptions.
WEBVTT_FINAL_CUE_SECONDS = 1.0
CUE_FRAMES_PER_SECOND = 75
CUE_DEFAULT_AUDIO_SUFFIX = ".wav"
MIDI_TICKS_PER_QUARTER_NOTE = 480
# The writer emits a format-0 Standard MIDI file: one track, big-endian chunk
# headers, and MIDI meta-event type bytes. The metronome constants are payload
# defaults rather than a playback clock read from the ALS file.
MIDI_FORMAT_SINGLE_TRACK = 0
MIDI_TRACK_COUNT = 1
MIDI_MARKER_META_TYPE = 0x06
MIDI_TEMPO_META_TYPE = 0x51
MIDI_TIME_SIGNATURE_META_TYPE = 0x58
MIDI_TRACK_NAME_META_TYPE = 0x03
MIDI_END_OF_TRACK_META_TYPE = 0x2F
MIDI_DEFAULT_CLOCKS_PER_METRONOME_CLICK = 24
MIDI_DEFAULT_32ND_NOTES_PER_QUARTER_NOTE = 8

COLUMN_HEADERS = {
    "time": DEFAULT_TIME_HEADER,
    "label": DEFAULT_LABEL_HEADER,
    "tempo": "Tempo (BPM)",
    "song_position": "Song Position",
    "time_signature": "Time Signature",
    "absolute_seconds": "Absolute Seconds",
    "normalized_seconds": "Normalized Seconds",
    "absolute_beats": "Absolute Beats",
    "bar_number": "Bar Number",
    "time_signature_section_start": "Time Signature Section Start",
    "locator_id": "Locator ID",
    "track_number": "Track Number",
    "duration_seconds": "Duration (Seconds)",
    "next_locator": "Next Locator",
    "since_previous_seconds": "Since Previous (Seconds)",
}

# Aliases normalize CLI vocabulary only. Stored JSON keys always use the
# canonical names so downstream consumers do not need to handle every spelling.
COLUMN_ALIASES = {
    "name": "label",
    "locator_name": "label",
    "timestamp": "time",
    "bpm": "tempo",
    "tempo_bpm": "tempo",
    "measure_beat": "song_position",
    "measure_bar_beat": "song_position",
    "measure.bar.beat": "song_position",
    "bar_beat": "song_position",
    "bar.beat": "song_position",
    "bar.beat.sixteenth": "song_position",
    "position": "song_position",
    "time_sig": "time_signature",
    "timesig": "time_signature",
    "signature": "time_signature",
    "beats": "absolute_beats",
    "locator_beat": "absolute_beats",
    "locator_beats": "absolute_beats",
    "bar": "bar_number",
    "time_signature_start": "time_signature_section_start",
    "signature_start": "time_signature_section_start",
    "section_start": "time_signature_section_start",
    "id": "locator_id",
    "track": "track_number",
    "track_no": "track_number",
    "time_until_next": "duration_seconds",
    "time_since_previous": "since_previous_seconds",
    "time_since_previous_seconds": "since_previous_seconds",
}

# Ableton locator names often begin with a DJ-friendly musical key token such
# as "(G#)" or "(Amin)". The expression only strips a key when it appears at
# the very start of the locator name, and it accepts ASCII and true musical
# sharp/flat characters.
KEY_PREFIX_RE = re.compile(
    r"""
    ^\s*
    \(
        \s*
        [A-Ga-g]
        (?:\#|♯|b|♭)?
        (?:
            m
            |maj
            |major
            |min
            |minor
        )?
        \s*
    \)
    \s*
    """,
    re.VERBOSE,
)

# xterm-256 foreground colors. Output remains plain text when stdout/stderr is
# not an interactive terminal, when NO_COLOR is set, or when TERM=dumb.
ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
FG_BLUE = "\033[38;5;75m"
FG_GREEN = "\033[38;5;114m"
FG_RED = "\033[38;5;203m"
FG_YELLOW = "\033[38;5;179m"
FG_MUTED = "\033[38;5;245m"
FG_VALUE = "\033[38;5;231m"


class LocatorToolError(Exception):
    """Carry an expected extraction or output failure to the CLI boundary.

    ``problem`` is a short display-ready explanation; ``details`` is an ordered
    list of label/value pairs. Helpers raise this instead of printing, allowing
    ``main`` to choose stderr, color, and exit code consistently. Unexpected Python
    exceptions are not converted here and can still propagate to library callers.
    """

    def __init__(self, problem, details=None):
        """Store the human-readable problem and optional ordered detail rows.

        An omitted or empty details collection becomes a new empty list. The supplied
        nonempty collection is retained rather than copied, so callers should finish
        constructing it before exposing the exception to another layer.
        """
        super().__init__(problem)
        self.problem = problem
        self.details = details or []


class LocatorArgumentParser(argparse.ArgumentParser):
    """
    ArgumentParser with the same compact reporting style used by runtime errors.

    argparse normally writes "error: ..." after the usage block. Keeping parse
    failures in the same visual language as file and XML failures makes the
    command-line experience calmer and easier to scan.
    """

    def error(self, message):
        """Print usage and the structured error report, then raise SystemExit(2).

        This handles malformed CLI input before any extraction starts. Runtime file,
        XML, and output failures instead travel through ``LocatorToolError`` and become
        exit code 1 in ``main``.
        """
        self.print_usage(sys.stderr)
        print_report(
            "error",
            [("problem", message)],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        raise SystemExit(2)


@dataclass(frozen=True)
class LocatorSource:
    """Hold one raw locator before any time conversion or label cleanup.

    ``locator_id`` is Live's XML identity string and may be empty. ``beat`` uses
    Ableton quarter-note units, including negative pre-roll positions. ``name`` is
    the collected label, with parser defaults already applied. Frozen records make
    it safe to reuse the source while constructing several export representations.
    """

    locator_id: str
    beat: float
    name: str


@dataclass(frozen=True)
class TimeSignatureEvent:
    """Describe the meter active from an absolute Ableton beat onward.

    ``beat`` is a quarter-note coordinate, not a displayed beat number. For example,
    one displayed beat in 6/8 occupies half a quarter note. ``numerator`` counts
    displayed beats per bar; ``denominator`` chooses their note value. Raw events
    may precede zero or share a beat until normalization resolves them.
    """

    beat: float
    numerator: int
    denominator: int


class TimeSignatureContext(NamedTuple):
    """Group the musical-position values calculated for a single beat.

    ``event`` is the active meter. Bar, displayed beat, and sixteenth positions are
    one-based, matching Live's ``bar.beat.sixteenth`` display. The section-start
    string identifies where this meter section begins, not where the queried
    locator lies. The compact immutable tuple is reused while preparing a row.
    """

    event: TimeSignatureEvent
    bar_number: int
    displayed_beat: int
    sixteenth: int
    song_position: str
    time_signature: str
    time_signature_section_start: str


@dataclass(frozen=True)
class LocatorExportRow:
    """Hold the computed values shared by the locator exporters.

    There are three distinct second-based coordinates: ``absolute_seconds`` is
    relative to arrangement beat zero; ``normalized_seconds`` subtracts the earliest
    locator; ``output_seconds`` then adds the user's offset. Keep these separate:
    semantic comparisons and neighbor durations must not inherit display offsets.

    ``absolute_beats`` retains the source quarter-note coordinate. Musical-position
    fields describe that source coordinate; ``track_number`` is only a sorted
    export index and is unrelated to Live audio/MIDI track IDs. The parser's locator
    identity is retained separately in ``locator_id``.

    Neighbor fields use full-precision absolute-second differences. An unavailable
    neighbor gives ``None``: the first row has no previous interval, while the last
    has neither a duration nor a next label. Exporters choose blank text or JSON
    null at serialization time. Frozen rows are replaced, not edited, when numbering
    and neighbor information become available after sorting.
    """

    output_seconds: float
    name: str
    locator_id: str
    absolute_beats: float
    absolute_seconds: float
    normalized_seconds: float
    tempo_bpm: float
    song_position: str
    time_signature: str
    bar_number: int
    time_signature_section_start: str
    track_number: int
    duration_seconds: Optional[float] = None
    next_locator: Optional[str] = None
    since_previous_seconds: Optional[float] = None


@dataclass(frozen=True)
class LocatorExtractionResult:
    """Return export rows together with their normalized timing maps.

    ``rows`` is a mutable list of immutable ``LocatorExportRow`` objects in time
    order. Timing-event tuples are snapshots that writers can reuse without parsing
    the ALS again. These maps start at beat zero, unlike the raw collector output.
    The frozen wrapper prevents attribute reassignment but does not freeze the list;
    callers should avoid mutating rows while another exporter is using the result.
    """

    rows: list[LocatorExportRow]
    tempo_events: tuple[tuple[float, float], ...]
    time_signature_events: tuple[TimeSignatureEvent, ...]


def stream_supports_color(stream):
    """Return whether this output stream permits ANSI terminal styling.

    Color requires a stream with a true ``isatty()`` result, no ``NO_COLOR`` variable,
    and a terminal other than ``dumb``. This check is per stream, so piping stdout
    does not incorrectly dictate how a stderr error report is styled.
    """
    return (
        hasattr(stream, "isatty")
        and stream.isatty()
        and os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM") != "dumb"
    )


def colorize(text, color, *, stream=sys.stdout, bold=False):
    """Wrap display text in ANSI styling only when the selected stream allows it.

    The returned text includes a reset code so styling cannot bleed into later
    terminal output. Plain redirected output is returned unchanged; callers still
    own the eventual print/write operation.
    """
    if not stream_supports_color(stream):
        return text

    prefix = ANSI_BOLD if bold else ""
    return f"{prefix}{color}{text}{ANSI_RESET}"


def print_report(status, rows, *, stream=sys.stdout, status_color=FG_GREEN):
    """Print a status title followed by ordered label/value rows.

    The caller owns status text and row order. This helper supplies a common terminal
    presentation for normal results and errors; errors explicitly pass stderr and a
    red status color. It prints immediately and does not return an export payload.
    """
    print(colorize(REPORT_TITLE, FG_BLUE, stream=stream, bold=True), file=stream)
    print_kv("status", colorize(status, status_color, stream=stream), stream=stream)

    for label, value in rows:
        print_kv(label, value, stream=stream)


def print_kv(label, value, *, stream=sys.stdout):
    """Print one report row with an indented, fixed-width label.

    Both label and value are styled for the supplied stream, and values are
    converted to text here. This is terminal/report formatting only; export files
    use their own serializers and never pass through this function.
    """
    label_text = colorize(f"{label:<10}", FG_MUTED, stream=stream)
    value_text = colorize(str(value), FG_VALUE, stream=stream)
    print(f"  {label_text} {value_text}", file=stream)


def display_path(path):
    """Return an expanded absolute path string for reports and JSON provenance.

    Resolution is non-strict, so missing output paths can still be described in an
    error. This may normalize symlinks and path components; use ``user_path`` when
    the original path object is needed for actual work.
    """
    return str(Path(path).expanduser().resolve(strict=False))


def user_path(raw_path):
    """
    Expand a command-line path relative to the current working directory.

    This keeps all reads and writes predictable even when the command is called
    with a relative path from another directory.
    """
    path = Path(raw_path).expanduser()

    if path.is_absolute():
        return path

    return Path.cwd() / path


def default_output_path(als_path):
    """
    Build the default TSV path from the input session filename.

    If the input is /sets/night_ride.als, the default output becomes
    ./night_ride.als.txt in the current working directory, matching the naming
    requested for this tool.
    """
    return Path.cwd() / f"{als_path.name}.txt"


def format_elapsed(started_at):
    """Format seconds elapsed since a perf_counter starting value.

    The argument must come from ``time.perf_counter()``, not wall-clock time. The
    three-decimal ``s`` suffix is part of the CLI report consumed by
    ``scripts/benchmark_validation.py``.
    """
    return f"{time.perf_counter() - started_at:.3f}s"


def strip_key_prefix(locator_name):
    """
    Remove a leading musical key in parentheses from a locator name.

    Examples:
      (B) Artist - Track
      (D#) Artist - Track
      (D♯) Artist - Track
      (Gb) Artist - Track
      (G♭) Artist - Track
      (A#m) Artist - Track
      (F Minor) Artist - Track
      (C Major) Artist - Track
    """
    return KEY_PREFIX_RE.sub("", locator_name, count=1)


def require_positive_bpm(bpm, context):
    """Reject zero or negative BPM before division and logarithmic integration.

    ``context`` labels the offending value in a ``LocatorToolError`` report. This
    comparison is not a general finite-number validator; callers handling arbitrary
    Python values must not assume it rejects NaN or infinity.
    """
    if bpm <= 0:
        raise LocatorToolError(
            "Ableton file contains a tempo value that is zero or negative.",
            [(context, bpm)],
        )


def float_value(raw_value, default, context):
    """
    Read a float-valued XML attribute string with a helpful error if malformed.

    Ableton stores beats, tempo values, and locator positions as XML attributes.
    A missing attribute uses the caller's default; a present but non-numeric
    attribute is treated as a corrupt/unexpected session file.
    """
    if raw_value is None:
        return default

    try:
        return float(raw_value)
    except ValueError as exc:
        raise LocatorToolError(
            "Ableton file contains a numeric value this tool could not read.",
            [(context, raw_value)],
        ) from exc


def int_value(raw_value, default, context):
    """
    Read an integer-like XML attribute string with a helpful error if malformed.

    Ableton stores enum automation values as XML attributes. Values are expected
    to be whole numbers, but reading through float first makes the parser a bit
    more tolerant of files that serialize enum values as "201.0".
    """
    if raw_value is None:
        return default

    try:
        return int(float(raw_value))
    except ValueError as exc:
        raise LocatorToolError(
            "Ableton file contains an integer value this tool could not read.",
            [(context, raw_value)],
        ) from exc


def decode_time_signature_value(encoded_value):
    """Decode Live's observed packed meter enum into numerator and denominator.

    Observed nonnegative values 0 through 494 divide into groups of 99 numerators
    for denominators 1, 2, 4, 8, and 16. Value 201 therefore means 4/4. The upper
    index is checked and raises ``LocatorToolError`` when unsupported; this helper
    does not explicitly validate the lower bound, so callers should supply values
    from the observed enum range rather than treating it as an arbitrary integer
    conversion API.
    """
    denominator_index, numerator_index = divmod(encoded_value, 99)

    if denominator_index >= len(TIME_SIGNATURE_DENOMINATORS):
        raise LocatorToolError(
            "Ableton file contains a time signature value this tool could not decode.",
            [("time signature value", encoded_value)],
        )

    return numerator_index + 1, TIME_SIGNATURE_DENOMINATORS[denominator_index]


def format_decimal(value, decimal_places=DEFAULT_METADATA_DECIMAL_PLACES):
    """Render a metadata number with fixed rounding and no unnecessary zeroes.

    The default is three decimal places regardless of the timestamp ``--precision``
    option. Values that round very close to zero are normalized to positive zero,
    avoiding labels such as ``-0``. The return value is text for TSV/CSV/Markdown;
    JSON uses numeric values through ``json_value`` instead. Direct callers can
    request zero decimal places without losing significant integer zeroes.
    """
    rounded = round(value, decimal_places)

    if abs(rounded) < 10 ** (-decimal_places):
        rounded = 0.0

    text = f"{rounded:.{decimal_places}f}"
    # Without a decimal separator, trailing zeroes are integer digits rather
    # than fractional padding. Keep the whole rounded string, including "0".
    if decimal_places == 0:
        return text
    return text.rstrip("0").rstrip(".")


def seconds_for_segment(b1, bpm1, b2, bpm2):
    """Integrate elapsed seconds over one forward quarter-note beat interval.

    Both endpoint BPM values must be positive. A reversed or zero-length interval
    returns zero after that validation. Equal BPM values use beats times seconds
    per beat; differing values are modeled as a linear BPM ramp across beats.
    Integrating 60/BPM then yields a logarithm rather than an arithmetic average.
    The small equality tolerance avoids dividing by a nearly zero ramp slope.
    """
    require_positive_bpm(bpm1, "starting bpm")
    require_positive_bpm(bpm2, "ending bpm")

    if b2 <= b1:
        return 0.0

    if abs(bpm2 - bpm1) < 1e-9:
        return (b2 - b1) * (60.0 / bpm1)

    slope = (bpm2 - bpm1) / (b2 - b1)
    return (60.0 / slope) * math.log(bpm2 / bpm1)


def parse_als_locator_data(als_path):
    """Open one ALS file and return its raw locator and timing collections.

    The result is ``(tempo_pairs, signature_events, manual_signature, locators)``.
    Tempo pairs are ``(absolute_beat, bpm)`` values; both event collections preserve
    source order and duplicates. The optional manual signature is Live's packed enum.
    No sorting, beat-zero insertion, or locator normalization happens at this layer.

    The two-byte gzip signature, rather than the extension, selects decompression.
    Both the outer file and optional decompression stream close on success or error.
    Missing files, permissions, gzip failures, malformed XML, and general I/O errors
    become display-ready ``LocatorToolError`` instances. Numeric attribute failures
    from the collector propagate in the same error type.
    """
    try:
        with als_path.open("rb") as als_file:
            # Inspect the bytes without consuming them for the parser. Resetting to byte
            # zero is required for both plain XML and gzip's header reader.
            first_two_bytes = als_file.read(2)
            als_file.seek(0)

            if first_two_bytes == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=als_file) as gzipped_file:
                    return parse_als_xml_stream(gzipped_file)

            return parse_als_xml_stream(als_file)
    # Translate expected operating-system/parser failures at the file boundary.
    # The chained exception preserves technical context for library debugging,
    # while main reports only the human-readable problem and detail rows.
    except FileNotFoundError as exc:
        raise LocatorToolError(
            "Ableton session file was not found.",
            [("path", display_path(als_path))],
        ) from exc
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while reading the Ableton session file.",
            [("path", display_path(als_path))],
        ) from exc
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise LocatorToolError(
            "Ableton session file looks gzipped, but it could not be decompressed.",
            [("path", display_path(als_path))],
        ) from exc
    except expat.ExpatError as exc:
        raise LocatorToolError(
            "Ableton session file could not be parsed as XML.",
            [
                ("path", display_path(als_path)),
                ("line", exc.lineno),
                ("column", exc.offset),
                ("detail", exc),
            ],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to read the Ableton session file.",
            [("path", display_path(als_path)), ("detail", exc)],
        ) from exc


class LocatorXMLCollector:
    """Collect raw locator and timing attributes from a caller-owned XML traversal.

    This is the shared extraction state machine for the Expat reader in this module
    and the ElementTree reader in ``extract_project_manifest.py``. It never owns an
    XML tree or changes the path stack. The caller must append the current element
    before ``start_element`` and leave it present through ``end_element``, then pop
    it afterward. Calls must follow balanced XML document order on one traversal.

    One automation envelope and one locator are tracked at a time. Candidate event
    strings are buffered until the envelope target identifies whether they are tempo,
    meter, or irrelevant automation. This assumes the envelope/locator structures
    are not nested inside another instance of the same structure. Completed raw
    records remain in source order; normalization belongs to the export layer.
    """

    def __init__(self, path):
        """Borrow the shared path list and initialize one traversal's mutable state.

        ``path`` must be the live list the XML reader pushes and pops, not a copy of it.
        The four result collections belong to this collector. Temporary candidate lists
        are replaced for each automation envelope and released when it closes.
        """
        self.path = path
        self.tempo_changes = []
        self.time_signature_changes = []
        self.time_signature_manual_value = None
        self.locator_sources = []
        # The "inside" flags mark temporary container state, not the whole document.
        # None means a field has not been seen yet; empty strings or beat zero can be
        # actual values and must not be confused with that sentinel.
        self.state = {
            "inside_tempo_candidate": False,
            "tempo_candidate_pointee_id": None,
            "tempo_candidate_float_events": None,
            "tempo_candidate_enum_events": None,
            "inside_locator": False,
            "locator_id": None,
            "locator_name": None,
            "locator_beat": None,
        }

    def parent_is(self, tag_name):
        """Match the direct parent of the current element in the borrowed path.

        The current element itself must already be the last list entry. The length
        guard permits calls while traversing the document root without negative-index
        lookups accidentally matching unrelated ancestors.
        """
        return len(self.path) >= 2 and self.path[-2] == tag_name

    def parent_chain_is(self, parent_name, grandparent_name):
        """Match the immediate parent and grandparent of the current XML element.

        Both ancestry checks are necessary because common names such as ``Events`` occur
        in many unrelated Live structures. A matching tag alone does not identify tempo
        or meter automation.
        """
        return (
            len(self.path) >= 3
            and self.path[-2] == parent_name
            and self.path[-3] == grandparent_name
        )

    def at_main_time_signature_manual(self):
        """Match the observed MainTrack mixer path for a manual meter value.

        Other devices also contain ``Manual`` parameters. The full five-tag suffix keeps
        those unrelated values out of the global time-signature fallback. This matches
        ``MainTrack`` specifically rather than inferring older or alternate layouts.
        """
        return (
            len(self.path) >= 5
            and self.path[-5] == "MainTrack"
            and self.path[-4] == "DeviceChain"
            and self.path[-3] == "Mixer"
            and self.path[-2] == "TimeSignature"
            and self.path[-1] == "Manual"
        )

    def start_element(self, name, attrs):
        """Record timing-relevant attributes after the caller has pushed this tag.

        The allow-list makes unrelated elements cheap to ignore. Automation events keep
        raw strings until their enclosing envelope closes, because its target can be
        serialized after its events. Only selected tempo/meter events are numerically
        validated; malformed values in unrelated device automation are discarded.

        Locator children supply the first encountered name and time while a locator is
        active. Missing values get defaults when the locator closes. This callback can
        raise ``LocatorToolError`` for invalid relevant numeric attributes; the manifest
        caller deliberately catches timing failures and falls back to zero counts.
        """
        if name not in LOCATOR_XML_INTERESTING_TAGS:
            return

        if name == "AutomationEnvelope":
            # The descendant PointeeId identifies the envelope. Buffer both event
            # shapes until end_element can classify the completed candidate.
            self.state["inside_tempo_candidate"] = True
            self.state["tempo_candidate_pointee_id"] = None
            self.state["tempo_candidate_float_events"] = []
            self.state["tempo_candidate_enum_events"] = []
            return

        if self.state["inside_tempo_candidate"]:
            if name == "PointeeId" and self.parent_is("EnvelopeTarget"):
                self.state["tempo_candidate_pointee_id"] = attrs.get("Value")
                return

            if name == "FloatEvent" and self.parent_chain_is("Events", "Automation"):
                self.state["tempo_candidate_float_events"].append(
                    (
                        attrs.get("Time"),
                        attrs.get("Value"),
                    )
                )
                return

            if name == "EnumEvent" and self.parent_chain_is("Events", "Automation"):
                self.state["tempo_candidate_enum_events"].append(
                    (
                        attrs.get("Time"),
                        attrs.get("Value"),
                    )
                )
                return

        # The manual meter is a fallback, not an automation event to be counted.
        # Only the observed MainTrack mixer suffix supplies this global value.
        if name == "Manual" and self.at_main_time_signature_manual():
            self.time_signature_manual_value = int_value(
                attrs.get("Value"),
                DEFAULT_TIME_SIGNATURE_VALUE,
                "manual time signature value",
            )
            return

        # Start fresh for each locator. The first Name and Time encountered below
        # this container win; defaults are applied only after the closing tag.
        if name == "Locator":
            self.state["inside_locator"] = True
            self.state["locator_id"] = attrs.get("Id", "")
            self.state["locator_name"] = None
            self.state["locator_beat"] = None
            return

        if self.state["inside_locator"] and name == "Name" and self.state["locator_name"] is None:
            self.state["locator_name"] = attrs.get("Value")
            return

        if self.state["inside_locator"] and name == "Time" and self.state["locator_beat"] is None:
            self.state["locator_beat"] = float_value(
                attrs.get("Value"),
                0.0,
                "locator beat",
            )

    def end_element(self, name):
        """Finalize the active envelope or locator before the caller pops its path.

        Envelope target IDs select float tempo events or enum meter events; all other
        candidate lists are dropped without parsing their values. Relevant values are
        validated here and appended without deduplication. Resetting candidate state
        before the next sibling is essential to prevent one device's automation from
        leaking into another.

        A locator is emitted even when it lacks optional fields: empty identity, beat
        zero, and ``Unnamed Locator`` are the existing defaults. The emitted source is
        immutable, and temporary locator state is cleared for the next one.
        """
        if name == "AutomationEnvelope":
            # Only the target IDs used by Live's tempo and time-signature
            # automation are meaningful to locator timing; other envelopes drop.
            if self.state["tempo_candidate_pointee_id"] == TEMPO_AUTOMATION_POINTEE_ID:
                for beat_value, bpm_value in self.state["tempo_candidate_float_events"]:
                    beat = float_value(beat_value, 0.0, "tempo event beat")
                    bpm = float_value(bpm_value, DEFAULT_BPM, "tempo event bpm")

                    require_positive_bpm(bpm, "tempo event bpm")

                    self.tempo_changes.append((beat, bpm))
            elif (
                self.state["tempo_candidate_pointee_id"]
                == TIME_SIGNATURE_AUTOMATION_POINTEE_ID
            ):
                for beat_value, signature_value in self.state["tempo_candidate_enum_events"]:
                    beat = float_value(beat_value, 0.0, "time signature event beat")
                    encoded_signature = int_value(
                        signature_value,
                        DEFAULT_TIME_SIGNATURE_VALUE,
                        "time signature event value",
                    )
                    numerator, denominator = decode_time_signature_value(
                        encoded_signature
                    )
                    self.time_signature_changes.append(
                        TimeSignatureEvent(beat, numerator, denominator)
                    )

            # Discard all temporary candidates, including events from irrelevant
            # envelopes. Keeping any of these lists would retain unnecessary automation
            # data and risk reusing it when the next sibling envelope opens.
            self.state["inside_tempo_candidate"] = False
            self.state["tempo_candidate_pointee_id"] = None
            self.state["tempo_candidate_float_events"] = None
            self.state["tempo_candidate_enum_events"] = None

        elif name == "Locator":
            self.locator_sources.append(
                LocatorSource(
                    self.state["locator_id"] or "",
                    self.state["locator_beat"] if self.state["locator_beat"] is not None else 0.0,
                    self.state["locator_name"] or "Unnamed Locator",
                )
            )
            # The frozen source record now owns the collected scalar values. Clear
            # all mutable locator fields so missing children in the next locator do not
            # inherit a sibling's name or beat.
            self.state["inside_locator"] = False
            self.state["locator_id"] = None
            self.state["locator_name"] = None
            self.state["locator_beat"] = None

    def result(self):
        """Return the four raw result collections after traversal finishes.

        The lists are the collector's own mutable objects, not copies or normalized
        snapshots. Callers should finish feeding XML before consuming them and should
        use ``extract_locator_data`` when export-ready ordering and defaults are needed.
        """
        return (
            self.tempo_changes,
            self.time_signature_changes,
            self.time_signature_manual_value,
            self.locator_sources,
        )


def parse_als_xml_stream(xml_stream, chunk_size=LOCATOR_XML_READ_CHUNK_SIZE):
    """Stream bytes into the shared collector without retaining an XML tree.

    ``xml_stream`` must provide binary ``read`` operations and remain open for this
    call; its owner closes it. ``chunk_size`` is the read batch size in bytes, not a
    limit on document size, and should be positive. The collector needs ancestry
    only, so this parser retains a stack of tag names rather than XML elements.

    The final empty parse signals end-of-document to Expat, catching incomplete XML
    that would otherwise appear to end successfully at a chunk boundary. Parser and
    numeric errors propagate to ``parse_als_locator_data`` or the importing caller.
    """
    path = []
    collector = LocatorXMLCollector(path)

    def start_element(name, attrs):
        """Track XML ancestry and collect only timing-relevant attributes."""
        path.append(name)
        if name in LOCATOR_XML_INTERESTING_TAGS:
            collector.start_element(name, attrs)

    def end_element(name):
        """Finalize timing records before leaving their XML context."""
        if name in LOCATOR_XML_INTERESTING_END_TAGS:
            collector.end_element(name)
        path.pop()

    # The callback adapter owns stack changes; the shared collector only reads
    # that stack. This is the same ownership rule the manifest reader follows.
    parser = expat.ParserCreate()
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    for chunk in iter(lambda: xml_stream.read(chunk_size), b""):
        parser.Parse(chunk, False)
    # Mark the final chunk explicitly. EOF alone does not tell Expat that an
    # unfinished document should now be rejected.
    parser.Parse(b"", True)
    return collector.result()


def format_timestamp(total_seconds, precision=0):
    """Format display seconds as MM:SS or MM:SS with fractional seconds.

    Negative values clamp to zero only for presentation; callers retain raw seconds
    elsewhere. At precision zero, the historical behavior rounds upward with ceil,
    not to the nearest second. Positive precision uses normal rounding and enough
    zero-padding to keep the seconds field aligned. The CLI requires nonnegative
    precision; direct callers are responsible for supplying a valid value.

    Minutes are not reduced modulo 60, so an hour remains a minute-oriented tracklist
    time. Other import formats use their own formatters instead of changing this
    shared TSV/Mixcloud behavior.
    """
    # Clamp only the human-facing timestamp. Do not push this clamp back into
    # row construction: interval math and semantic signatures need raw seconds.
    total_seconds = max(0.0, total_seconds)

    # The whole-second tracklist convention is intentionally asymmetric with
    # fractional precision. Changing ceil to round would alter existing exports.
    if precision == 0:
        total_whole_seconds = math.ceil(total_seconds)

        minutes = total_whole_seconds // 60
        seconds = total_whole_seconds % 60

        return f"{minutes:02}:{seconds:02}"

    rounded_seconds = round(total_seconds, precision)

    minutes = int(rounded_seconds // 60)
    seconds = rounded_seconds - (minutes * 60)

    # Rounding can theoretically produce 60.000 seconds, so normalize it before
    # formatting rather than letting a timestamp such as 01:60.00 leak out.
    if seconds >= 60.0:  # pragma: no cover
        minutes += 1
        seconds -= 60.0

    seconds_width = 3 + precision

    return f"{minutes:02}:{seconds:0{seconds_width}.{precision}f}"


def format_audition_time(total_seconds):
    """
    Format seconds for Adobe Audition marker import files.

    Audition's marker table examples use minute-oriented decimal timestamps such
    as 0:00.000 and 1:30.000. Internally, this formatter works in integer
    milliseconds so rounding cannot leak values such as 1:59.1000 or 1:60.000
    into the marker file.
    """
    total_milliseconds = max(0, int(round(total_seconds * 1000)))
    minutes, remaining_milliseconds = divmod(total_milliseconds, 60_000)
    seconds, milliseconds = divmod(remaining_milliseconds, 1000)

    return f"{minutes}:{seconds:02}.{milliseconds:03}"


def format_reaper_time(total_seconds):
    """
    Format seconds for REAPER Region/Marker Manager CSV import.

    REAPER examples use minute-oriented timestamps such as 0:03.500. When the
    session is longer than an hour, include an hours field so long-form markers
    remain unambiguous.
    """
    total_milliseconds = max(0, int(round(total_seconds * 1000)))
    hours, remaining_milliseconds = divmod(total_milliseconds, 3_600_000)
    minutes, remaining_milliseconds = divmod(remaining_milliseconds, 60_000)
    seconds, milliseconds = divmod(remaining_milliseconds, 1000)

    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}.{milliseconds:03}"

    return f"{minutes}:{seconds:02}.{milliseconds:03}"


def format_webvtt_time(total_seconds):
    """
    Format seconds as a WebVTT timestamp.

    WebVTT cue timings use hours, minutes, seconds, and milliseconds:
      HH:MM:SS.mmm
    """
    total_milliseconds = max(0, int(round(total_seconds * 1000)))
    hours, remaining_milliseconds = divmod(total_milliseconds, 3_600_000)
    minutes, remaining_milliseconds = divmod(remaining_milliseconds, 60_000)
    seconds, milliseconds = divmod(remaining_milliseconds, 1000)

    return f"{hours:02}:{minutes:02}:{seconds:02}.{milliseconds:03}"


def format_cue_time(total_seconds):
    """
    Format seconds as a CUE sheet index timestamp.

    CUE sheets use CD frames rather than milliseconds. There are 75 frames per
    second, so 01:02:03 means one minute, two seconds, and three frames.
    """
    total_frames = max(0, int(round(total_seconds * CUE_FRAMES_PER_SECOND)))
    minutes, remaining_frames = divmod(total_frames, 60 * CUE_FRAMES_PER_SECOND)
    seconds, frames = divmod(remaining_frames, CUE_FRAMES_PER_SECOND)

    return f"{minutes:02}:{seconds:02}:{frames:02}"


def single_line_text(raw_text):
    """Collapse line breaks in a label into spaces for line-oriented exports.

    Only split-line boundaries are normalized; ordinary internal whitespace is
    preserved. Writers choose whether to use this helper, so its presence does not
    mean every export format sanitizes locator names in the same way.
    """
    return " ".join(str(raw_text).splitlines())


def webvtt_cue_text(raw_text):
    """
    Return text that is safe to place in a WebVTT cue body.

    The arrow token separates cue timing from cue text in WebVTT, so replace it
    if a locator label happens to contain that exact sequence.
    """
    return single_line_text(raw_text).replace("-->", "->")


def cue_quoted_text(raw_text):
    """
    Quote text for simple CUE sheet fields.

    Double quotes inside locator labels are replaced with apostrophes. That is
    intentionally conservative because CUE parsers vary in how they treat
    escaped quotes inside TITLE and FILE fields.
    """
    safe_text = single_line_text(raw_text).replace('"', "'")
    return f'"{safe_text}"'


def markdown_table_cell(raw_value):
    """Escape a value for the simple Markdown tables emitted by this module.

    Line breaks collapse to spaces first, then backslashes and pipe separators are
    escaped. This protects table structure without treating the locator label as
    Markdown markup. Other HTML/Markdown constructs are not fully sanitized here.
    """
    text = single_line_text(raw_value)
    text = text.replace("\\", "\\\\")
    text = text.replace("|", "\\|")
    return text


def midi_variable_length_quantity(value):
    """Encode a nonnegative MIDI quantity as a sequence of seven-bit groups.

    Inputs are coerced to integers and clamped at zero. The low seven bits of each
    byte carry data; the high bit marks that another byte follows. Groups are built
    from least significant to most significant and inserted at the front so the
    result uses MIDI's most-significant-group-first representation. No explicit
    upper bound is enforced here.
    """
    value = max(0, int(value))
    bytes_out = [value & 0x7F]
    value >>= 7

    # Prepend earlier seven-bit groups with their continuation flag set.
    # The final group already in the list has no continuation flag.
    while value:
        bytes_out.insert(0, (value & 0x7F) | 0x80)
        value >>= 7

    return bytes(bytes_out)


def midi_meta_event(delta_ticks, meta_type, payload=b""):
    """Build delta-time, meta-event type, payload length, and payload bytes.

    ``delta_ticks`` is relative to the previous event in this MIDI track, not an
    absolute song position. ``meta_type`` must fit in one byte; ``payload`` must be
    convertible to bytes. Length and delta use MIDI variable-length quantities, so
    Unicode text lengths are measured after UTF-8 encoding by the caller.
    """
    payload = bytes(payload)

    return b"".join(
        (
            midi_variable_length_quantity(delta_ticks),
            b"\xFF",
            bytes((meta_type,)),
            midi_variable_length_quantity(len(payload)),
            payload,
        )
    )


def midi_text_payload(raw_text):
    """Encode a single-line marker or track name as UTF-8 payload bytes.

    Newlines are collapsed before encoding because a label remains one logical
    marker even when its Live name spans several lines. The enclosing MIDI event
    stores the resulting byte length rather than a character count.
    """
    return single_line_text(raw_text).encode("utf-8")


def midi_tick_for_beat(beat):
    """Round absolute quarter-note beats onto the file's 480-tick grid.

    Positions before arrangement beat zero are clamped to tick zero. This uses source
    beats rather than normalized output seconds, so the text-export offset and
    rendered-tracklist origin do not move MIDI markers.
    """
    return max(0, int(round(beat * MIDI_TICKS_PER_QUARTER_NOTE)))


def midi_tempo_payload(bpm):
    """Encode positive BPM as a three-byte microseconds-per-quarter value.

    MIDI represents tempo inversely, so 120 BPM becomes 500000 microseconds per
    quarter note. Values are rounded and clamped to the three-byte field's usable
    range; extremely slow or fast tempos therefore saturate rather than overflowing.
    """
    require_positive_bpm(bpm, "midi tempo bpm")
    microseconds_per_quarter = int(round(60_000_000 / bpm))
    clamped_value = min(max(1, microseconds_per_quarter), 0xFFFFFF)
    return clamped_value.to_bytes(3, byteorder="big")


def midi_time_signature_payload(time_signature_event):
    """Encode a meter into the four-byte MIDI time-signature payload.

    The denominator byte contains a power-of-two index, not the denominator itself.
    Only entries in ``TIME_SIGNATURE_DENOMINATORS`` are accepted; unsupported values
    raise ``LocatorToolError``. Numerators are coerced and clamped to one byte, while
    metronome and thirty-second-note fields use the module's fixed defaults.
    """
    try:
        # A denominator such as eight is encoded as the exponent three, not the
        # literal eight. The allowed sequence's index supplies that exponent.
        denominator_power = TIME_SIGNATURE_DENOMINATORS.index(
            time_signature_event.denominator
        )
    except ValueError as exc:
        raise LocatorToolError(
            "Ableton file contains a time-signature denominator MIDI cannot encode.",
            [("denominator", time_signature_event.denominator)],
        ) from exc

    numerator = max(1, min(255, int(time_signature_event.numerator)))
    return bytes(
        (
            numerator,
            denominator_power,
            MIDI_DEFAULT_CLOCKS_PER_METRONOME_CLICK,
            MIDI_DEFAULT_32ND_NOTES_PER_QUARTER_NOTE,
        )
    )


def normalized_tempo_events(tempo_changes):
    """Create a sorted, unique-beat tempo map with a definite beat-zero anchor.

    Raw source events may include a far-negative initialization point. The last
    source-ordered event at or before zero determines beat-zero BPM; absent such an
    event, 120 BPM is used. Future events are sorted, and the last event at a shared
    beat wins. The raw input is not mutated. Call this before constructing the beat
    converter or BPM lookup, which require a nonempty, ordered map.
    """
    # A set without automation still needs an anchor for every downstream
    # lookup; otherwise binary searches would have no valid initial segment.
    if not tempo_changes:
        return [(0.0, DEFAULT_BPM)]

    sorted_changes = sorted(tempo_changes, key=lambda item: item[0])
    active_at_zero = (0.0, DEFAULT_BPM)
    future_changes = []

    # Collapse initialization and pre-zero points into the tempo active at
    # arrangement zero. Stable sorting keeps source order for duplicate beats.
    for beat, bpm in sorted_changes:
        if beat <= 0:
            active_at_zero = (0.0, bpm)
        else:
            future_changes.append((beat, bpm))

    normalized_events = [active_at_zero]

    # Replacing the last element makes duplicate-beat events deterministic
    # and avoids zero-length segments in the interpolation functions.
    for beat, bpm in future_changes:
        if normalized_events[-1][0] == beat:
            normalized_events[-1] = (beat, bpm)
        else:
            normalized_events.append((beat, bpm))

    return normalized_events


def normalized_time_signature_events(time_signature_changes, manual_value):
    """Create a sorted meter map with a definite event at beat zero.

    The packed manual value supplies the initial fallback, defaulting to 4/4. The
    last raw event at or before zero overrides it. Later events are sorted, with the
    last source-ordered event at a duplicate beat winning. Raw pre-zero and duplicate
    event counts must be computed before this normalization, as the manifest does.
    The caller receives new ``TimeSignatureEvent`` objects for the beat-zero anchor.
    """
    # The manual fallback guarantees a meter even when no meter automation
    # exists. Actual pre-zero events below can still override this starting value.
    if manual_value is None:
        manual_value = DEFAULT_TIME_SIGNATURE_VALUE

    manual_numerator, manual_denominator = decode_time_signature_value(manual_value)
    sorted_changes = sorted(time_signature_changes, key=lambda item: item.beat)
    active_at_zero = TimeSignatureEvent(0.0, manual_numerator, manual_denominator)
    future_changes = []

    for event in sorted_changes:
        if event.beat <= 0:
            active_at_zero = TimeSignatureEvent(0.0, event.numerator, event.denominator)
        else:
            future_changes.append(event)

    normalized_events = [active_at_zero]

    # Resolve same-beat changes before position lookup. Retaining both would
    # make section-start bar calculations depend on a zero-length section.
    for event in future_changes:
        if normalized_events[-1].beat == event.beat:
            normalized_events[-1] = event
        else:
            normalized_events.append(event)

    return normalized_events


def build_beat_to_seconds_converter(tempo_changes):
    """Prepare a reusable conversion from absolute beats to elapsed seconds.

    ``tempo_changes`` must be a nonempty, sorted, unique-beat sequence, normally from
    ``normalized_tempo_events``; its first beat anchors elapsed second zero. Endpoint
    BPM values must be positive. The returned closure captures the map and its cached
    cumulative seconds, so the caller must not mutate the map afterward.

    Preparation integrates each complete ramp once. Each later lookup uses binary
    search plus at most one partial integration, avoiding a full scan for every
    locator. Before the first anchor and after the last, tempo stays constant at
    that boundary's BPM. With a normalized map, negative pre-roll beats therefore
    produce negative absolute seconds rather than being discarded.
    """
    beat_positions = [beat for beat, _bpm in tempo_changes]
    seconds_at_beat = [0.0]
    total_seconds = 0.0

    # Integrate complete segments once. seconds_at_beat[i] is the exact
    # elapsed-time anchor corresponding to tempo_changes[i].
    for index in range(1, len(tempo_changes)):
        previous_beat, previous_bpm = tempo_changes[index - 1]
        current_beat, current_bpm = tempo_changes[index]

        total_seconds += seconds_for_segment(
            previous_beat,
            previous_bpm,
            current_beat,
            current_bpm,
        )
        seconds_at_beat.append(total_seconds)

    def beat_to_seconds(beat):
        """Convert one absolute beat using cached complete-segment integrals.

        Exact event beats return their cached seconds. Points inside a ramp integrate
        only from its start to the queried beat, using BPM interpolated in beat space.
        The first/last branches extrapolate at constant boundary tempo.
        """
        first_beat, first_bpm = tempo_changes[0]

        # The normalized first event is beat zero. Holding its tempo backward
        # supports pre-roll while allowing negative absolute seconds.
        if beat <= first_beat:
            require_positive_bpm(first_bpm, "first tempo event bpm")
            return (beat - first_beat) * (60.0 / first_bpm)

        # A left-biased search exposes exact event boundaries separately from
        # interior ramp points. Cached boundary seconds avoid recomputing a segment.
        next_event_index = bisect.bisect_left(beat_positions, beat)

        if (
            next_event_index < len(beat_positions)
            and beat == beat_positions[next_event_index]
        ):
            return seconds_at_beat[next_event_index]

        # There is no future endpoint to define a ramp beyond the final event,
        # so extrapolate using the last BPM as a constant.
        if next_event_index == len(tempo_changes):
            last_beat, last_bpm = tempo_changes[-1]
            require_positive_bpm(last_bpm, "last tempo event bpm")
            return seconds_at_beat[-1] + (beat - last_beat) * (60.0 / last_bpm)

        segment_start_index = next_event_index - 1
        segment_start_beat, segment_start_bpm = tempo_changes[segment_start_index]
        segment_end_beat, segment_end_bpm = tempo_changes[next_event_index]
        segment_beats = beat - segment_start_beat

        if abs(segment_end_bpm - segment_start_bpm) < 1e-9:
            return seconds_at_beat[segment_start_index] + segment_beats * (
                60.0 / segment_start_bpm
            )

        # Interpolate the BPM at the query beat first, then integrate only this
        # partial ramp. Averaging endpoint seconds would give different timing.
        slope = (segment_end_bpm - segment_start_bpm) / (
            segment_end_beat - segment_start_beat
        )
        bpm_at_beat = segment_start_bpm + slope * segment_beats

        require_positive_bpm(bpm_at_beat, "interpolated tempo bpm")

        return seconds_at_beat[segment_start_index] + (60.0 / slope) * math.log(
            bpm_at_beat / segment_start_bpm
        )

    return beat_to_seconds


def build_tempo_at_beat_lookup(tempo_changes):
    """Prepare a BPM lookup using the same linear-ramp model as time conversion.

    Supply the nonempty, sorted, unique-beat result of ``normalized_tempo_events``
    and do not mutate it while the closure is in use. The model linearly interpolates
    BPM between float-event endpoints; it does not read automation curve shapes.
    Outside the event range it holds the nearest endpoint BPM constant.
    """
    beat_positions = [beat for beat, _bpm in tempo_changes]

    def tempo_at_beat(beat):
        """Return boundary BPM or linearly interpolated BPM at one absolute beat.

        A right-biased search makes an event exactly at the query beat the active segment
        start. The zero-span guard is defensive for duplicate positions even though the
        normalization contract removes them.
        """
        first_beat, first_bpm = tempo_changes[0]

        if beat <= first_beat:
            return first_bpm

        # At an exact event beat, search to its right so the matching event is
        # the active start rather than the previous segment's future endpoint.
        next_event_index = bisect.bisect_right(beat_positions, beat)

        if next_event_index == len(tempo_changes):
            return tempo_changes[-1][1]

        segment_start_index = next_event_index - 1
        segment_start_beat, segment_start_bpm = tempo_changes[segment_start_index]
        segment_end_beat, segment_end_bpm = tempo_changes[next_event_index]

        if abs(segment_end_beat - segment_start_beat) < 1e-9:  # pragma: no cover
            return segment_end_bpm

        beat_offset = beat - segment_start_beat
        slope = (segment_end_bpm - segment_start_bpm) / (
            segment_end_beat - segment_start_beat
        )

        return segment_start_bpm + slope * beat_offset

    return tempo_at_beat


def beats_per_bar(time_signature_event):
    """Return a bar's length in Ableton quarter-note beat units.

    The numerator counts displayed beats, whose length is 4/denominator quarter
    notes. Thus 6/8 occupies three Ableton beats even though Live displays six beat
    numbers within that bar.
    """
    return time_signature_event.numerator * (4.0 / time_signature_event.denominator)


def beat_unit_size(time_signature_event):
    """Return one displayed beat's length in quarter-note units.

    This differs from a fixed quarter note when the meter denominator is not four;
    position formatting must use it to distinguish displayed beats from source XML
    beat coordinates.
    """
    return 4.0 / time_signature_event.denominator


def build_time_signature_context(time_signature_events):
    """Prepare musical-position lookups for a normalized meter map.

    Supply a nonempty, sorted, unique-beat sequence starting at zero, normally from
    ``normalized_time_signature_events``. The closure captures it and precomputed
    section-start positions, so callers must not mutate the sequence afterward.

    Bar, displayed beat, and sixteenth indices are one-based. Meter changes carry
    forward the number of complete previous-section bars, using floor rather than
    rounding up a partial bar. Within a section, sixteenths always occupy one quarter
    of an Ableton beat. Small epsilons avoid placing an exact boundary in the prior
    bar because of floating-point error. Queries before a section's start clamp its
    musical offset to zero, even though absolute-second conversion retains pre-roll.
    """
    event_beats = [event.beat for event in time_signature_events]
    section_start_bars = [1]

    # Carry whole completed bars forward between meter sections. A change
    # partway through a bar contributes no additional rounded-up bar here.
    for index in range(1, len(time_signature_events)):
        previous_event = time_signature_events[index - 1]
        previous_start_bar = section_start_bars[index - 1]
        beats_since_previous = time_signature_events[index].beat - previous_event.beat
        bars_since_previous = math.floor(
            max(0.0, beats_since_previous) / beats_per_bar(previous_event) + 1e-9
        )
        section_start_bars.append(previous_start_bar + bars_since_previous)

    def event_index_at_beat(beat):
        """Find the latest meter event at or before a beat, with index zero as fallback.

        The right-biased search applies a meter change at its exact beat. Negative query
        beats still use the normalized map's initial event.
        """
        return max(0, bisect.bisect_right(event_beats, beat) - 1)

    def position_parts_at_beat(beat):
        """Calculate the active section and one-based musical-position components.

        Complete bars are removed first, then displayed beats, leaving a remainder for
        the sixteenth index. This order keeps numerator/denominator changes local to
        their section instead of applying the newest meter to the entire arrangement.
        """
        event_index = event_index_at_beat(beat)
        event = time_signature_events[event_index]
        # Musical display positions clamp before the initial section to bar 1.
        # This does not change the separate negative pre-roll second coordinate.
        section_offset = max(0.0, beat - event.beat)
        bar_length = beats_per_bar(event)
        displayed_beat_size = beat_unit_size(event)
        bars_into_section = math.floor(section_offset / bar_length + 1e-9)
        bar_number = section_start_bars[event_index] + bars_into_section
        beat_offset_in_bar = section_offset - (bars_into_section * bar_length)
        displayed_beat = math.floor(
            beat_offset_in_bar / displayed_beat_size + 1e-9
        ) + 1
        beat_remainder = beat_offset_in_bar - (
            (displayed_beat - 1) * displayed_beat_size
        )
        # The smallest display unit is a fixed sixteenth note: one quarter of
        # an Ableton beat, even when the displayed beat's denominator changes.
        sixteenth = math.floor(beat_remainder / 0.25 + 1e-9) + 1

        return event_index, bar_number, displayed_beat, sixteenth

    def format_position_parts(bar_number, displayed_beat, sixteenth):
        """Join already computed one-based components in Live's display notation.

        This only formats integer position parts; it does not normalize beats or repair
        invalid meter values. Call ``position_parts_at_beat`` to perform those steps.
        """
        return f"{bar_number}.{displayed_beat}.{sixteenth}"

    # Format section starts once rather than rebuilding the same string
    # for every locator that falls within a section.
    section_start_positions = []

    for event in time_signature_events:
        _event_index, bar_number, displayed_beat, sixteenth = position_parts_at_beat(
            event.beat
        )
        section_start_positions.append(
            format_position_parts(bar_number, displayed_beat, sixteenth)
        )

    def context_at_beat(beat):
        """Return the position and active meter metadata for one source beat.

        The section-start display string is reused from the prepared cache. It must not
        be replaced by the current position: exporters expose both meanings separately.
        """
        event_index, bar_number, displayed_beat, sixteenth = position_parts_at_beat(beat)
        event = time_signature_events[event_index]

        return TimeSignatureContext(
            event=event,
            bar_number=bar_number,
            displayed_beat=displayed_beat,
            sixteenth=sixteenth,
            song_position=format_position_parts(bar_number, displayed_beat, sixteenth),
            time_signature=f"{event.numerator}/{event.denominator}",
            time_signature_section_start=section_start_positions[event_index],
        )

    return context_at_beat


def extract_locator_data(
    als_path,
    add_offset=0.0,
    strip_keys=False,
    track_number_offset=0,
):
    """Parse a set once and compute sorted locator rows plus normalized timing maps.

    ``als_path`` must be a pathlib.Path or provide the same binary-open interface.
    ``add_offset`` is seconds added only after the earliest locator has become zero;
    ``strip_keys`` changes exported labels, not source positions or identities.
    ``track_number_offset`` shifts the one-based sorted export numbering; the CLI
    permits -1 or greater, while direct callers are responsible for that contract.

    The sequence is raw parsing, map normalization, lookup preparation, source-row
    calculation, chronological sorting, then neighbor/number assignment. All row
    metadata is calculated even when a writer selects only some columns. Neighbor
    intervals use unrounded absolute seconds, making them independent of displayed
    precision, normalization, and ordinary output offsets.

    An empty set still returns valid default timing maps and an empty row list.
    Otherwise the first row has no previous interval and the final row has no next
    locator or known duration. Text writers clamp negative display times, but raw
    absolute seconds and differences remain intact. Parsing and numeric errors
    propagate as ``LocatorToolError``; this function does not write any files.
    """
    (
        raw_tempo_changes,
        raw_time_signature_changes,
        manual_time_signature_value,
        locator_sources,
    ) = parse_als_locator_data(als_path)
    # Normalize maps before building closures: each lookup requires a valid
    # beat-zero anchor and unique, sorted future event positions.
    tempo_changes = normalized_tempo_events(raw_tempo_changes)
    time_signature_events = normalized_time_signature_events(
        raw_time_signature_changes,
        manual_time_signature_value,
    )
    beat_to_seconds = build_beat_to_seconds_converter(tempo_changes)
    tempo_at_beat = build_tempo_at_beat_lookup(tempo_changes)
    time_signature_context_at_beat = build_time_signature_context(
        time_signature_events
    )

    prepared_locators = []
    earliest_seconds = float("inf")

    # Compute source-coordinate metadata first. The normalization origin is
    # unknown until every locator, including any negative pre-roll, is examined.
    for locator_source in locator_sources:
        name = locator_source.name

        if strip_keys:
            name = strip_key_prefix(name)

        absolute_seconds = beat_to_seconds(locator_source.beat)
        timing_context = time_signature_context_at_beat(locator_source.beat)

        earliest_seconds = min(earliest_seconds, absolute_seconds)
        prepared_locators.append(
            {
                "source": locator_source,
                "name": name,
                "absolute_seconds": absolute_seconds,
                "tempo_bpm": tempo_at_beat(locator_source.beat),
                "timing_context": timing_context,
            }
        )

    # Avoid subtracting the infinity sentinel when no locator exists. Timing
    # maps are still useful to library callers even with an empty row list.
    if not prepared_locators:
        return LocatorExtractionResult(
            rows=[],
            tempo_events=tuple(tempo_changes),
            time_signature_events=tuple(time_signature_events),
        )

    rows = []

    # Only this stage moves the exported origin. Absolute positions and
    # musical metadata remain tied to the original arrangement coordinate.
    for prepared_locator in prepared_locators:
        source = prepared_locator["source"]
        normalized_seconds = prepared_locator["absolute_seconds"] - earliest_seconds
        output_seconds = normalized_seconds + add_offset
        timing_context = prepared_locator["timing_context"]

        rows.append(
            LocatorExportRow(
                output_seconds=output_seconds,
                name=prepared_locator["name"],
                locator_id=source.locator_id,
                absolute_beats=source.beat,
                absolute_seconds=prepared_locator["absolute_seconds"],
                normalized_seconds=normalized_seconds,
                tempo_bpm=prepared_locator["tempo_bpm"],
                song_position=timing_context.song_position,
                time_signature=timing_context.time_signature,
                bar_number=timing_context.bar_number,
                time_signature_section_start=(
                    timing_context.time_signature_section_start
                ),
                track_number=0,
            )
        )

    # Python's stable sort preserves source order for coincident locators.
    # Numbering and adjacency must wait until this ordering is final.
    rows.sort(key=lambda item: item.output_seconds)

    # The enumeration is one-based: rows[index] is the next item, while
    # rows[index - 2] is the previous one. Bounds checks leave endpoint neighbors
    # unknown instead of inventing a song ending. Differences use unrounded
    # absolute seconds, so output offsets and timestamp rounding cannot leak in.
    numbered_rows = [
        replace(
            row,
            track_number=index + track_number_offset,
            duration_seconds=(
                rows[index].absolute_seconds - row.absolute_seconds
                if index < len(rows) else None
            ),
            next_locator=rows[index].name if index < len(rows) else None,
            since_previous_seconds=(
                row.absolute_seconds - rows[index - 2].absolute_seconds
                if index > 1 else None
            ),
        )
        for index, row in enumerate(rows, start=1)
    ]

    return LocatorExtractionResult(
        rows=numbered_rows,
        tempo_events=tuple(tempo_changes),
        time_signature_events=tuple(time_signature_events),
    )


def extract_locator_rows(
    als_path,
    add_offset=0.0,
    strip_keys=False,
    track_number_offset=0,
):
    """
    Extract locators and compute every supported export field.

    This compatibility wrapper preserves the existing list return value for
    callers that do not need the parsed tempo or time-signature maps.
    """
    return extract_locator_data(
        als_path,
        add_offset=add_offset,
        strip_keys=strip_keys,
        track_number_offset=track_number_offset,
    ).rows


def extract_locators_with_ramps(als_path, add_offset=0.0, strip_keys=False):
    """
    Extract locators from an ALS file and return them as (seconds, name) tuples.

    This compatibility wrapper preserves the original internal return shape for
    callers that only need timestamp and label values.
    """
    return [
        (row.output_seconds, row.name)
        for row in extract_locator_rows(
            als_path,
            add_offset=add_offset,
            strip_keys=strip_keys,
        )
    ]


def ensure_parent_directory(path):
    """Reject a missing output parent without creating directories.

    This check precedes file opening in each writer. Existing destinations may be
    replaced, and later write/permission errors are handled by the writer's own
    ``LocatorToolError`` conversion. The check does not make writing transactional.
    """
    parent = path.parent

    if parent and not parent.exists():
        raise LocatorToolError(
            "Output directory does not exist.",
            [("path", display_path(parent))],
        )


def column_header(column_name, time_header, label_header):
    """Return the selected field's heading, honoring custom time and label text.

    Only the ``time`` and ``label`` headings are customizable. Other headings come
    from ``COLUMN_HEADERS`` and require a validated canonical column name; unknown
    keys here are a programmer error rather than a CLI alias-conversion path.
    """
    if column_name == "time":
        return time_header

    if column_name == "label":
        return label_header

    return COLUMN_HEADERS[column_name]


def tsv_value(row, column_name, precision=0):
    """Render one canonical row field as text for TSV, CSV, or Markdown.

    ``precision`` affects only the formatted ``time`` field. Metadata numbers use
    ``DEFAULT_METADATA_DECIMAL_PLACES`` through ``format_decimal``. Optional neighbor
    values become empty strings, preserving the distinction between unknown and a
    known zero-second interval. Labels are returned unchanged here; quoting or
    escaping, when provided, belongs to the chosen writer.

    Unknown canonical names raise ``LocatorToolError``. Keep this dispatch aligned
    with ``json_value`` and ``ALL_TSV_COLUMNS`` when adding a field.
    """
    if column_name == "time":
        return format_timestamp(row.output_seconds, precision=precision)

    if column_name == "label":
        return row.name

    if column_name == "tempo":
        return format_decimal(row.tempo_bpm)

    if column_name == "song_position":
        return row.song_position

    if column_name == "time_signature":
        return row.time_signature

    if column_name == "absolute_seconds":
        return format_decimal(row.absolute_seconds)

    if column_name == "normalized_seconds":
        return format_decimal(row.normalized_seconds)

    if column_name == "absolute_beats":
        return format_decimal(row.absolute_beats)

    if column_name == "bar_number":
        return str(row.bar_number)

    if column_name == "time_signature_section_start":
        return row.time_signature_section_start

    if column_name == "locator_id":
        return row.locator_id

    if column_name == "track_number":
        return str(row.track_number)

    if column_name == "next_locator":
        return row.next_locator if row.next_locator is not None else ""

    if column_name in ("duration_seconds", "since_previous_seconds"):
        value = getattr(row, column_name)
        return format_decimal(value) if value is not None else ""

    raise LocatorToolError(
        "Unknown export column requested.",
        [("column", column_name)],
    )


def json_value(row, column_name, precision=0):
    """Return a canonical row field with JSON-appropriate types and missing values.

    Numeric metadata stays numeric, while display timestamps and musical positions
    remain strings. All-digit locator IDs become integers; nonnumeric identities
    remain strings. Unknown neighbor values stay ``None`` and serialize to null,
    while known zero durations remain numeric zero. ``precision`` affects the display
    timestamp; other floats use the shared metadata decimal precision.

    Keep the selected-field coverage parallel with ``tsv_value``. Unknown names
    raise ``LocatorToolError`` instead of silently omitting data.
    """
    if column_name == "time":
        return format_timestamp(row.output_seconds, precision=precision)

    if column_name == "label":
        return row.name

    if column_name == "tempo":
        return round(row.tempo_bpm, DEFAULT_METADATA_DECIMAL_PLACES)

    if column_name == "song_position":
        return row.song_position

    if column_name == "time_signature":
        return row.time_signature

    if column_name == "absolute_seconds":
        return round(row.absolute_seconds, DEFAULT_METADATA_DECIMAL_PLACES)

    if column_name == "normalized_seconds":
        return round(row.normalized_seconds, DEFAULT_METADATA_DECIMAL_PLACES)

    if column_name == "absolute_beats":
        return round(row.absolute_beats, DEFAULT_METADATA_DECIMAL_PLACES)

    if column_name == "bar_number":
        return row.bar_number

    if column_name == "time_signature_section_start":
        return row.time_signature_section_start

    if column_name == "locator_id":
        return int(row.locator_id) if row.locator_id.isdigit() else row.locator_id

    if column_name == "track_number":
        return row.track_number

    if column_name == "next_locator":
        return row.next_locator

    if column_name in ("duration_seconds", "since_previous_seconds"):
        value = getattr(row, column_name)
        return round(value, DEFAULT_METADATA_DECIMAL_PLACES) if value is not None else None

    raise LocatorToolError(
        "Unknown export column requested.",
        [("column", column_name)],
    )


def write_tsv(
    rows,
    output_tsv,
    precision=0,
    columns=DEFAULT_TSV_COLUMNS,
    time_header=DEFAULT_TIME_HEADER,
    label_header=DEFAULT_LABEL_HEADER,
    include_heading_row=True,
):
    """Replace a UTF-8 tab-separated export using the selected row columns.

    ``rows`` must already be in the desired order, and ``columns`` must contain
    canonical names. Headings are optional; custom text affects only time/label
    headings. This legacy writer joins raw cells with tabs and does not quote embedded
    tabs or line breaks in names. Consumers requiring CSV-style quoting should use
    ``write_csv_export``.

    All text lines are collected before ``writelines`` to batch I/O. The file itself
    is opened first, so a serialization/write failure can leave a truncated output.
    The parent must already exist. Context-manager cleanup closes the file, and
    permission/general I/O failures become ``LocatorToolError``.
    """
    ensure_parent_directory(output_tsv)

    try:
        with output_tsv.open("w", encoding="utf-8") as out:
            # Batch the small locator report in memory before issuing the final
            # write. This optimizes output calls, not parsing, and is not an atomic save.
            lines = []

            if include_heading_row:
                headings = [
                    column_header(column, time_header, label_header)
                    for column in columns
                ]
                lines.append("\t".join(headings) + "\n")

            for row in rows:
                values = [
                    tsv_value(row, column, precision=precision)
                    for column in columns
                ]
                lines.append("\t".join(values) + "\n")

            out.writelines(lines)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the TSV output file.",
            [("path", display_path(output_tsv))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the TSV output file.",
            [("path", display_path(output_tsv)), ("detail", exc)],
        ) from exc


def write_csv_export(
    rows,
    output_csv,
    precision=0,
    columns=DEFAULT_TSV_COLUMNS,
    time_header=DEFAULT_TIME_HEADER,
    label_header=DEFAULT_LABEL_HEADER,
    include_heading_row=True,
):
    """Replace a comma-separated export mirroring TSV field selection and headings.

    The CSV writer handles quotes, commas, and embedded newlines in field values;
    ``newline=""`` prevents platform newline translation from interfering with it.
    Values still come from ``tsv_value``, preserving shared numeric formatting and
    blank unknown neighbor fields. This is separate from Audition's tab-delimited
    marker format despite that format's conventional .csv extension.

    The parent must already exist. The destination is opened directly and replaced,
    not staged atomically; expected file errors become ``LocatorToolError``.
    """
    ensure_parent_directory(output_csv)

    try:
        with output_csv.open("w", encoding="utf-8", newline="") as out:
            # Let the CSV library escape commas, quotes, and line breaks. Reusing
            # tsv_value controls cell contents without inheriting TSV's raw tab joining.
            writer = csv.writer(out, lineterminator="\n")

            if include_heading_row:
                writer.writerow(
                    [
                        column_header(column, time_header, label_header)
                        for column in columns
                    ]
                )

            for row in rows:
                writer.writerow(
                    [
                        tsv_value(row, column, precision=precision)
                        for column in columns
                    ]
                )
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the CSV output file.",
            [("path", display_path(output_csv))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the CSV output file.",
            [("path", display_path(output_csv)), ("detail", exc)],
        ) from exc


def write_mixcloud_tracklist(rows, mixcloud_path):
    """Replace a Mixcloud paste-style tracklist with whole-second display times.

    Each row is written as ``MM:SS Track Name`` using ``output_seconds`` and the
    precision-zero ceiling behavior in ``format_timestamp``. Table precision and
    selected metadata columns have no effect on this fixed format. Locator labels
    are inserted as stored in the export row without extra line-break cleanup.
    The parent directory must exist; expected file errors become ``LocatorToolError``.
    """
    ensure_parent_directory(mixcloud_path)

    try:
        with mixcloud_path.open("w", encoding="utf-8") as out:
            lines = []

            for row in rows:
                timestamp = format_timestamp(row.output_seconds, precision=0)
                lines.append(f"{timestamp} {row.name}\n")

            out.writelines(lines)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the Mixcloud output file.",
            [("path", display_path(mixcloud_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the Mixcloud output file.",
            [("path", display_path(mixcloud_path)), ("detail", exc)],
        ) from exc


def write_audition_markers(rows, audition_path):
    """Replace an Adobe Audition marker table with one point marker per locator.

    The .csv filename convention uses tab-separated cells and a fixed heading order.
    The CSV module quotes cells as needed. Start times come from normalized/offset
    ``output_seconds``, formatted in integer milliseconds. Every duration is zero and
    every type is Cue: the optional locator section duration does not turn these
    point markers into ranges. Expected file errors become ``LocatorToolError``;
    the parent directory must already exist.
    """
    ensure_parent_directory(audition_path)

    try:
        with audition_path.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(
                out,
                delimiter="\t",
                lineterminator="\n",
            )
            # Audition expects this fixed six-column schema, not the user's
            # optional metadata selection used by ordinary table exports.
            writer.writerow(AUDITION_MARKER_HEADERS)

            for row in rows:
                writer.writerow(
                    (
                        row.name,
                        format_audition_time(row.output_seconds),
                        AUDITION_ZERO_DURATION,
                        AUDITION_TIME_FORMAT,
                        AUDITION_MARKER_TYPE,
                        "",
                    )
                )
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the Adobe Audition marker file.",
            [("path", display_path(audition_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the Adobe Audition marker file.",
            [("path", display_path(audition_path)), ("detail", exc)],
        ) from exc


def write_reaper_markers(rows, reaper_path):
    """Replace a REAPER Region/Marker Manager CSV with point-marker rows.

    ``M``-prefixed IDs identify markers; ``R`` would identify regions. IDs are newly
    assigned from this export's order and are not Live locator identities or shifted
    track numbers. Names are made single-line, start times use output seconds, and
    End/Length remain blank even when a row has a computed section duration.
    The parent must exist; expected file errors become ``LocatorToolError``.
    """
    ensure_parent_directory(reaper_path)

    try:
        with reaper_path.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, lineterminator="\n")
            writer.writerow(REAPER_MARKER_HEADERS)

            # M-prefixed IDs describe point markers. These export-local IDs are
            # independent of Live locator IDs and the optional track-number offset.
            for index, row in enumerate(rows, start=1):
                writer.writerow(
                    (
                        f"M{index}",
                        single_line_text(row.name),
                        format_reaper_time(row.output_seconds),
                        "",
                        "",
                    )
                )
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the REAPER marker CSV file.",
            [("path", display_path(reaper_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the REAPER marker CSV file.",
            [("path", display_path(reaper_path)), ("detail", exc)],
        ) from exc


def write_webvtt_chapters(rows, webvtt_path):
    """Replace a WebVTT chapter file with timed cues derived from locator points.

    Cue starts use normalized/offset seconds clamped at zero. A following locator
    supplies the end only when its output time is strictly later than that clamped
    start. Otherwise a one-second fallback is used, including for the final locator,
    duplicates, and some negative-offset cases. Cues may consequently overlap; the
    fallback is a syntactic duration, not a measured rendered-media ending.

    Text is made single-line and the cue arrow token is neutralized. This format's
    fallback does not fill unknown ``duration_seconds`` metadata in other exports.
    The parent must exist; expected file errors become ``LocatorToolError``.
    """
    ensure_parent_directory(webvtt_path)

    try:
        with webvtt_path.open("w", encoding="utf-8") as out:
            lines = ["WEBVTT\n", "\n"]

            for index, row in enumerate(rows):
                start_seconds = max(0.0, row.output_seconds)

                # Compare against the clamped cue start, not merely against the raw
                # current locator. A duplicate or negative-offset next point may not provide
                # a usable end, in which case the fixed fallback below is intentional.
                next_row_starts_later = (
                    index + 1 < len(rows)
                    and rows[index + 1].output_seconds > start_seconds
                )

                if next_row_starts_later:
                    end_seconds = rows[index + 1].output_seconds
                else:
                    end_seconds = start_seconds + WEBVTT_FINAL_CUE_SECONDS

                cue_text = webvtt_cue_text(row.name) or f"Locator {index + 1}"
                lines.extend(
                    [
                        (
                            f"{format_webvtt_time(start_seconds)} --> "
                            f"{format_webvtt_time(end_seconds)}\n"
                        ),
                        f"{cue_text}\n",
                        "\n",
                    ]
                )

            out.writelines(lines)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the WebVTT output file.",
            [("path", display_path(webvtt_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the WebVTT output file.",
            [("path", display_path(webvtt_path)), ("detail", exc)],
        ) from exc


def write_cue_sheet(rows, cue_path, als_path, cue_audio=None):
    """Replace a CUE sheet with audio-track indexes at locator output times.

    The FILE line uses ``cue_audio`` or an input-stem .wav placeholder; no referenced
    audio is opened, validated, or rendered. The FILE type remains WAVE. Names are
    quoted through ``cue_quoted_text``, and starts are rounded onto the 75-frame CUE
    grid after negative display times clamp to zero.

    Track numbers start at one for this format independently of row.track_number.
    The caller must select a usable rendered-audio reference and any downstream
    format limits; this writer emits one track for every supplied row. Expected file
    errors become ``LocatorToolError``, and the parent must already exist.
    """
    ensure_parent_directory(cue_path)

    # This is a filename reference only; the script has no rendered audio
    # length or encoding information with which to validate the chosen file.
    cue_audio_name = cue_audio or (
        f"{Path(als_path).stem}{CUE_DEFAULT_AUDIO_SUFFIX}"
    )
    cue_title = Path(als_path).stem

    try:
        with cue_path.open("w", encoding="utf-8") as out:
            lines = [
                f"TITLE {cue_quoted_text(cue_title)}\n",
                f"FILE {cue_quoted_text(cue_audio_name)} WAVE\n",
            ]

            for index, row in enumerate(rows, start=1):
                track_title = row.name or f"Track {index:02d}"
                lines.extend(
                    [
                        f"  TRACK {index:02d} AUDIO\n",
                        f"    TITLE {cue_quoted_text(track_title)}\n",
                        f"    INDEX 01 {format_cue_time(row.output_seconds)}\n",
                    ]
                )

            out.writelines(lines)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the CUE sheet.",
            [("path", display_path(cue_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the CUE sheet.",
            [("path", display_path(cue_path)), ("detail", exc)],
        ) from exc


def write_markdown_report(
    rows,
    markdown_path,
    columns,
    als_path,
    precision=0,
    time_header=DEFAULT_TIME_HEADER,
    label_header=DEFAULT_LABEL_HEADER,
):
    """Replace a locator report with a source summary and selected-field table.

    The source is shown by filename only; JSON records the absolute input path.
    Headings are always emitted, regardless of the CLI's heading suppression for
    TSV/CSV. Fields use the shared text serializer, then Markdown escaping preserves
    pipes, backslashes, and multi-line labels as readable single table cells.
    The parent must exist; expected file errors become ``LocatorToolError``.
    """
    ensure_parent_directory(markdown_path)

    # Markdown tables always need their heading/separator rows. Keep this
    # separate from the optional heading behavior of machine-readable tables.
    headings = [
        column_header(column, time_header, label_header)
        for column in columns
    ]
    separator = ["---" for _column in columns]

    try:
        with markdown_path.open("w", encoding="utf-8") as out:
            lines = [
                "# Locator Export\n",
                "\n",
                f"- Source: `{Path(als_path).name}`\n",
                f"- Locators: `{len(rows)}`\n",
                f"- Generated by: `{SCRIPT_NAME}`\n",
                "\n",
                (
                    "| "
                    + " | ".join(markdown_table_cell(item) for item in headings)
                    + " |\n"
                ),
                "| " + " | ".join(separator) + " |\n",
            ]

            for row in rows:
                values = [
                    tsv_value(row, column, precision=precision)
                    for column in columns
                ]
                lines.append(
                    "| "
                    + " | ".join(markdown_table_cell(value) for value in values)
                    + " |\n"
                )

            out.writelines(lines)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the Markdown output file.",
            [("path", display_path(markdown_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the Markdown output file.",
            [("path", display_path(markdown_path)), ("detail", exc)],
        ) from exc


def write_midi_markers(
    rows,
    midi_path,
    tempo_events=(),
    time_signature_events=(),
    include_timing_map=False,
    track_name=None,
):
    """Replace a format-0 Standard MIDI file with one track of locator meta events.

    Source absolute quarter-note beats become 480-tick positions. Text-export
    normalization, display precision, and ``add_offset`` do not move these events;
    negative source positions clamp to tick zero. Marker labels use UTF-8 and are
    made single-line. An optional track name distinguishes DAW presets without
    changing the file format or marker semantics.

    When requested, normalized tempo and meter endpoints are written in the same
    track before markers at equal ticks. Tempo ramps are not subdivided into many
    small tempo events: a MIDI host interpreting endpoints as step changes need not
    reproduce the continuous ramp timing used by text exports.

    Events are sorted in absolute time before conversion to MIDI delta ticks. The
    complete track is built in memory so its byte length can be included in the
    chunk header. The parent must exist; expected file errors become
    ``LocatorToolError``. Supplied events must satisfy the payload helpers' contracts.
    """
    ensure_parent_directory(midi_path)

    try:
        # Build the track payload first because the MTrk header needs its final
        # byte length. Context-managed file output occurs only after serialization.
        track_events = bytearray()
        if track_name is None:
            track_name = (
                "Ableton Live Locator Timing Map"
                if include_timing_map
                else "Ableton Live Locators"
            )
        track_events.extend(
            midi_meta_event(
                0,
                MIDI_TRACK_NAME_META_TYPE,
                midi_text_payload(track_name),
            )
        )

        # Schedule absolute ticks first. Priorities 10/20/30 place tempo, meter,
        # and then marker events at equal times, while stable sorting keeps ties in
        # source order within a category.
        scheduled_events = []

        if include_timing_map:
            for beat, bpm in tempo_events:
                scheduled_events.append(
                    (
                        midi_tick_for_beat(beat),
                        10,
                        MIDI_TEMPO_META_TYPE,
                        midi_tempo_payload(bpm),
                    )
                )

            for signature_event in time_signature_events:
                scheduled_events.append(
                    (
                        midi_tick_for_beat(signature_event.beat),
                        20,
                        MIDI_TIME_SIGNATURE_META_TYPE,
                        midi_time_signature_payload(signature_event),
                    )
                )

        # Use source beats even if callers supplied rows ordered for a text
        # export. Normalized seconds and user offsets do not define MIDI positions.
        sorted_rows = sorted(rows, key=lambda item: item.absolute_beats)

        for index, row in enumerate(sorted_rows, start=1):
            marker_name = row.name or f"Locator {index}"
            scheduled_events.append(
                (
                    midi_tick_for_beat(row.absolute_beats),
                    30,
                    MIDI_MARKER_META_TYPE,
                    midi_text_payload(marker_name),
                )
            )

        scheduled_events.sort(key=lambda item: (item[0], item[1]))
        previous_tick = 0

        # Convert the ordered absolute schedule to per-event delta ticks only
        # now. Sorting events after delta conversion would corrupt their timing.
        for tick, _priority, meta_type, payload in scheduled_events:
            delta_ticks = max(0, tick - previous_tick)
            previous_tick = tick
            track_events.extend(
                midi_meta_event(
                    delta_ticks,
                    meta_type,
                    payload,
                )
            )

        track_events.extend(
            midi_meta_event(0, MIDI_END_OF_TRACK_META_TYPE)
        )

        # SMF format 0 stores exactly one track. Header and track byte lengths
        # are big-endian fields and must count encoded bytes, including meta events.
        header_chunk = b"".join(
            (
                b"MThd",
                (6).to_bytes(4, byteorder="big"),
                MIDI_FORMAT_SINGLE_TRACK.to_bytes(2, byteorder="big"),
                MIDI_TRACK_COUNT.to_bytes(2, byteorder="big"),
                MIDI_TICKS_PER_QUARTER_NOTE.to_bytes(2, byteorder="big"),
            )
        )
        track_chunk = b"".join(
            (
                b"MTrk",
                len(track_events).to_bytes(4, byteorder="big"),
                bytes(track_events),
            )
        )

        with midi_path.open("wb") as out:
            out.write(header_chunk)
            out.write(track_chunk)
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the MIDI output file.",
            [("path", display_path(midi_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the MIDI output file.",
            [("path", display_path(midi_path)), ("detail", exc)],
        ) from exc


def build_json_payload(rows, columns, als_path, precision=0):
    """Construct selected JSON fields and export provenance without writing a file.

    The payload records the absolute input path, script identity/version, selected
    column order, and one object per supplied row. ``json_value`` controls native
    numbers and nulls. The payload is newly allocated, so subsequent formatting
    choices can serialize it compactly or prettily without changing row objects.
    """
    return {
        "generated_by": SCRIPT_NAME,
        "version": SCRIPT_VERSION,
        "source_file": display_path(als_path),
        "columns": list(columns),
        "locators": [
            {
                column: json_value(row, column, precision=precision)
                for column in columns
            }
            for row in rows
        ],
    }


def write_json_export(
    rows,
    json_path,
    columns,
    als_path,
    precision=0,
    json_format="pretty",
):
    """Replace a UTF-8 JSON export using compact or indented presentation.

    Both modes preserve Unicode labels directly and end with a newline; they contain
    the same selected fields and values from ``build_json_payload``. Any format name
    other than ``compact`` takes the pretty branch; CLI choices restrict callers to
    the two supported spellings. The parent must exist, and expected file errors
    become ``LocatorToolError`` after context-manager cleanup.
    """
    ensure_parent_directory(json_path)
    payload = build_json_payload(
        rows,
        columns,
        als_path,
        precision=precision,
    )

    # Presentation is the only difference between these modes. Unicode
    # labels remain readable in both; no fields or precision rules change.
    if json_format == "compact":
        dump_options = {
            "ensure_ascii": False,
            "separators": (",", ":"),
        }
    else:
        dump_options = {
            "ensure_ascii": False,
            "indent": 2,
        }

    try:
        with json_path.open("w", encoding="utf-8") as out:
            json.dump(payload, out, **dump_options)
            out.write("\n")
    except PermissionError as exc:
        raise LocatorToolError(
            "Permission denied while writing the JSON output file.",
            [("path", display_path(json_path))],
        ) from exc
    except OSError as exc:
        raise LocatorToolError(
            "Unable to write the JSON output file.",
            [("path", display_path(json_path)), ("detail", exc)],
        ) from exc


def normalize_column_name(raw_column_name):
    """Resolve one CLI column spelling to a validated canonical field name.

    Whitespace, case, and hyphen/underscore differences are normalized before alias
    lookup. Unknown names raise ``LocatorToolError`` with the currently available
    field list, so table and JSON writers can assume valid names after selection.
    """
    normalized = raw_column_name.strip().lower().replace("-", "_")
    normalized = COLUMN_ALIASES.get(normalized, normalized)

    if normalized not in ALL_TSV_COLUMNS:
        valid_names = ", ".join(ALL_TSV_COLUMNS)
        raise LocatorToolError(
            "Unknown export column requested.",
            [
                ("column", raw_column_name),
                ("valid", valid_names),
            ],
        )

    return normalized


def dedupe_columns(columns):
    """Return an immutable column sequence preserving each field's first occurrence.

    The set accelerates membership checks while the list retains the user's chosen
    order. A plain set return would reorder exported columns and break header/data
    alignment expectations shared by all table-oriented writers.
    """
    seen = set()
    deduped = []

    for column in columns:
        if column not in seen:
            deduped.append(column)
            seen.add(column)

    return tuple(deduped)


def parse_column_list(raw_columns):
    """Resolve comma-separated export columns while preserving requested order.

    ``None`` selects the two-column default. Tokens named ``default`` and ``all``
    expand inline to their built-in sequences; normal tokens go through alias
    validation. Empty comma-separated tokens are ignored, but a list containing no
    actual selection raises ``LocatorToolError``. Duplicates are removed only after
    expansion so the first occurrence determines each column's final position.
    """
    if raw_columns is None:
        return DEFAULT_TSV_COLUMNS

    columns = []

    for raw_column in raw_columns.split(","):
        token = raw_column.strip()

        # Ignore empty slots in a mixed list, but reject an entirely empty
        # selection after expansion so exporters cannot silently emit empty rows.
        if not token:
            continue

        normalized = token.lower().replace("-", "_")

        if normalized == "default":
            columns.extend(DEFAULT_TSV_COLUMNS)
        elif normalized == "all":
            columns.extend(ALL_TSV_COLUMNS)
        else:
            columns.append(normalize_column_name(token))

    if not columns:
        raise LocatorToolError(
            "No export columns were selected.",
            [("columns", raw_columns)],
        )

    return dedupe_columns(columns)


def selected_columns_from_args(args):
    """Resolve explicit column order, all-column override, and appended include flags.

    ``--all-columns`` replaces the explicit list. Individual ``--include-*`` flags
    then append fields in ``OPTIONAL_TSV_COLUMNS`` order, and the first occurrence
    wins during deduplication. Library callers constructing a Namespace must supply
    the include attribute for every optional column, just as ``parse_args`` does.
    """
    columns = list(parse_column_list(args.columns))

    # The all-column switch is an override, not an expansion at an arbitrary
    # position inside --columns. Include flags still append afterward.
    if args.all_columns:
        columns = list(ALL_TSV_COLUMNS)

    include_flag_columns = [
        column
        for column in OPTIONAL_TSV_COLUMNS
        if getattr(args, f"include_{column}")
    ]

    return dedupe_columns([*columns, *include_flag_columns])


def parse_args():
    """Parse CLI options and reject contradictory or out-of-range combinations.

    This function owns command-line defaults and convenience-flag attributes used
    by ``run``. Timestamp precision must be nonnegative; export numbering can start
    at zero via offset -1 but cannot start negative. CUE audio names and optional
    MIDI timing maps require their corresponding output file options.

    Invalid arguments exit with code 2 through ``LocatorArgumentParser.error``.
    No set is opened here; column alias validation and path resolution happen in
    ``run``, which direct callers must account for when supplying a Namespace.
    """
    parser = LocatorArgumentParser(
        description="Extract Ableton locators to TSV with tempo-ramp-aware timing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/extract_locators.py song.als\n"
            "  python3 src/extract_locators.py song.als --output=locators.tsv\n"
            "  python3 src/extract_locators.py song.als --time-header=TIME --label-header=LABEL\n"
            "  python3 src/extract_locators.py song.als --no-heading-row\n"
            "  python3 src/extract_locators.py song.als --mixcloud=mixcloud.txt\n"
            "  python3 src/extract_locators.py song.als --csv=locators.csv\n"
            "  python3 src/extract_locators.py song.als --audition=audition_markers.csv\n"
            "  python3 src/extract_locators.py song.als --webvtt=chapters.vtt\n"
            "  python3 src/extract_locators.py song.als --cue=tracks.cue --cue-audio=render.wav\n"
            "  python3 src/extract_locators.py song.als --columns=all --markdown=locators.md\n"
            "  python3 src/extract_locators.py song.als --reaper=markers.csv\n"
            "  python3 src/extract_locators.py song.als --midi=markers.mid\n"
            "  python3 src/extract_locators.py song.als --midi=markers.mid --midi-timing-map\n"
            "  python3 src/extract_locators.py song.als --logic-midi=logic_markers.mid\n"
            "  python3 src/extract_locators.py song.als --pro-tools-midi=pro_tools_markers.mid\n"
            "  python3 src/extract_locators.py song.als --cubase-midi=cubase_markers.mid\n"
            "  python3 src/extract_locators.py song.als --nuendo-midi=nuendo_markers.mid\n"
            "  python3 src/extract_locators.py song.als --columns=all --json=locators.json\n"
            "  python3 src/extract_locators.py song.als --json=locators.json --json-format=compact\n"
            "  python3 src/extract_locators.py song.als --add-offset=27 --strip-keys --output=locators.tsv --mixcloud=mixcloud.txt --csv=locators.csv --audition=audition_markers.csv --webvtt=chapters.vtt --cue=tracks.cue --markdown=locators.md --reaper=markers.csv --midi=markers.mid"
        ),
    )

    # The parser declares all Namespace attributes consumed by run, including
    # convenience booleans for every optional metadata field. Shared field lists
    # and their corresponding --include options must stay aligned.
    parser.add_argument(
        "als_path",
        help="Path to the Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )

    parser.add_argument(
        "--add-offset",
        type=float,
        default=0.0,
        help="Add this many seconds to each locator position. Fractional values are accepted.",
    )

    parser.add_argument(
        "--precision",
        type=int,
        default=0,
        help="Decimal places to show in the TSV seconds field. Default: 0.",
    )

    parser.add_argument(
        "--strip-keys",
        action="store_true",
        help="Remove leading musical keys in parentheses from locator names, such as (B), (D#), (D♯), (Gb), or (G♭).",
    )

    parser.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="Output TSV path. Default: <input filename>.txt in the current directory.",
    )

    parser.add_argument(
        "--time-header",
        metavar="LABEL",
        help=f"First TSV column heading. Default: {DEFAULT_TIME_HEADER}.",
    )

    parser.add_argument(
        "--label-header",
        metavar="LABEL",
        help=f"Second TSV column heading. Default: {DEFAULT_LABEL_HEADER}.",
    )

    parser.add_argument(
        "--no-heading-row",
        "--no-header",
        action="store_true",
        help="Omit the TSV heading row entirely.",
    )

    parser.add_argument(
        "--columns",
        metavar="LIST",
        help=(
            "Comma-separated TSV/JSON columns. Default: time,label. "
            "Use all to include every column."
        ),
    )

    parser.add_argument(
        "--all-columns",
        action="store_true",
        help="Include every available TSV/JSON column.",
    )

    parser.add_argument(
        "--include-tempo",
        action="store_true",
        help="Add the current tempo in BPM to TSV/JSON output.",
    )

    parser.add_argument(
        "--include-song-position",
        action="store_true",
        help="Add the current bar.beat.sixteenth position to TSV/JSON output.",
    )

    parser.add_argument(
        "--include-time-signature",
        action="store_true",
        help="Add the current time signature to TSV/JSON output.",
    )

    parser.add_argument(
        "--include-absolute-seconds",
        action="store_true",
        help="Add elapsed seconds from the beginning of the session.",
    )

    parser.add_argument(
        "--include-normalized-seconds",
        action="store_true",
        help="Add normalized seconds before user offset is applied.",
    )

    parser.add_argument(
        "--include-absolute-beats",
        action="store_true",
        help="Add the raw Ableton beat position.",
    )

    parser.add_argument(
        "--include-bar-number",
        action="store_true",
        help="Add the current bar number.",
    )

    parser.add_argument(
        "--include-time-signature-section-start",
        action="store_true",
        help="Add the song position where the current time signature began.",
    )

    parser.add_argument(
        "--include-locator-id",
        action="store_true",
        help="Add the Ableton locator ID.",
    )

    parser.add_argument(
        "--include-track-number",
        action="store_true",
        help="Add a sequential track number after sorting locators by time.",
    )

    parser.add_argument(
        "--track-number-offset",
        type=int,
        default=0,
        help="Offset track numbers. Use 4 to start at 5, or -1 to start at 0.",
    )

    parser.add_argument(
        "--include-duration-seconds", action="store_true",
        help="Add tempo-aware seconds until the next locator; blank for the last locator.",
    )
    parser.add_argument(
        "--include-next-locator", action="store_true",
        help="Add the next exported locator label; blank for the last locator.",
    )
    parser.add_argument(
        "--include-since-previous-seconds", action="store_true",
        help="Add tempo-aware seconds since the previous locator; blank for the first.",
    )

    parser.add_argument(
        "-m",
        "--mixcloud",
        metavar="PATH",
        help="Also write a Mixcloud-compatible tracklist to PATH.",
    )

    parser.add_argument(
        "--csv",
        metavar="PATH",
        help="Also write a normal comma-separated CSV export to PATH.",
    )

    parser.add_argument(
        "-a",
        "--audition",
        metavar="PATH",
        help=(
            "Also write an Adobe Audition marker import file to PATH. "
            "Use a .csv filename; the contents are tab-separated marker rows."
        ),
    )

    parser.add_argument(
        "--webvtt",
        metavar="PATH",
        help="Also write WebVTT chapter cues to PATH.",
    )

    parser.add_argument(
        "--cue",
        metavar="PATH",
        help="Also write a CUE sheet to PATH.",
    )

    parser.add_argument(
        "--cue-audio",
        metavar="PATH",
        help="Audio filename to use in the CUE sheet FILE line. Requires --cue.",
    )

    parser.add_argument(
        "--markdown",
        metavar="PATH",
        help="Also write a Markdown locator report to PATH.",
    )

    parser.add_argument(
        "--reaper",
        metavar="PATH",
        help="Also write a REAPER Region/Marker Manager marker CSV file to PATH.",
    )

    parser.add_argument(
        "--midi",
        metavar="PATH",
        help="Also write a Standard MIDI file with locator marker events to PATH.",
    )

    parser.add_argument(
        "--midi-timing-map",
        action="store_true",
        help="Add tempo and time-signature meta events to the Standard MIDI export. Requires --midi.",
    )

    parser.add_argument(
        "--logic-midi",
        metavar="PATH",
        help="Also write a Logic Pro Standard MIDI marker map with tempo and time-signature events to PATH.",
    )

    parser.add_argument(
        "--pro-tools-midi",
        metavar="PATH",
        help="Also write a Pro Tools Standard MIDI marker map with tempo and time-signature events to PATH.",
    )

    parser.add_argument(
        "--cubase-midi",
        metavar="PATH",
        help="Also write a Cubase Standard MIDI marker map with tempo and time-signature events to PATH.",
    )

    parser.add_argument(
        "--nuendo-midi",
        metavar="PATH",
        help="Also write a Nuendo Standard MIDI marker map with tempo and time-signature events to PATH.",
    )

    parser.add_argument(
        "-j",
        "--json",
        metavar="PATH",
        help="Also write a JSON locator export to PATH.",
    )

    parser.add_argument(
        "--json-format",
        choices=("pretty", "compact"),
        default="pretty",
        help="JSON formatting style. Default: pretty.",
    )

    # Validate combinations after argparse has supplied every default.
    # These checks precede all file I/O and use the CLI's usage-error exit path.
    args = parser.parse_args()

    if args.precision < 0:
        parser.error("--precision must be 0 or greater")

    if args.track_number_offset < -1:
        parser.error("--track-number-offset only accepts -1 or greater")

    if args.no_heading_row and (
        args.time_header is not None or args.label_header is not None
    ):
        parser.error(
            "--no-heading-row cannot be combined with --time-header or --label-header"
        )

    if args.cue_audio is not None and args.cue is None:
        parser.error("--cue-audio requires --cue")

    if args.midi_timing_map and args.midi is None:
        parser.error("--midi-timing-map requires --midi")

    return args


def run(args):
    """Resolve paths, extract once, and write the requested locator exports in order.

    ``args`` must provide the Namespace contract from ``parse_args``. The default
    TSV is always written for a nonempty extraction, followed by requested CSV,
    Mixcloud, Audition, WebVTT, CUE, Markdown, REAPER, generic MIDI, DAW MIDI presets,
    and JSON outputs. Each format receives the same immutable row values.

    No-locator input is a successful early return and creates no export files.
    Writers replace files directly; this is not an all-or-nothing bundle. A later
    failure propagates as ``LocatorToolError`` and leaves previously written files
    in place. Output path collisions, including collisions with the input set, are not checked
    here. Callers must choose destinations distinct from the input and from one
    another when they intend to retain every source and output.

    The returned dictionary contains status, terminal color, ordered report rows,
    and an exit code. ``main`` prints it; library callers can inspect it without
    capturing terminal output. Reported elapsed time starts after path/column setup
    and includes parsing plus all requested writes.
    """
    # Resolve every requested path before opening the input. The mandatory
    # TSV defaults to the current directory; optional outputs remain absent
    # unless selected. CUE audio text is a reference, not an opened input.
    als_path = user_path(args.als_path)
    output_path = user_path(args.output) if args.output else default_output_path(als_path)
    mixcloud_path = user_path(args.mixcloud) if args.mixcloud else None
    csv_path = user_path(args.csv) if args.csv else None
    audition_path = user_path(args.audition) if args.audition else None
    webvtt_path = user_path(args.webvtt) if args.webvtt else None
    cue_path = user_path(args.cue) if args.cue else None
    cue_audio = str(Path(args.cue_audio).expanduser()) if args.cue_audio else None
    markdown_path = user_path(args.markdown) if args.markdown else None
    reaper_path = user_path(args.reaper) if args.reaper else None
    midi_path = user_path(args.midi) if args.midi else None
    daw_midi_outputs = [
        (user_path(getattr(args, option_name)), track_name)
        for option_name, track_name in DAW_MIDI_PRESETS
        if getattr(args, option_name)
    ]
    json_path = user_path(args.json) if args.json else None
    columns = selected_columns_from_args(args)

    started_at = time.perf_counter()

    # This is the only ALS read in a normal locator export, regardless of
    # how many output formats follow. MIDI timing maps reuse this result too.
    extraction = extract_locator_data(
        als_path,
        add_offset=args.add_offset,
        strip_keys=args.strip_keys,
        track_number_offset=args.track_number_offset,
    )
    locator_rows = extraction.rows

    # An empty locator set is a valid result. Return before any writer so
    # existing destination files are not replaced with empty exports.
    if not locator_rows:
        return {
            "status": "no locators",
            "status_color": FG_YELLOW,
            "rows": [
                ("input", display_path(als_path)),
                ("locators", 0),
                ("elapsed", format_elapsed(started_at)),
            ],
            "exit_code": 0,
        }

    time_header = (
        args.time_header
        if args.time_header is not None
        else DEFAULT_TIME_HEADER
    )
    label_header = (
        args.label_header
        if args.label_header is not None
        else DEFAULT_LABEL_HEADER
    )
    include_heading_row = not args.no_heading_row

    # Write the mandatory table first. Optional writers below run in this
    # fixed order and each add a report entry only after they finish successfully.
    write_tsv(
        locator_rows,
        output_tsv=output_path,
        precision=args.precision,
        columns=columns,
        time_header=time_header,
        label_header=label_header,
        include_heading_row=include_heading_row,
    )

    rows = [
        ("input", display_path(als_path)),
        ("locators", len(locator_rows)),
        ("output", display_path(output_path)),
    ]

    if csv_path:
        write_csv_export(
            locator_rows,
            output_csv=csv_path,
            precision=args.precision,
            columns=columns,
            time_header=time_header,
            label_header=label_header,
            include_heading_row=include_heading_row,
        )
        rows.append(("output", display_path(csv_path)))

    if mixcloud_path:
        write_mixcloud_tracklist(locator_rows, mixcloud_path=mixcloud_path)
        rows.append(("output", display_path(mixcloud_path)))

    if audition_path:
        write_audition_markers(locator_rows, audition_path=audition_path)
        rows.append(("output", display_path(audition_path)))

    if webvtt_path:
        write_webvtt_chapters(locator_rows, webvtt_path=webvtt_path)
        rows.append(("output", display_path(webvtt_path)))

    if cue_path:
        write_cue_sheet(
            locator_rows,
            cue_path=cue_path,
            als_path=als_path,
            cue_audio=cue_audio,
        )
        rows.append(("output", display_path(cue_path)))

    if markdown_path:
        write_markdown_report(
            locator_rows,
            markdown_path=markdown_path,
            columns=columns,
            als_path=als_path,
            precision=args.precision,
            time_header=time_header,
            label_header=label_header,
        )
        rows.append(("output", display_path(markdown_path)))

    if reaper_path:
        write_reaper_markers(locator_rows, reaper_path=reaper_path)
        rows.append(("output", display_path(reaper_path)))

    if midi_path:
        write_midi_markers(
            locator_rows,
            midi_path=midi_path,
            tempo_events=extraction.tempo_events,
            time_signature_events=extraction.time_signature_events,
            include_timing_map=args.midi_timing_map,
        )
        rows.append(("output", display_path(midi_path)))

    # DAW presets share the Standard MIDI implementation. Their only
    # preset-specific value is the track name; each always includes the timing map.
    for daw_midi_path, track_name in daw_midi_outputs:
        write_midi_markers(
            locator_rows,
            midi_path=daw_midi_path,
            tempo_events=extraction.tempo_events,
            time_signature_events=extraction.time_signature_events,
            include_timing_map=True,
            track_name=track_name,
        )
        rows.append(("output", display_path(daw_midi_path)))

    if json_path:
        write_json_export(
            locator_rows,
            json_path=json_path,
            columns=columns,
            als_path=als_path,
            precision=args.precision,
            json_format=args.json_format,
        )
        rows.append(("output", display_path(json_path)))

    rows.append(("elapsed", format_elapsed(started_at)))

    return {
        "status": "complete",
        "status_color": FG_GREEN,
        "rows": rows,
        "exit_code": 0,
    }


def main():
    """Run the command-line lifecycle and terminate with a conventional exit code.

    Argument validation occurs first and may exit with code 2. Expected extraction
    or output errors are reported to stderr and exit with code 1; successful and
    no-locator results are printed to stdout and use the workflow's code 0. The
    ``__main__`` guard below prevents this process-exit behavior on library imports.
    """
    args = parse_args()

    try:
        result = run(args)
    # Only expected tool errors become the compact user-facing failure.
    # Usage errors have already exited from parse_args; unexpected exceptions
    # remain visible rather than being disguised as ordinary input failures.
    except LocatorToolError as exc:
        print_report(
            "error",
            [("problem", exc.problem), *exc.details],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        raise SystemExit(1) from exc

    print_report(
        result["status"],
        result["rows"],
        status_color=result["status_color"],
    )
    raise SystemExit(result["exit_code"])


if __name__ == "__main__":
    main()
