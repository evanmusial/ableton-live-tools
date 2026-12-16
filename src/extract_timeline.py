#!/usr/bin/env python3

"""
Export a precise event timeline from an Ableton arrangement.

The parser streams gzip-compressed or plain ALS XML and combines tempo ramps,
time signatures, session and clip keys, locators, clip boundaries, optional
grids, and detected song end into one ordered timeline. Wall-clock positions and
sample indexes are derived from the normalized tempo map after parsing.

See ``docs/Extract Timeline.md`` for CLI and timing-model documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International

Reading order for a new maintainer:
1. ``run`` translates command-line choices into an ``extract_timeline`` call.
2. ``build_parse_options`` decides what the streaming parser must retain.
3. ``parse_als_timeline_data`` reads XML and optionally inspects local audio.
4. ``extract_timeline`` normalizes timing maps, builds event families, sorts
   them, and returns events plus shared metadata to the writers.

An ALS file is a Live Set saved as XML, usually inside a gzip stream. A beat
in this module always means a quarter note; displayed beats in 6/8 or other
signatures have a different size. Wall seconds use the absolute session
origin, unlike the earliest-locator normalization in ``extract_locators.py``.
The two tools implement related timing math independently, so their helper
and CLI cross-checks must agree when either implementation changes.

This module is synchronous: parsing, filesystem checks, audio-header reads,
and exports run on the calling thread. Expat callbacks retain selected
records and container state, not a complete XML tree. Output events are
materialized in memory after parsing; a dense generated beat grid can still
produce many rows even though XML parsing itself is streamed.
"""

import argparse
import bisect
import csv
from dataclasses import dataclass, field
import gzip
import json
import math
import os
from pathlib import Path
import struct
import sys
import time
from typing import NamedTuple, Optional
import xml.parsers.expat as expat
import zlib


SCRIPT_NAME = "extract_timeline.py"
SCRIPT_VERSION = "2026.12.16-r2"
REPORT_TITLE = "Timeline Extraction Results"

# Defaults supply usable maps when an ALS has no corresponding automation.
# The pointee IDs identify observed serialized parameters, not public Live API
# property names. A beat here is always a quarter note, regardless of meter.
DEFAULT_BPM = 120.0
DEFAULT_PRECISION = 6
DEFAULT_TIME_SIGNATURE_VALUE = 201
TEMPO_AUTOMATION_POINTEE_ID = "8"
TIME_SIGNATURE_AUTOMATION_POINTEE_ID = "10"
TIME_SIGNATURE_DENOMINATORS = (1, 2, 4, 8, 16)

# The XML parser sees every ALS element. These are the only start tags that can
# affect timeline output, so the handler can return quickly for the many Ableton
# tags that do not influence tempo, signatures, keys, locators, clips, or media
# metadata. The full path is still tracked for all tags because interesting
# children rely on their parent context.
TIMELINE_XML_INTERESTING_TAGS = frozenset(
    (
        "Ableton",
        "AutomationEnvelope",
        "PointeeId",
        "FloatEvent",
        "EnumEvent",
        "Manual",
        "Root",
        "Name",
        "InKey",
        "Locator",
        "Time",
        "AudioClip",
        "MidiClip",
        "CurrentStart",
        "CurrentEnd",
        "IsInKey",
        "SampleRef",
        "FileRef",
        "DefaultSampleRate",
        "DefaultDuration",
        "Path",
        "RelativePath",
    )
)
TIMELINE_XML_INTERESTING_END_TAGS = frozenset(
    (
        "AutomationEnvelope",
        "Locator",
        "AudioClip",
        "MidiClip",
        "SampleRef",
        "FileRef",
    )
)

# Ableton stores scale roots as chromatic semitone indexes. The enharmonic
# spellings below follow a simple sharp-based display so output is stable across
# systems and shells.
ROOT_NOTE_NAMES = (
    "C",
    "C#",
    "D",
    "D#",
    "E",
    "F",
    "F#",
    "G",
    "G#",
    "A",
    "A#",
    "B",
)

# Live's scale-name integer is not documented as part of a public ALS file
# format. The first two IDs are common and useful enough to decode; unknown IDs
# are still exported as raw scale IDs instead of being guessed.
KNOWN_SCALE_NAMES = {
    0: "Major",
    1: "Minor",
}

# Only source-derived event families appear here. Generated bars and beats
# have a separate grid switch so selecting "all" does not create a dense grid.
ALL_EVENT_TYPES = (
    "tempo",
    "tempo_ramp",
    "time_signature",
    "key",
    "locator",
    "clip_start",
    "clip_end",
    "song_end",
)

DEFAULT_EVENT_TYPES = ALL_EVENT_TYPES

# Priorities affect only rows sharing the same elapsed time and beat.
# A signature/tempo context row precedes markers and clips at that position;
# the final sequence field preserves otherwise equal rows without collapsing them.
EVENT_SORT_ORDER = {
    "time_signature": 10,
    "tempo": 20,
    "tempo_ramp": 21,
    "key": 30,
    "bar": 40,
    "beat": 41,
    "locator": 50,
    "clip_start": 60,
    "clip_end": 61,
    "song_end": 90,
}

# Canonical names are the external schema used by TSV/JSON and CLI aliases.
# Keep order stable for the default all-column export; headers are display labels,
# not alternate keys in the JSON events.
ALL_COLUMNS = (
    "wall_time",
    "wall_seconds",
    "sample_index",
    "event_type",
    "song_position",
    "absolute_beats",
    "tempo_bpm",
    "time_signature",
    "key",
    "name",
    "value",
    "event_id",
    "source",
    "source_path",
    "sample_rate",
    "bit_depth",
    "duration_seconds",
    "details",
)

DEFAULT_COLUMNS = ALL_COLUMNS

COLUMN_HEADERS = {
    "wall_time": "Wall Time",
    "wall_seconds": "Wall Seconds",
    "sample_index": "Sample Index",
    "event_type": "Event Type",
    "song_position": "Song Position",
    "absolute_beats": "Absolute Beats",
    "tempo_bpm": "Tempo (BPM)",
    "time_signature": "Time Signature",
    "key": "Key",
    "name": "Name",
    "value": "Value",
    "event_id": "Event ID",
    "source": "Source",
    "source_path": "Source Path",
    "sample_rate": "Sample Rate",
    "bit_depth": "Bit Depth",
    "duration_seconds": "Duration Seconds",
    "details": "Details",
}

COLUMN_ALIASES = {
    "time": "wall_time",
    "timestamp": "wall_time",
    "seconds": "wall_seconds",
    "wall": "wall_time",
    "wall_clock": "wall_time",
    "sample": "sample_index",
    "samples": "sample_index",
    "type": "event_type",
    "event": "event_type",
    "position": "song_position",
    "bar_beat": "song_position",
    "bar.beat": "song_position",
    "bar.beat.sixteenth": "song_position",
    "beat": "absolute_beats",
    "beats": "absolute_beats",
    "bpm": "tempo_bpm",
    "tempo": "tempo_bpm",
    "time_sig": "time_signature",
    "timesig": "time_signature",
    "signature": "time_signature",
    "id": "event_id",
    "path": "source_path",
    "sr": "sample_rate",
    "rate": "sample_rate",
    "bits": "bit_depth",
    "duration": "duration_seconds",
}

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


class TimelineToolError(Exception):
    """
    A user-facing problem that should be reported without a traceback.

    ``problem`` is a human-readable summary; ``details`` is a sequence of
    label/value pairs for ``print_report``. Runtime boundaries translate
    known input/output failures into this type. ``main`` prints it to stderr
    and exits with 1, rather than exposing an ordinary traceback to CLI users.
    """

    def __init__(self, problem, details=None):
        """Store the summary and structured detail rows for CLI reporting."""
        super().__init__(problem)
        self.problem = problem
        self.details = details or []


class TimelineArgumentParser(argparse.ArgumentParser):
    """
    ArgumentParser with the same compact reporting style used by runtime errors.

    This keeps parse failures visually aligned with XML, filesystem, and
    validation failures, which matters for people wiring the command into CI or
    batch scripts.
    """

    def error(self, message):
        """Report a usage error in the standard CLI format and exit with 2."""
        self.print_usage(sys.stderr)
        print_report(
            "error",
            [("problem", message)],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        raise SystemExit(2)


@dataclass(frozen=True)
class TempoEvent:
    """
    A tempo value that becomes active at an Ableton beat position.

    ``beat`` is an absolute quarter-note position and may be negative in raw
    Live automation. ``bpm`` must be positive before timing integration.
    Normalization creates a definite beat-zero event and resolves duplicate
    positions before converters consume these immutable records.
    """

    beat: float
    bpm: float


@dataclass(frozen=True)
class TimeSignatureEvent:
    """
    A time signature that becomes active at an Ableton beat position.

    ``beat`` uses quarter notes, while ``numerator`` counts displayed beats
    per bar and ``denominator`` defines their note value. Raw pre-zero events
    are allowed; normalized maps begin at zero. The decoder uses the observed
    packed ALS enum rather than a public, versioned file-format contract.
    """

    beat: float
    numerator: int
    denominator: int


@dataclass(frozen=True)
class LocatorSource:
    """
    Arrangement locator data exactly as it appears in the Live set.

    IDs remain text so missing or nonnumeric IDs survive parsing. No label
    cleanup, offset, or earliest-locator normalization is applied here.
    ``build_locator_events`` places this record directly on the session map.
    """

    locator_id: str
    beat: float
    name: str


@dataclass(frozen=True)
class ScaleInfo:
    """
    A root/scale pair from Live's ScaleInformation XML block.

    ``root`` is a chromatic semitone index, ``name`` is Live's numeric scale
    ID, and ``in_key`` records whether scale mode is enabled. ``None`` means
    unavailable, distinct from an explicit ``False`` mode flag. ``scale_label``
    provides a readable fallback for unknown IDs instead of guessing a scale.
    """

    root: Optional[int] = None
    name: Optional[int] = None
    in_key: Optional[bool] = None


@dataclass
class ClipSource:
    """
    Arrangement clip timing and media metadata gathered during XML parsing.

    The parser fills this mutable record while a clip container is open;
    ``enrich_clip_media`` later copies it before adding filesystem facts.
    ``start_beat`` and ``end_beat`` are quarter-note positions, not durations.
    ``default_duration_samples`` describes source media and must not replace
    an arrangement boundary. Missing boundaries remain ``None`` so event
    builders can omit only the unavailable side of the clip.

    ``path`` and ``relative_path`` preserve ALS references. The latter resolves
    against the ALS file's parent when it is not absolute. ``sample_rate`` is
    samples per second, ``bit_depth`` is bits per sample, and either can be
    unknown. ``existing_audio_path`` is filled only after finding a local file;
    it does not assert that Live can decode or play that file.
    """

    clip_id: str
    clip_type: str
    start_beat: Optional[float] = None
    end_beat: Optional[float] = None
    name: str = "Unnamed Clip"
    scale: ScaleInfo = field(default_factory=ScaleInfo)
    sample_rate: Optional[int] = None
    bit_depth: Optional[int] = None
    default_duration_samples: Optional[int] = None
    path: str = ""
    relative_path: str = ""
    existing_audio_path: str = ""


@dataclass(frozen=True)
class TimelineRawData:
    """
    Raw arrangement information extracted from the Ableton XML stream.

    This is the boundary between XML collection and event construction.
    The containing dataclass and collections are immutable, but ClipSource
    objects inside ``clips`` remain mutable; media enrichment therefore
    returns copied clip records and a new aggregate. Creator/version strings
    are copied from XML and are provenance, not compatibility certification.
    """

    tempo_events: tuple[TempoEvent, ...]
    time_signature_events: tuple[TimeSignatureEvent, ...]
    manual_time_signature_value: Optional[int]
    locators: tuple[LocatorSource, ...]
    clips: tuple[ClipSource, ...]
    session_scale: ScaleInfo
    creator: str
    major_version: str
    minor_version: str


@dataclass(frozen=True)
class TimelineParseOptions:
    """
    Control which optional XML regions are collected during timeline parsing.

    Tempo, time-signature, locator, and top-level Ableton metadata are always
    gathered because they are cheap and central to the timing model. Clip and
    media regions are much larger, so callers can skip them when the selected
    export shape does not need that data.

    Defaults retain all optional regions for callers of the raw parser.
    The CLI obtains narrower options from ``build_parse_options``. The flags
    are dependencies, not independently validated user settings: collecting
    media requires an active clip, and inspecting files without media paths
    cannot discover anything. Keep that dependency ordering when adding a
    new column or event type that needs clip or file information.
    """

    collect_session_scale: bool = True
    collect_clips: bool = True
    collect_clip_media: bool = True
    inspect_audio_files: bool = True


@dataclass(frozen=True)
class TimelineMetadata:
    """
    Metadata shared by every exported timeline event.

    ``sample_rate`` is the one global rate selected for sample-index math,
    while ``detected_sample_rates`` records all positive rates actually seen.
    The source strings distinguish explicit overrides, agreement, ambiguity,
    and absent evidence. End position and elapsed seconds describe the grid
    and song-end boundary; ordinary source events are not trimmed to it.
    Grid and selected event types describe this extraction's requested shape.
    """

    sample_rate: Optional[int]
    sample_rate_source: str
    detected_sample_rates: tuple[int, ...]
    detected_bit_depths: tuple[int, ...]
    bit_depth_source: str
    end_beat: float
    end_seconds: float
    grid: str
    event_types: tuple[str, ...]
    ableton_creator: str
    ableton_major_version: str
    ableton_minor_version: str


class TimeSignatureContext(NamedTuple):
    """
    Computed musical-position values for one Ableton beat.

    Positions are one-based for display: beat zero is ``1.1.1``. The
    embedded signature event anchors the active section; the other fields
    are derived views of the same beat. A compact tuple is reused by all
    event builders to avoid constructing a per-row timing dictionary.
    """

    event: TimeSignatureEvent
    bar_number: int
    displayed_beat: int
    sixteenth: int
    song_position: str
    time_signature: str
    time_signature_section_start: str


@dataclass
class TimelineEvent:
    """
    One exported timeline row.

    The first group of fields is the shared timing spine. The second group is
    intentionally generic so many event types can live in the same TSV without
    adding sparse one-off columns for every possible Ableton concept.

    ``beat`` and ``seconds`` retain full computation precision; writers
    apply display rounding later. ``sample_index`` is optional and uses a
    single global export rate, while per-event ``sample_rate`` describes
    source media. Do not substitute one rate for the other.

    Builders mutate generic payload fields before ``append_event`` assigns
    ``sequence``. Sorting uses that insertion sequence only after time, beat,
    and event-family priority, preserving otherwise indistinguishable rows.
    ``details`` is optional work: it stays absent unless that column was
    requested. A duration is present only for event types whose builders can
    establish both boundaries.
    """

    event_type: str
    beat: float
    seconds: float
    sample_index: Optional[int]
    song_position: str
    bar_number: int
    displayed_beat: int
    sixteenth: int
    tempo_bpm: float
    time_signature: str
    key: str = ""
    name: str = ""
    value: str = ""
    event_id: str = ""
    source: str = ""
    source_path: str = ""
    sample_rate: Optional[int] = None
    bit_depth: Optional[int] = None
    duration_seconds: Optional[float] = None
    details: Optional[dict] = None
    sequence: int = 0


def stream_supports_color(stream):
    """Return True when ANSI/xterm-256 color should be emitted to this stream."""
    return (
        hasattr(stream, "isatty")
        and stream.isatty()
        and os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM") != "dumb"
    )


def colorize(text, color, *, stream=sys.stdout, bold=False):
    """Wrap text in ANSI styling when the target stream supports it."""
    if not stream_supports_color(stream):
        return text

    prefix = ANSI_BOLD if bold else ""
    return f"{prefix}{color}{text}{ANSI_RESET}"


def print_kv(label, value, *, stream=sys.stdout):
    """Print one indented key/value line with a stable label width."""
    label_text = colorize(f"{label:<10}", FG_MUTED, stream=stream)
    value_text = colorize(str(value), FG_VALUE, stream=stream)
    print(f"  {label_text} {value_text}", file=stream)


def print_report(status, rows, *, stream=sys.stdout, status_color=FG_GREEN):
    """Print a compact, aligned status report."""
    print(colorize(REPORT_TITLE, FG_BLUE, stream=stream, bold=True), file=stream)
    print_kv("status", colorize(status, status_color, stream=stream), stream=stream)

    for label, value in rows:
        print_kv(label, value, stream=stream)


def display_path(path):
    """Return an absolute path string suitable for terminal reporting."""
    return str(Path(path).expanduser().resolve(strict=False))


def user_path(raw_path):
    """Expand a command-line path relative to the current working directory."""
    path = Path(raw_path).expanduser()

    if path.is_absolute():
        return path

    return Path.cwd() / path


def default_output_path(als_path):
    """Build the default TSV path from the input session filename."""
    return Path.cwd() / f"{als_path.name}.timeline.tsv"


def format_elapsed(started_at):
    """Return elapsed processing time with stable CLI precision."""
    return f"{time.perf_counter() - started_at:.3f}s"


def require_positive_bpm(bpm, context):
    """Reject impossible tempo values before they reach logarithmic math."""
    if bpm <= 0:
        raise TimelineToolError(
            "Ableton file contains a tempo value that is zero or negative.",
            [(context, bpm)],
        )


def float_value(raw_value, default, context):
    """
    Read a float-valued XML attribute string with a helpful error.

    A missing attribute uses ``default``; malformed present text raises
    TimelineToolError with the supplied context label. This helper converts
    syntax only. It does not generally reject non-finite values, so callers
    must not assume a comprehensive numeric-range validator ran here.
    """
    if raw_value is None:
        return default

    try:
        return float(raw_value)
    except ValueError as exc:
        raise TimelineToolError(
            "Ableton file contains a numeric value this tool could not read.",
            [(context, raw_value)],
        ) from exc


def int_value(raw_value, default, context):
    """
    Read an integer-like XML attribute string with a helpful error.

    Conversion deliberately accepts forms such as ``201.0`` by passing
    through float first. Missing values use ``default`` and malformed values
    produce a contextual TimelineToolError. This is a permissive reader,
    not a test that the original textual number was integral.
    """
    if raw_value is None:
        return default

    try:
        return int(float(raw_value))
    except ValueError as exc:
        raise TimelineToolError(
            "Ableton file contains an integer value this tool could not read.",
            [(context, raw_value)],
        ) from exc


def bool_value(raw_value, default=False):
    """
    Read Ableton's lowercase true/false XML attributes.

    Only the case-insensitive text ``true`` is treated as true. A missing
    attribute uses the caller's default; other present text becomes false.
    This behavior matters when distinguishing an absent scale-mode flag
    from explicit disablement in ScaleInfo.
    """
    if raw_value is None:
        return default

    return raw_value.strip().lower() == "true"


def decode_time_signature_value(encoded_value):
    """
    Decode Ableton's packed main time-signature parameter value.

    Live stores the main time signature as a single enum value. The observed
    range is 0..494, which maps to 99 possible numerators across five supported
    denominators. For example, value 201 decodes to 4/4.

    Each denominator occupies a block of 99 numerators. Integer division
    chooses the denominator and the remainder plus one chooses the numerator.
    The normal input contract is the observed nonnegative range above; the
    explicit guard rejects denominator indexes beyond the supported table.
    Do not treat this private serialization as a general notation parser.
    """
    denominator_index, numerator_index = divmod(encoded_value, 99)

    if denominator_index >= len(TIME_SIGNATURE_DENOMINATORS):
        raise TimelineToolError(
            "Ableton file contains a time signature value this tool could not decode.",
            [("time signature value", encoded_value)],
        )

    return numerator_index + 1, TIME_SIGNATURE_DENOMINATORS[denominator_index]


def format_decimal(value, precision=DEFAULT_PRECISION):
    """
    Format a number compactly while preserving the requested precision.

    ``None`` becomes an empty table cell. Rounding and trailing-zero
    removal affect presentation only; event calculations retain full values.
    A rounded near-zero value is forced to positive zero to avoid ``-0``
    leaking into human-readable exports. Precision is a nonnegative decimal
    count; at zero precision, every integer digit is retained, including zero.
    """
    if value is None:
        return ""

    rounded = round(value, precision)

    if abs(rounded) < 10 ** (-precision):
        rounded = 0.0

    text = f"{rounded:.{precision}f}"
    # Only fractional padding is removable. At precision zero the string has
    # no decimal separator, so stripping zeros would change 120 to 12 and erase 0.
    if precision == 0:
        return text
    return text.rstrip("0").rstrip(".")


def format_wall_time(total_seconds, precision=DEFAULT_PRECISION):
    """
    Format elapsed seconds as HH:MM:SS.ssssss with configurable precision.

    Negative elapsed positions are clamped for the clock-shaped display,
    while ``wall_seconds`` can still preserve signed session time. Precision
    is a nonnegative decimal-place count validated by the CLI. Carry handling
    keeps rounded seconds and minutes inside normal clock ranges.
    """
    total_seconds = max(0.0, total_seconds)
    rounded_seconds = round(total_seconds, precision)
    hours = int(rounded_seconds // 3600)
    minutes = int((rounded_seconds - hours * 3600) // 60)
    seconds = rounded_seconds - hours * 3600 - minutes * 60

    # Rounding can produce 60.000000 seconds or minutes. Normalize the display
    # so downstream tools never see impossible clock fields.
    if seconds >= 60.0:  # pragma: no cover
        minutes += 1
        seconds -= 60.0

    if minutes >= 60:  # pragma: no cover
        hours += 1
        minutes -= 60

    if precision == 0:
        return f"{hours:02}:{minutes:02}:{int(seconds):02}"

    seconds_width = 3 + precision
    return f"{hours:02}:{minutes:02}:{seconds:0{seconds_width}.{precision}f}"


def scale_label(scale_info):
    """Return a readable key/scale label while preserving unknown raw IDs."""
    if scale_info.root is None and scale_info.name is None:
        return ""

    if scale_info.root is None:
        root = "unknown root"
    else:
        root = ROOT_NOTE_NAMES[scale_info.root % len(ROOT_NOTE_NAMES)]

    if scale_info.name is None:
        scale = "unknown scale"
    else:
        scale = KNOWN_SCALE_NAMES.get(scale_info.name, f"scale_id={scale_info.name}")

    if scale_info.in_key is False:
        return f"{root} {scale} (scale mode off)"

    return f"{root} {scale}"


def seconds_for_segment(b1, bpm1, b2, bpm2):
    """
    Calculate elapsed seconds between two beat positions.

    Constant tempo can use the direct beats * seconds-per-beat formula. A linear
    ramp integrates 60 / bpm over the beat interval, which produces the
    logarithmic expression below.

    Both BPM endpoints must be positive. If the beat interval is empty or
    reversed, the result is zero. Tempo is assumed linear as a function of
    beat between unequal endpoint values; this is not a claim that every
    possible Live automation curve shape has been decoded from the ALS.
    """
    require_positive_bpm(bpm1, "starting bpm")
    require_positive_bpm(bpm2, "ending bpm")

    if b2 <= b1:
        return 0.0

    if abs(bpm2 - bpm1) < 1e-9:
        return (b2 - b1) * (60.0 / bpm1)

    slope = (bpm2 - bpm1) / (b2 - b1)
    return (60.0 / slope) * math.log(bpm2 / bpm1)


def parse_als_timeline_data(als_path, parse_options=None):
    """
    Extract timeline-relevant raw data from an Ableton .als file.

    Ableton .als files are commonly gzip-compressed XML, but some may be plain
    XML. The magic bytes are more reliable than the file extension, so detection
    is based on the first two bytes rather than on the filename.

    ``als_path`` is a Path supplied by the caller. ``parse_options=None``
    means collect everything, unlike the CLI's target-aware fast path.
    Audio inspection, when requested, runs after the input stream closes.
    Known file, gzip, and XML failures become TimelineToolError with path or
    parser-position context; missing source audio is handled separately as
    unavailable metadata rather than a fatal ALS-read error.
    """
    if parse_options is None:
        parse_options = TimelineParseOptions()

    try:
        with als_path.open("rb") as als_file:
            first_two_bytes = als_file.read(2)
            als_file.seek(0)

            if first_two_bytes == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=als_file) as gzipped_file:
                    raw_data = parse_als_xml_stream(
                        gzipped_file,
                        parse_options=parse_options,
                    )
            else:
                raw_data = parse_als_xml_stream(
                    als_file,
                    parse_options=parse_options,
                )

        if parse_options.inspect_audio_files:
            return enrich_clip_media(raw_data, als_path)

        return raw_data
    except FileNotFoundError as exc:
        raise TimelineToolError(
            "Ableton session file was not found.",
            [("path", display_path(als_path))],
        ) from exc
    except PermissionError as exc:
        raise TimelineToolError(
            "Permission denied while reading the Ableton session file.",
            [("path", display_path(als_path))],
        ) from exc
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise TimelineToolError(
            "Ableton session file looks gzipped, but it could not be decompressed.",
            [("path", display_path(als_path))],
        ) from exc
    except expat.ExpatError as exc:
        raise TimelineToolError(
            "Ableton session file could not be parsed as XML.",
            [
                ("path", display_path(als_path)),
                ("line", exc.lineno),
                ("column", exc.offset),
                ("detail", exc),
            ],
        ) from exc
    except OSError as exc:
        raise TimelineToolError(
            "Unable to read the Ableton session file.",
            [("path", display_path(als_path)), ("detail", exc)],
        ) from exc


def parse_als_xml_stream(xml_stream, chunk_size=1024 * 1024, parse_options=None):
    """
    Stream-parse Ableton XML and collect only timeline-relevant data.

    Large Live sets can decompress into hundreds of megabytes of XML. Expat
    lets the script watch for a small number of important paths and discard the
    rest as it flows past.

    The caller owns the readable binary stream; this function consumes it
    but does not close it. ``chunk_size`` controls input reads, not XML record
    boundaries, because Expat preserves its state between chunks. A final
    empty parse call marks end-of-input and catches incomplete XML.

    The ``path`` stack includes the current element during both callbacks.
    Append before reading attributes and pop only after closing-container
    work; parent/depth checks depend on that ordering. There is one active
    automation candidate, locator, and clip slot, so this reader assumes
    those recognized containers are not recursively nested with themselves.
    The target-ID checks do not additionally require MainTrack ancestry,
    and clip collection accepts recognized clip tags wherever they occur.
    If tighter arrangement scoping is needed, add and validate it deliberately.
    """
    if parse_options is None:
        parse_options = TimelineParseOptions()

    # The path stack is structural context, not an ElementTree. Selected raw
    # records survive the traversal, while attributes of unrelated nodes do not.
    # State slots below describe open containers and must be reset on their close.
    path = []
    tempo_events = []
    time_signature_events = []
    manual_time_signature_value = None
    locators = []
    clips = []
    session_scale_values = {"root": None, "name": None, "in_key": None}
    ableton_attrs = {"creator": "", "major_version": "", "minor_version": ""}
    state = {
        "inside_automation_candidate": False,
        "automation_pointee_id": None,
        "automation_float_events": None,
        "automation_enum_events": None,
        "inside_locator": False,
        "locator_id": None,
        "locator_name": None,
        "locator_beat": None,
        "current_clip": None,
        "current_clip_type": None,
        "inside_sample_ref": False,
        "sample_ref_depth": 0,
        "inside_sample_file_ref": False,
        "sample_file_ref_depth": 0,
    }

    def parent_is(tag_name):
        """Return whether the current XML element has the requested parent."""
        return len(path) >= 2 and path[-2] == tag_name

    def parent_chain_is(parent_name, grandparent_name):
        """Match the current element's parent and grandparent tags."""
        return (
            len(path) >= 3
            and path[-2] == parent_name
            and path[-3] == grandparent_name
        )

    def at_main_time_signature_manual():
        """Return whether the path targets MainTrack's manual time signature."""
        return (
            len(path) >= 5
            and path[-5] == "MainTrack"
            and path[-4] == "DeviceChain"
            and path[-3] == "Mixer"
            and path[-2] == "TimeSignature"
            and path[-1] == "Manual"
        )

    def at_session_scale_child(tag_name):
        """Match a direct child of the LiveSet-level scale-information block."""
        return (
            len(path) >= 4
            and path[-4] == "Ableton"
            and path[-3] == "LiveSet"
            and path[-2] == "ScaleInformation"
            and path[-1] == tag_name
        )

    def at_session_in_key():
        """Match the LiveSet-level InKey value without accepting clip values."""
        return (
            len(path) >= 3
            and path[-3] == "Ableton"
            and path[-2] == "LiveSet"
            and path[-1] == "InKey"
        )

    def start_element(name, attrs):
        """
        Collect relevant attributes while maintaining container-scoped state.

        Exact path checks keep session and clip scale values separate. Candidate
        automation, locator, and clip records remain buffered until their closing
        tag proves that the complete container has been seen.

        Attribute names such as Name, Time, Path, and Root occur throughout
        Live XML. The surrounding path, active container, and parse options
        determine their meaning. Early returns ensure one recognized field
        updates only its intended record; they still leave the path pushed for
        the matching end callback.
        """
        nonlocal manual_time_signature_value

        # Push every element, including uninteresting tags. A selected descendant
        # may need the ancestry of a parent whose own attributes are ignored.
        path.append(name)

        if name not in TIMELINE_XML_INTERESTING_TAGS:
            return

        if name == "Ableton":
            ableton_attrs["creator"] = attrs.get("Creator", "")
            ableton_attrs["major_version"] = attrs.get("MajorVersion", "")
            ableton_attrs["minor_version"] = attrs.get("MinorVersion", "")
            return

        # The target identifier may occur before or after the events in serialized
        # XML. Buffer raw text until close so an unrelated parameter with nonnumeric
        # content is never mistaken for tempo or time-signature data.
        if name == "AutomationEnvelope":
            # The descendant PointeeId identifies the envelope. Buffer both event
            # shapes until end_element can classify the completed candidate.
            state["inside_automation_candidate"] = True
            state["automation_pointee_id"] = None
            state["automation_float_events"] = []
            state["automation_enum_events"] = []
            return

        if state["inside_automation_candidate"]:
            if name == "PointeeId" and parent_is("EnvelopeTarget"):
                state["automation_pointee_id"] = attrs.get("Value")
                return

            if name == "FloatEvent" and parent_chain_is("Events", "Automation"):
                state["automation_float_events"].append(
                    (attrs.get("Time"), attrs.get("Value"))
                )
                return

            if name == "EnumEvent" and parent_chain_is("Events", "Automation"):
                state["automation_enum_events"].append(
                    (attrs.get("Time"), attrs.get("Value"))
                )
                return

        # This exact ancestry check applies to the manual signature fallback.
        # It prevents another device's generic Manual child from setting the session
        # meter. Automation envelopes use the target-ID rule above instead.
        if name == "Manual" and at_main_time_signature_manual():
            manual_time_signature_value = int_value(
                attrs.get("Value"),
                DEFAULT_TIME_SIGNATURE_VALUE,
                "manual time signature value",
            )
            return

        if (
            parse_options.collect_session_scale
            and name == "Root"
            and at_session_scale_child("Root")
        ):
            session_scale_values["root"] = int_value(
                attrs.get("Value"),
                None,
                "session scale root",
            )
            return

        if (
            parse_options.collect_session_scale
            and name == "Name"
            and at_session_scale_child("Name")
        ):
            session_scale_values["name"] = int_value(
                attrs.get("Value"),
                None,
                "session scale name",
            )
            return

        if (
            parse_options.collect_session_scale
            and name == "InKey"
            and at_session_in_key()
        ):
            session_scale_values["in_key"] = bool_value(attrs.get("Value"))
            return

        # A fresh slot prevents a missing Name or Time in this locator from
        # inheriting the previous one. Defaults are supplied when the locator closes.
        if name == "Locator":
            state["inside_locator"] = True
            state["locator_id"] = attrs.get("Id", "")
            state["locator_name"] = None
            state["locator_beat"] = None
            return

        if state["inside_locator"] and name == "Name" and state["locator_name"] is None:
            state["locator_name"] = attrs.get("Value")
            return

        if state["inside_locator"] and name == "Time" and state["locator_beat"] is None:
            state["locator_beat"] = float_value(
                attrs.get("Value"),
                0.0,
                "locator beat",
            )
            return

        # Only allocate clip records when some requested output depends on them.
        # Time on the opening element is an initial boundary; a direct CurrentStart
        # child below may replace it with the serialized current-start value.
        if parse_options.collect_clips and name in ("AudioClip", "MidiClip"):
            clip_type = "audio" if name == "AudioClip" else "midi"
            state["current_clip"] = ClipSource(
                clip_id=attrs.get("Id", ""),
                clip_type=clip_type,
                start_beat=float_value(attrs.get("Time"), None, "clip start beat"),
            )
            state["current_clip_type"] = name
            return

        current_clip = state["current_clip"]

        if parse_options.collect_clips and current_clip is not None:
            is_direct_clip_child = (
                state["current_clip_type"] is not None
                and parent_is(state["current_clip_type"])
            )

            if is_direct_clip_child and name == "CurrentStart":
                current_clip.start_beat = float_value(
                    attrs.get("Value"),
                    current_clip.start_beat,
                    "clip current start beat",
                )
                return

            if is_direct_clip_child and name == "CurrentEnd":
                current_clip.end_beat = float_value(
                    attrs.get("Value"),
                    current_clip.end_beat,
                    "clip current end beat",
                )
                return

            if is_direct_clip_child and name == "Name":
                current_clip.name = attrs.get("Value") or current_clip.name
                return

            if parent_is("ScaleInformation") and name == "Root":
                current_clip.scale = ScaleInfo(
                    root=int_value(attrs.get("Value"), None, "clip scale root"),
                    name=current_clip.scale.name,
                    in_key=current_clip.scale.in_key,
                )
                return

            if parent_is("ScaleInformation") and name == "Name":
                current_clip.scale = ScaleInfo(
                    root=current_clip.scale.root,
                    name=int_value(attrs.get("Value"), None, "clip scale name"),
                    in_key=current_clip.scale.in_key,
                )
                return

            if is_direct_clip_child and name == "IsInKey":
                current_clip.scale = ScaleInfo(
                    root=current_clip.scale.root,
                    name=current_clip.scale.name,
                    in_key=bool_value(attrs.get("Value")),
                )
                return

            # Timing and clip-scale fields remain available even when source-media
            # inspection is unnecessary. Return before collecting file paths and sample
            # facts for lightweight exports.
            if not parse_options.collect_clip_media:
                return

            # SampleRef and FileRef contain generic child tag names. Track their
            # opening depths so unrelated Path or metadata elements cannot leak
            # into the active clip record.
            if name == "SampleRef":
                state["inside_sample_ref"] = True
                state["sample_ref_depth"] = len(path)
                return

            if state["inside_sample_ref"] and name == "FileRef":
                state["inside_sample_file_ref"] = True
                state["sample_file_ref_depth"] = len(path)
                return

            if state["inside_sample_ref"] and name == "DefaultSampleRate":
                current_clip.sample_rate = int_value(
                    attrs.get("Value"),
                    None,
                    "sample default sample rate",
                )
                return

            if state["inside_sample_ref"] and name == "DefaultDuration":
                current_clip.default_duration_samples = int_value(
                    attrs.get("Value"),
                    None,
                    "sample default duration",
                )
                return

            if state["inside_sample_file_ref"] and name == "Path":
                current_clip.path = attrs.get("Value") or current_clip.path
                return

            if state["inside_sample_file_ref"] and name == "RelativePath":
                current_clip.relative_path = (
                    attrs.get("Value") or current_clip.relative_path
                )
                return

    def end_element(name):
        """
        Commit complete records and clear depth-scoped state on container exit.

        Closing an automation envelope is the first point where its target ID
        and all buffered events are known. Only recognized tempo/signature IDs
        are decoded numerically; malformed unrelated automation is discarded.
        Container state is reset after commitment so sibling records cannot
        inherit a prior locator name, sample path, or clip boundary.
        """
        # Every start callback pushed a path entry, even when it returned early.
        # Uninteresting closes still pop exactly one entry to keep later checks aligned.
        if name not in TIMELINE_XML_INTERESTING_END_TAGS:
            path.pop()
            return

        if name == "AutomationEnvelope":
            # Only the target IDs used by Live's tempo and time-signature
            # automation are meaningful to timeline output; other envelopes drop.
            if state["automation_pointee_id"] == TEMPO_AUTOMATION_POINTEE_ID:
                for beat_value, bpm_value in state["automation_float_events"]:
                    beat = float_value(beat_value, 0.0, "tempo event beat")
                    bpm = float_value(bpm_value, DEFAULT_BPM, "tempo event bpm")
                    require_positive_bpm(bpm, "tempo event bpm")
                    tempo_events.append(TempoEvent(beat, bpm))
            elif state["automation_pointee_id"] == TIME_SIGNATURE_AUTOMATION_POINTEE_ID:
                for beat_value, signature_value in state["automation_enum_events"]:
                    beat = float_value(beat_value, 0.0, "time signature event beat")
                    encoded_signature = int_value(
                        signature_value,
                        DEFAULT_TIME_SIGNATURE_VALUE,
                        "time signature event value",
                    )
                    numerator, denominator = decode_time_signature_value(
                        encoded_signature
                    )
                    time_signature_events.append(
                        TimeSignatureEvent(beat, numerator, denominator)
                    )

            state["inside_automation_candidate"] = False
            state["automation_pointee_id"] = None
            state["automation_float_events"] = None
            state["automation_enum_events"] = None

        elif name == "Locator":
            locators.append(
                LocatorSource(
                    state["locator_id"] or "",
                    state["locator_beat"] if state["locator_beat"] is not None else 0.0,
                    state["locator_name"] or "Unnamed Locator",
                )
            )
            state["inside_locator"] = False
            state["locator_id"] = None
            state["locator_name"] = None
            state["locator_beat"] = None

        # Commit the whole clip once, then discard all media nesting flags.
        # A later clip may omit FileRef or SampleRef entirely, so carrying those
        # flags forward would assign unrelated paths to the wrong clip.
        elif name in ("AudioClip", "MidiClip"):
            if state["current_clip"] is not None:
                clips.append(state["current_clip"])
            state["current_clip"] = None
            state["current_clip_type"] = None
            state["inside_sample_ref"] = False
            state["sample_ref_depth"] = 0
            state["inside_sample_file_ref"] = False
            state["sample_file_ref_depth"] = 0

        # Depth is checked before popping the closing element. This closes only
        # the FileRef/SampleRef that opened the tracked scope, rather than ending it
        # when an unrelated nested element happens to share a generic tag.
        if state["inside_sample_file_ref"] and len(path) == state["sample_file_ref_depth"]:
            state["inside_sample_file_ref"] = False
            state["sample_file_ref_depth"] = 0

        if state["inside_sample_ref"] and len(path) == state["sample_ref_depth"]:
            state["inside_sample_ref"] = False
            state["sample_ref_depth"] = 0

        path.pop()

    parser = expat.ParserCreate()
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element

    for chunk in iter(lambda: xml_stream.read(chunk_size), b""):
        parser.Parse(chunk, False)

    # Signal real end-of-input. Without this final call an incomplete last
    # container could appear to have parsed successfully after the final chunk.
    parser.Parse(b"", True)

    return TimelineRawData(
        tempo_events=tuple(tempo_events),
        time_signature_events=tuple(time_signature_events),
        manual_time_signature_value=manual_time_signature_value,
        locators=tuple(locators),
        clips=tuple(clips),
        session_scale=ScaleInfo(
            root=session_scale_values["root"],
            name=session_scale_values["name"],
            in_key=session_scale_values["in_key"],
        ),
        creator=ableton_attrs["creator"],
        major_version=ableton_attrs["major_version"],
        minor_version=ableton_attrs["minor_version"],
    )


def candidate_audio_paths(clip, als_path):
    """
    Return possible filesystem paths for a clip's referenced audio file.

    Preserve candidate priority: stored Path first, then RelativePath
    resolved relative to the ALS directory when needed. Duplicate spellings
    are removed without canonicalizing symlinks or probing the filesystem.
    An unavailable first candidate does not prevent trying the second.
    """
    candidates = []

    if clip.path:
        candidates.append(Path(clip.path).expanduser())

    if clip.relative_path:
        relative = Path(clip.relative_path)

        if relative.is_absolute():
            candidates.append(relative)
        else:
            candidates.append(als_path.parent / relative)

    deduped = []
    seen = set()

    for candidate in candidates:
        key = str(candidate)

        if key not in seen:
            deduped.append(candidate)
            seen.add(key)

    return deduped


def enrich_clip_media(raw_data, als_path):
    """
    Add audio-header metadata to clips when referenced files are available.

    ALS files usually include DefaultSampleRate inside SampleRef, which is
    enough for global sample-index calculations when every referenced sample
    agrees. Bit depth is not reliably stored in the ALS, so the script attempts
    to read it from the source audio file when that file is reachable.

    Return a new TimelineRawData without mutating the input clips. For
    each clip, the first existing regular-file candidate wins even if its
    header is unsupported or yields no metadata; later paths are not then
    tried. Header values override ALS defaults only when actually present.
    No sample data is decoded and no Live audio device is opened.
    """
    enriched_clips = []

    for clip in raw_data.clips:
        enriched = ClipSource(
            clip_id=clip.clip_id,
            clip_type=clip.clip_type,
            start_beat=clip.start_beat,
            end_beat=clip.end_beat,
            name=clip.name,
            scale=clip.scale,
            sample_rate=clip.sample_rate,
            bit_depth=clip.bit_depth,
            default_duration_samples=clip.default_duration_samples,
            path=clip.path,
            relative_path=clip.relative_path,
        )

        # The input aggregate may be shared by callers, so enrich a copy of each
        # clip. Candidate priority is important: the first existing regular file wins,
        # including when its header yields no recognized fields.
        for candidate in candidate_audio_paths(clip, als_path):
            if not candidate.exists() or not candidate.is_file():
                continue

            metadata = read_audio_file_metadata(candidate)
            enriched.existing_audio_path = str(candidate)

            if metadata.get("sample_rate") is not None:
                enriched.sample_rate = metadata["sample_rate"]

            if metadata.get("bit_depth") is not None:
                enriched.bit_depth = metadata["bit_depth"]

            break

        enriched_clips.append(enriched)

    return TimelineRawData(
        tempo_events=raw_data.tempo_events,
        time_signature_events=raw_data.time_signature_events,
        manual_time_signature_value=raw_data.manual_time_signature_value,
        locators=raw_data.locators,
        clips=tuple(enriched_clips),
        session_scale=raw_data.session_scale,
        creator=raw_data.creator,
        major_version=raw_data.major_version,
        minor_version=raw_data.minor_version,
    )


def read_audio_file_metadata(path):
    """
    Dispatch to a small set of standard audio-header readers.

    The opened file is closed on every return. Signature bytes, rather
    than suffixes, select RIFF/WAVE, AIFF/AIFC, or FLAC readers. Unsupported,
    missing, and ordinary I/O-failing files yield an empty dictionary so
    optional media metadata cannot make a normal extraction depend on the
    original sample library being mounted.
    """
    try:
        with path.open("rb") as audio_file:
            first_four = audio_file.read(4)
            audio_file.seek(0)

            if first_four == b"RIFF":
                return read_wav_metadata(audio_file)

            if first_four == b"FORM":
                return read_aiff_metadata(audio_file)

            if first_four == b"fLaC":
                return read_flac_metadata(audio_file)
    # Optional source media can be missing, inaccessible, or unsupported on
    # this host. Keep existing ALS facts and return no additional evidence rather
    # than turning a metadata lookup into a fatal project-read failure.
    except OSError:
        return {}

    return {}


def read_wav_metadata(audio_file):
    """
    Read sample rate and bit depth from a RIFF/WAVE fmt chunk.

    Read from a binary stream positioned at byte zero. Chunk sizes and
    fmt fields are little-endian; unrelated chunks are read and skipped,
    including an extra pad byte after odd-sized chunks. The function does
    not own or close the stream. It returns only the two needed header
    facts and makes no general claim that the audio payload is valid.
    """
    header = audio_file.read(12)

    if len(header) != 12 or header[8:12] != b"WAVE":
        return {}

    while True:
        chunk_header = audio_file.read(8)

        if len(chunk_header) < 8:
            return {}

        # RIFF chunks carry little-endian sizes. Payload reads include only the
        # stored length; the separate alignment byte is outside that length.
        chunk_id, chunk_size = struct.unpack("<4sI", chunk_header)
        chunk_data = audio_file.read(chunk_size)

        if chunk_id == b"fmt " and len(chunk_data) >= 16:
            (
                _audio_format,
                _channels,
                sample_rate,
                _byte_rate,
                _block_align,
                bits_per_sample,
            ) = struct.unpack("<HHIIHH", chunk_data[:16])
            return {
                "sample_rate": int(sample_rate),
                "bit_depth": int(bits_per_sample),
            }

        if chunk_size % 2:
            audio_file.seek(1, os.SEEK_CUR)


def extended_80_to_float(raw):
    """
    Convert AIFF's 80-bit extended sample-rate number to a Python float.

    The ten bytes contain a sign bit, biased exponent, and explicit
    64-bit mantissa. The exponent bias and mantissa width account for the
    subtraction of 16383 and 63 below. A short field yields None; an all-zero
    field yields zero. This small decoder covers ordinary stored sample
    rates rather than implementing all extended-float special values.
    """
    if len(raw) != 10:
        return None

    sign = -1 if raw[0] & 0x80 else 1
    exponent = ((raw[0] & 0x7F) << 8) | raw[1]
    mantissa = int.from_bytes(raw[2:], "big")

    if exponent == 0 and mantissa == 0:
        return 0.0

    # AIFF's mantissa has an explicit leading bit. Scaling by its bit width
    # and the exponent bias reconstructs the stored rate without a codec dependency.
    return sign * mantissa * (2 ** (exponent - 16383 - 63))


def read_aiff_metadata(audio_file):
    """
    Read sample rate and bit depth from an AIFF/AIFC COMM chunk.

    Read big-endian FORM chunks until COMM supplies channel/frame fields,
    bit depth, and the ten-byte sample-rate number. Like the WAV reader,
    this recognizes metadata structure and alignment, not playable media
    or an AIFC codec implementation. The caller retains stream ownership.
    """
    header = audio_file.read(12)

    if len(header) != 12 or header[8:12] not in (b"AIFF", b"AIFC"):
        return {}

    while True:
        chunk_header = audio_file.read(8)

        if len(chunk_header) < 8:
            return {}

        chunk_id, chunk_size = struct.unpack(">4sI", chunk_header)
        chunk_data = audio_file.read(chunk_size)

        if chunk_id == b"COMM" and len(chunk_data) >= 18:
            _channels, _frames, bit_depth = struct.unpack(">hIh", chunk_data[:8])
            sample_rate = extended_80_to_float(chunk_data[8:18])
            return {
                "sample_rate": int(round(sample_rate)) if sample_rate else None,
                "bit_depth": int(bit_depth),
            }

        if chunk_size % 2:
            audio_file.seek(1, os.SEEK_CUR)


def read_flac_metadata(audio_file):
    """
    Read sample rate and bit depth from a FLAC STREAMINFO block.

    A metadata-block header packs its last-block flag into the high bit;
    the remaining seven bits identify the block type. STREAMINFO packs
    sample rate and bits-per-sample into a shared integer, so masking and
    shifting must keep their defined bit widths. Stop at the marked final
    block if no usable STREAMINFO was found. The caller owns the stream.
    """
    if audio_file.read(4) != b"fLaC":
        return {}

    while True:
        header = audio_file.read(4)

        if len(header) < 4:
            return {}

        # The top bit is control information, not part of the block type. The
        # three-byte length counts payload bytes only and does not include this header.
        block_type = header[0] & 0x7F
        is_last = bool(header[0] & 0x80)
        block_size = int.from_bytes(header[1:4], "big")
        block_data = audio_file.read(block_size)

        if block_type == 0 and len(block_data) >= 18:
            packed = int.from_bytes(block_data[10:18], "big")
            # STREAMINFO uses 20 bits for rate and stores bits-per-sample minus one
            # in a five-bit field. The +1 reverses that encoding rather than correcting
            # an arbitrary zero or guessed default.
            sample_rate = (packed >> 44) & 0xFFFFF
            bit_depth = ((packed >> 36) & 0x1F) + 1
            return {
                "sample_rate": int(sample_rate),
                "bit_depth": int(bit_depth),
            }

        if is_last:
            return {}


def normalized_tempo_events(tempo_events):
    """
    Return sorted tempo events with a definite active tempo at beat zero.

    Sort raw events, carry the last event at or before zero into an
    anchor at zero, and keep later events in order. Stable sorting plus
    replacement means the last source event wins at a duplicate beat.
    The returned tuple is nonempty even for a set without tempo automation;
    converters rely on that invariant and on unique sorted beat positions.
    """
    if not tempo_events:
        return (TempoEvent(0.0, DEFAULT_BPM),)

    sorted_events = sorted(tempo_events, key=lambda item: item.beat)
    # Live can serialize initialization far before the arrangement origin.
    # Collapse all such history into one active zero anchor; preserve positive
    # positions for interpolation and let the last event win at duplicate beats.
    active_at_zero = TempoEvent(0.0, DEFAULT_BPM)
    future_events = []

    for event in sorted_events:
        if event.beat <= 0:
            active_at_zero = TempoEvent(0.0, event.bpm)
        else:
            future_events.append(event)

    normalized = [active_at_zero]

    for event in future_events:
        if normalized[-1].beat == event.beat:
            normalized[-1] = event
        else:
            normalized.append(event)

    return tuple(normalized)


def normalized_time_signature_events(time_signature_events, manual_value):
    """
    Return sorted time signature events with a definite event at beat zero.

    The manual enum supplies the initial fallback, then any pre-zero
    or zero automation overrides it. Stable duplicate resolution follows
    the tempo map's last-source-event rule. Every returned map has a
    beat-zero signature, including a set with no signature automation.
    """
    if manual_value is None:
        manual_value = DEFAULT_TIME_SIGNATURE_VALUE

    manual_numerator, manual_denominator = decode_time_signature_value(manual_value)
    sorted_events = sorted(time_signature_events, key=lambda item: item.beat)
    active_at_zero = TimeSignatureEvent(0.0, manual_numerator, manual_denominator)
    future_events = []

    for event in sorted_events:
        if event.beat <= 0:
            active_at_zero = TimeSignatureEvent(
                0.0,
                event.numerator,
                event.denominator,
            )
        else:
            future_events.append(event)

    normalized = [active_at_zero]

    for event in future_events:
        if normalized[-1].beat == event.beat:
            normalized[-1] = event
        else:
            normalized.append(event)

    return tuple(normalized)


def build_beat_to_seconds_converter(tempo_events):
    """
    Create a converter that maps Ableton beat positions to elapsed seconds.

    The converter integrates over every tempo segment once, caches the elapsed
    seconds at each tempo event, then uses those cached anchors to convert
    arbitrary timeline beats efficiently.

    Supply a nonempty normalized tempo map with ascending, unique beats.
    The returned closure captures lookup arrays and the map for repeated
    calls. Pre-roll uses the initial tempo backwards from zero; positions
    beyond the final point continue at the final BPM. Exact anchors reuse
    cached accumulated seconds to avoid reintegrating or accumulating
    floating-point error at each event lookup.
    """
    beat_positions = [event.beat for event in tempo_events]
    # Integrate the map once. Event builders may make thousands of lookups
    # for generated grids, so they reuse accumulated anchors and binary searches
    # instead of walking every preceding tempo segment for each row.
    seconds_at_beat = [0.0]
    total_seconds = 0.0

    for index in range(1, len(tempo_events)):
        previous = tempo_events[index - 1]
        current = tempo_events[index]
        total_seconds += seconds_for_segment(
            previous.beat,
            previous.bpm,
            current.beat,
            current.bpm,
        )
        seconds_at_beat.append(total_seconds)

    def beat_to_seconds(beat):
        """
        Convert one beat using cached anchors and linear-tempo integration.

        Interior positions use only the partial segment after their preceding
        anchor. The logarithm integrates reciprocal BPM, so averaging endpoint
        tempos would give different elapsed time during a ramp. No display
        rounding happens inside this lookup.
        """
        first = tempo_events[0]

        # Negative pre-roll remains signed in numeric seconds, using the initial
        # tempo rather than extrapolating the first ramp backwards. Clock formatting
        # and sample-index clamping are separate presentation choices.
        if beat <= first.beat:
            require_positive_bpm(first.bpm, "first tempo event bpm")
            return (beat - first.beat) * (60.0 / first.bpm)

        # Left-biased search exposes exact anchors for a direct cached result.
        # For a point between anchors, the previous index identifies the segment
        # whose partial duration still needs integration.
        next_event_index = bisect.bisect_left(beat_positions, beat)

        if (
            next_event_index < len(beat_positions)
            and beat == beat_positions[next_event_index]
        ):
            return seconds_at_beat[next_event_index]

        if next_event_index == len(tempo_events):
            last = tempo_events[-1]
            require_positive_bpm(last.bpm, "last tempo event bpm")
            return seconds_at_beat[-1] + (beat - last.beat) * (60.0 / last.bpm)

        start = tempo_events[next_event_index - 1]
        end = tempo_events[next_event_index]
        segment_beats = beat - start.beat

        if abs(end.bpm - start.bpm) < 1e-9:
            return seconds_at_beat[next_event_index - 1] + segment_beats * (
                60.0 / start.bpm
            )

        slope = (end.bpm - start.bpm) / (end.beat - start.beat)
        bpm_at_beat = start.bpm + slope * segment_beats
        require_positive_bpm(bpm_at_beat, "interpolated tempo bpm")

        return seconds_at_beat[next_event_index - 1] + (60.0 / slope) * math.log(
            bpm_at_beat / start.bpm
        )

    return beat_to_seconds


def build_tempo_at_beat_lookup(tempo_events):
    """
    Create a lookup that returns active/interpolated tempo at a beat.

    The map should already be normalized. Binary search chooses the
    surrounding points and computes linear interpolation between them;
    positions outside the map retain its endpoint BPM. Its interpolation
    model must remain aligned with build_beat_to_seconds_converter.
    """
    beat_positions = [event.beat for event in tempo_events]

    def tempo_at_beat(beat):
        """Return the active or linearly interpolated BPM at one beat."""
        first = tempo_events[0]

        if beat <= first.beat:
            return first.bpm

        next_event_index = bisect.bisect_right(beat_positions, beat)

        if next_event_index == len(tempo_events):
            return tempo_events[-1].bpm

        start = tempo_events[next_event_index - 1]
        end = tempo_events[next_event_index]

        if abs(end.beat - start.beat) < 1e-9:  # pragma: no cover
            return end.bpm

        beat_offset = beat - start.beat
        slope = (end.bpm - start.bpm) / (end.beat - start.beat)
        return start.bpm + slope * beat_offset

    return tempo_at_beat


def beats_per_bar(time_signature_event):
    """Return the number of Ableton quarter-note beats in one bar."""
    return time_signature_event.numerator * (4.0 / time_signature_event.denominator)


def beat_unit_size(time_signature_event):
    """Return the size of one displayed beat in Ableton quarter-note beats."""
    return 4.0 / time_signature_event.denominator


def build_time_signature_context(time_signature_events):
    """
    Create lookups for musical position and active time signature.

    Ableton beat zero displays as bar 1, beat 1, sixteenth 1. Time-signature
    events start new sections; each section tracks the bar number that was
    current when the section began.

    Supply a nonempty normalized map. Sections carry whole bars completed
    under the preceding signature; a partial bar does not add an extra bar
    at the change. Small epsilon terms reduce floating-point boundary
    misclassification. Negative offsets clamp to the first displayed
    position instead of creating zero or negative bar labels.
    """
    event_beats = [event.beat for event in time_signature_events]
    # Bar numbers are carried across meter sections, while beat size changes
    # with each denominator. Partial bars are intentionally not rounded upward
    # when establishing the next section's displayed starting bar.
    section_start_bars = [1]

    for index in range(1, len(time_signature_events)):
        previous_event = time_signature_events[index - 1]
        previous_start_bar = section_start_bars[index - 1]
        beats_since_previous = time_signature_events[index].beat - previous_event.beat
        bars_since_previous = math.floor(
            max(0.0, beats_since_previous) / beats_per_bar(previous_event) + 1e-9
        )
        section_start_bars.append(previous_start_bar + bars_since_previous)

    def event_index_at_beat(beat):
        """Return the index of the time signature active at one beat."""
        return max(0, bisect.bisect_right(event_beats, beat) - 1)

    def position_parts_at_beat(beat):
        """
        Return signature index, bar, displayed beat, and sixteenth position.

        The denominator defines a displayed beat's quarter-note size. After
        whole bars and displayed beats are removed, the remainder is measured
        in quarter-note sixteenths (0.25). All display components add one
        because the internal offsets begin at zero.
        """
        event_index = event_index_at_beat(beat)
        event = time_signature_events[event_index]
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
        sixteenth = math.floor(beat_remainder / 0.25 + 1e-9) + 1

        return event_index, bar_number, displayed_beat, sixteenth

    def format_position_parts(bar_number, displayed_beat, sixteenth):
        """Format musical position parts using Ableton's bar.beat.sixteenth form."""
        return f"{bar_number}.{displayed_beat}.{sixteenth}"

    # Each section-start label is constant across many events in that
    # section. Compute it once rather than rebuilding the same formatted text
    # for every row in a bar/beat grid.
    section_start_positions = []

    for event in time_signature_events:
        _event_index, bar_number, displayed_beat, sixteenth = position_parts_at_beat(
            event.beat
        )
        section_start_positions.append(
            format_position_parts(bar_number, displayed_beat, sixteenth)
        )

    def context_at_beat(beat):
        """Build the complete active time-signature context for one beat."""
        event_index, bar_number, displayed_beat, sixteenth = position_parts_at_beat(
            beat
        )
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


def detected_end_beat(raw_data, tempo_events, time_signature_events):
    """
    Choose a sensible end beat from arrangement evidence.

    Clip ends usually provide the most complete arrangement length. Locators and
    automation events are included so sparse or clip-free sets still produce a
    timeline that reaches their last meaningful marker.

    This is an evidence maximum, not a render-tail prediction. There is
    no silence analysis, reverb-tail estimate, or Live transport-loop query.
    The caller may override the result. That override limits grid generation
    and the song-end marker, not every source-event family.
    """
    candidates = [0.0]
    candidates.extend(event.beat for event in tempo_events)
    candidates.extend(event.beat for event in time_signature_events)
    candidates.extend(locator.beat for locator in raw_data.locators)

    for clip in raw_data.clips:
        if clip.end_beat is not None:
            candidates.append(clip.end_beat)
        elif clip.start_beat is not None:
            candidates.append(clip.start_beat)

    return max(candidates)


def choose_sample_rate(raw_data, user_sample_rate=None):
    """
    Select the rate used for sample-index calculations.

    A single detected sample rate is safe to use globally. Mixed sample rates
    require a user override because one canonical sample grid cannot represent
    multiple source-media rates without an explicit project/export target.

    Return ``(chosen_rate, source_label, detected_rates)``. Positive rates
    are deduplicated and sorted for reporting. A user override wins without
    hiding detected disagreement. Without an override, zero or multiple
    rates leave the global choice unknown; event sample indexes remain None.
    CLI validation is responsible for checking an override is positive.
    """
    detected_rates = sorted(
        {
            clip.sample_rate
            for clip in raw_data.clips
            if clip.sample_rate is not None and clip.sample_rate > 0
        }
    )

    # An override selects the target sample grid without erasing evidence
    # that the original source media used different rates. Callers can therefore
    # review the choice in metadata alongside the detected values.
    if user_sample_rate is not None:
        return user_sample_rate, "user", tuple(detected_rates)

    if len(detected_rates) == 1:
        return detected_rates[0], "detected", tuple(detected_rates)

    if len(detected_rates) > 1:
        return None, "mixed", tuple(detected_rates)

    return None, "not_detected", tuple()


def detected_bit_depths(raw_data):
    """Return unique bit depths found by audio-header inspection."""
    return tuple(
        sorted(
            {
                clip.bit_depth
                for clip in raw_data.clips
                if clip.bit_depth is not None and clip.bit_depth > 0
            }
        )
    )


def bit_depth_source(bit_depth_values):
    """Describe how bit-depth metadata was discovered."""
    if not bit_depth_values:
        return "not_detected"

    if len(bit_depth_values) == 1:
        return "audio_file"

    return "mixed_audio_files"


def sample_index_at_seconds(seconds, sample_rate):
    """
    Return the nearest integer sample index for a wall-clock position.

    Round on the selected export grid using Python's round behavior.
    Unknown global rate yields None; negative session positions clamp to
    sample zero. Source clips can still carry their own media rates even
    when the common grid is unavailable.
    """
    if sample_rate is None:
        return None

    return int(round(max(0.0, seconds) * sample_rate))


def build_base_event(
    event_type,
    beat,
    beat_to_seconds,
    tempo_at_beat,
    time_signature_context_at_beat,
    sample_rate,
    sequence=0,
):
    """
    Create a TimelineEvent with all shared timing/context fields filled.

    The three lookup functions must come from the same normalized timing
    maps. This computes a consistent timing spine once for a quarter-note
    position, before family-specific builders add names, IDs, media facts,
    or durations. ``append_event`` normally assigns the final sequence.
    """
    seconds = beat_to_seconds(beat)
    timing_context = time_signature_context_at_beat(beat)

    return TimelineEvent(
        event_type=event_type,
        beat=beat,
        seconds=seconds,
        sample_index=sample_index_at_seconds(seconds, sample_rate),
        song_position=timing_context.song_position,
        bar_number=timing_context.bar_number,
        displayed_beat=timing_context.displayed_beat,
        sixteenth=timing_context.sixteenth,
        tempo_bpm=tempo_at_beat(beat),
        time_signature=timing_context.time_signature,
        sequence=sequence,
    )


def build_event_with_shared_timing(event_type, template_event):
    """
    Create an event at the exact same beat/time as an existing event.

    Generated grid exports intentionally contain both a bar row and a beat-one
    row at the same musical position. Reusing the bar row's computed timing
    avoids a second tempo/signature lookup for that same beat.
    """
    return TimelineEvent(
        event_type=event_type,
        beat=template_event.beat,
        seconds=template_event.seconds,
        sample_index=template_event.sample_index,
        song_position=template_event.song_position,
        bar_number=template_event.bar_number,
        displayed_beat=template_event.displayed_beat,
        sixteenth=template_event.sixteenth,
        tempo_bpm=template_event.tempo_bpm,
        time_signature=template_event.time_signature,
    )


def append_event(events, event):
    """
    Append an event while assigning a stable sequence number.

    Insertion order becomes a final sort tie-breaker. Assigning sequence
    here, instead of in each builder, keeps order deterministic even when
    several event families produce rows at the same musical position.
    """
    # Sequence is assigned before appending, so it is unique within this
    # construction pass and stable across later sorting. It is not an ALS ID.
    event.sequence = len(events)
    events.append(event)


def build_tempo_events(events, tempo_events, context):
    """
    Add tempo-point and tempo-ramp interval events to the timeline.

    Mutate the shared events list. Tempo points and ramp intervals are
    independently selectable. Equal-BPM neighbors do not generate a ramp;
    a ramp row sits at the start point and carries an elapsed duration to
    the following point. Details are allocated only when requested.
    """
    selected_event_types = context["event_types"]
    include_details = context["include_details"]

    if "tempo" in selected_event_types:
        for tempo_event in tempo_events:
            event = build_base_event("tempo", tempo_event.beat, **context["base"])
            event.name = "Tempo"
            event.value = format_decimal(tempo_event.bpm, context["precision"])
            event.source = "main_track_automation"
            if include_details:
                event.details = {"bpm": tempo_event.bpm}
            append_event(events, event)

    # Selecting point events does not require allocating interval rows or
    # duration details. Return here when the caller only wants the tempo map.
    if "tempo_ramp" not in selected_event_types:
        return

    for index in range(1, len(tempo_events)):
        start = tempo_events[index - 1]
        end = tempo_events[index]

        # A flat segment has elapsed time but is not a tempo-ramp event.
        # The tiny tolerance also avoids meaningless ramp rows from floating-point noise.
        if abs(start.bpm - end.bpm) < 1e-9:
            continue

        start_seconds = context["base"]["beat_to_seconds"](start.beat)
        end_seconds = context["base"]["beat_to_seconds"](end.beat)
        event = build_base_event("tempo_ramp", start.beat, **context["base"])
        event.name = "Tempo Ramp"
        event.value = (
            f"{format_decimal(start.bpm, context['precision'])} -> "
            f"{format_decimal(end.bpm, context['precision'])} BPM"
        )
        event.source = "main_track_automation"
        event.duration_seconds = max(0.0, end_seconds - start_seconds)
        if include_details:
            event.details = {
                "start_bpm": start.bpm,
                "end_bpm": end.bpm,
                "end_beat": end.beat,
                "end_wall_seconds": end_seconds,
                "end_wall_time": format_wall_time(end_seconds, context["precision"]),
            }
        append_event(events, event)


def build_time_signature_events(events, time_signature_events, context):
    """
    Add time-signature change events to the timeline.

    These rows expose the normalized map, including its initial fallback
    event. They use the common timing lookups rather than treating changes
    in denominator as tempo changes; musical notation and wall time are
    separate computations.
    """
    if "time_signature" not in context["event_types"]:
        return

    include_details = context["include_details"]

    for signature_event in time_signature_events:
        event = build_base_event(
            "time_signature",
            signature_event.beat,
            **context["base"],
        )
        event.name = "Time Signature"
        event.value = f"{signature_event.numerator}/{signature_event.denominator}"
        event.source = "main_track_automation"
        if include_details:
            event.details = {
                "numerator": signature_event.numerator,
                "denominator": signature_event.denominator,
            }
        append_event(events, event)


def build_key_events(events, raw_data, context):
    """
    Add session and clip key/scale events when ScaleInformation is present.

    Session scale information, when present, appears at beat zero.
    Clip key rows require a known start position and a nonempty scale
    label. Metadata can describe scale mode being off; this exporter
    reports that state and does not infer harmony from audio or MIDI notes.
    """
    if "key" not in context["event_types"]:
        return

    include_details = context["include_details"]
    session_key = scale_label(raw_data.session_scale)

    if session_key:
        event = build_base_event("key", 0.0, **context["base"])
        event.name = "Session Key"
        event.value = session_key
        event.key = session_key
        event.source = "session_scale"
        if include_details:
            event.details = {
                "root": raw_data.session_scale.root,
                "scale_id": raw_data.session_scale.name,
                "in_key": raw_data.session_scale.in_key,
            }
        append_event(events, event)

    # A clip's scale describes a property at its own start, not a global key
    # change. Skip missing boundaries rather than inventing a position for the key.
    for clip in raw_data.clips:
        if clip.start_beat is None:
            continue

        key = scale_label(clip.scale)

        if not key:
            continue

        event = build_base_event("key", clip.start_beat, **context["base"])
        event.name = clip.name
        event.value = key
        event.key = key
        event.event_id = clip.clip_id
        event.source = f"{clip.clip_type}_clip_scale"
        event.source_path = clip.path or clip.relative_path
        event.sample_rate = clip.sample_rate
        event.bit_depth = clip.bit_depth
        if include_details:
            event.details = {
                "root": clip.scale.root,
                "scale_id": clip.scale.name,
                "in_key": clip.scale.in_key,
            }
        append_event(events, event)


def build_locator_events(events, locators, context):
    """
    Add arrangement locator events without modifying locator labels.

    Rows preserve ALS labels and IDs at absolute session positions.
    This differs from the locator tracklist tool's normalization and user
    offsets; use absolute_seconds when cross-checking the two tools.
    """
    if "locator" not in context["event_types"]:
        return

    include_details = context["include_details"]

    for locator in locators:
        event = build_base_event("locator", locator.beat, **context["base"])
        event.name = locator.name
        event.value = locator.name
        event.event_id = locator.locator_id
        event.source = "arrangement_locator"
        if include_details:
            event.details = {"locator_id": locator.locator_id}
        append_event(events, event)


def build_clip_events(events, clips, context):
    """
    Add clip start and end boundary events.

    Start and end rows are independent: a clip with only one known
    boundary may still contribute that row. An end row gains a duration
    only when start time is known. Duration comes from integrated session
    beats, not the source sample's frame count, and clamps reversed bounds
    to zero rather than reporting a negative duration.
    """
    wants_start = "clip_start" in context["event_types"]
    wants_end = "clip_end" in context["event_types"]

    if not wants_start and not wants_end:
        return

    for clip in clips:
        if wants_start and clip.start_beat is not None:
            event = build_base_event("clip_start", clip.start_beat, **context["base"])
            populate_clip_event(event, clip, context["include_details"])
            append_event(events, event)

        if wants_end and clip.end_beat is not None:
            event = build_base_event("clip_end", clip.end_beat, **context["base"])
            populate_clip_event(event, clip, context["include_details"])

            if clip.start_beat is not None:
                start_seconds = context["base"]["beat_to_seconds"](clip.start_beat)
                event.duration_seconds = max(0.0, event.seconds - start_seconds)
                if context["include_details"]:
                    event.details["start_beat"] = clip.start_beat
                    event.details["duration_seconds"] = event.duration_seconds

            append_event(events, event)


def populate_clip_event(event, clip, include_details):
    """
    Fill clip-specific fields shared by clip_start and clip_end rows.

    Mutate the supplied TimelineEvent in place. Both boundary builders
    use identical payload rules, including stored-path preference over
    RelativePath. A fresh details dictionary is created only when enabled,
    so an end row can later add its duration without affecting a start row.
    """
    event.name = clip.name
    event.value = clip.clip_type
    event.event_id = clip.clip_id
    event.source = f"{clip.clip_type}_clip"
    event.source_path = clip.path or clip.relative_path
    event.sample_rate = clip.sample_rate
    event.bit_depth = clip.bit_depth
    if include_details:
        event.details = {
            "clip_id": clip.clip_id,
            "clip_type": clip.clip_type,
            "sample_rate": clip.sample_rate,
            "bit_depth": clip.bit_depth,
            "default_duration_samples": clip.default_duration_samples,
            "relative_path": clip.relative_path,
            "existing_audio_path": clip.existing_audio_path,
        }


def build_grid_events(events, time_signature_events, context, end_beat):
    """
    Add optional bar and beat grid events through the end of the song.

    Generate rows separately within each time-signature section using its
    numerator and denominator. ``end_beat`` is a quarter-note boundary;
    sections after it are skipped. Boundaries are inclusive with a small
    numeric tolerance, so a signature boundary can be visited by both
    adjacent sections. Bar and beat-one rows intentionally remain separate
    and share timing values rather than being deduplicated.
    """
    grid_mode = context["grid"]

    if grid_mode == "none":
        return

    # The next signature or chosen endpoint bounds this section. Grid rows
    # follow the active meter independently of clip/event selection; a later sort
    # will place them alongside source-derived rows at shared times.
    for index, signature_event in enumerate(time_signature_events):
        section_end = (
            time_signature_events[index + 1].beat
            if index + 1 < len(time_signature_events)
            else end_beat
        )
        section_end = min(section_end, end_beat)

        if section_end < signature_event.beat:
            continue

        bar_length = beats_per_bar(signature_event)
        displayed_beat_size = beat_unit_size(signature_event)
        bar_beat = signature_event.beat

        while bar_beat <= section_end + 1e-9:
            bar_event = build_base_event("bar", bar_beat, **context["base"])
            bar_event.name = f"Bar {bar_event.bar_number}"
            bar_event.value = bar_event.song_position
            bar_event.source = "generated_grid"
            append_event(events, bar_event)

            if grid_mode == "beats":
                beat_index = 0

                while beat_index < signature_event.numerator:
                    beat_position = bar_beat + beat_index * displayed_beat_size

                    if beat_position <= section_end + 1e-9:
                        # A bar and its first displayed beat are distinct exported rows at the
                        # same position. Copy the bar's timing spine to keep their values identical
                        # and avoid another tempo/signature lookup.
                        if beat_index == 0:
                            beat_event = build_event_with_shared_timing(
                                "beat",
                                bar_event,
                            )
                        else:
                            beat_event = build_base_event(
                                "beat",
                                beat_position,
                                **context["base"],
                            )
                        beat_event.name = (
                            f"Bar {beat_event.bar_number} Beat "
                            f"{beat_event.displayed_beat}"
                        )
                        beat_event.value = beat_event.song_position
                        beat_event.source = "generated_grid"
                        append_event(events, beat_event)

                    beat_index += 1

            bar_beat += bar_length


def build_song_end_event(events, context, end_beat):
    """Add one explicit event marking the detected or user-specified end."""
    if "song_end" not in context["event_types"]:
        return

    event = build_base_event("song_end", end_beat, **context["base"])
    event.name = "Song End"
    event.value = event.song_position
    event.source = "detected_end"
    if context["include_details"]:
        event.details = {"end_beat": end_beat}
    append_event(events, event)


def build_parse_options(
    event_types,
    columns,
    grid,
    end_beat_override,
    sample_rate_override,
):
    """
    Return the narrowest XML parse options that preserve requested output.

    Clip and media regions are the expensive optional parts of the ALS stream.
    We still collect them when they directly produce events, when clip scale
    data may produce key events, when clip timing is needed for the exported
    end/grid boundary, or when sample references are needed for sample indexes.

    The returned options affect both cost and available evidence. A clip
    may be needed solely to detect the end or sample rate even when no
    clip rows are selected. Supplying explicit end/rate overrides can remove
    those dependencies. Header inspection is reserved for bit-depth or
    details columns, so lightweight exports avoid optional filesystem work.
    """
    selected_event_types = set(event_types)
    selected_columns = set(columns)

    needs_clip_events = bool(
        {"clip_start", "clip_end"}.intersection(selected_event_types)
    )
    needs_clip_keys = "key" in selected_event_types
    # A grid or song-end marker needs clip timing to infer a boundary unless
    # the caller supplied one. Omitting clip rows alone does not make clips
    # irrelevant to the requested result.
    needs_clip_end_for_timeline_length = (
        end_beat_override is None
        and (grid != "none" or "song_end" in selected_event_types)
    )
    # Without a user-specified target rate, sample-index/media-rate columns
    # need source sample evidence. Explicit overrides can remove this discovery
    # work when no other requested field requires media facts.
    needs_detected_sample_rate = (
        sample_rate_override is None
        and bool({"sample_index", "sample_rate", "bit_depth"}.intersection(selected_columns))
    )
    needs_clip_media_columns = bool(
        {"source_path", "sample_rate", "bit_depth", "details"}.intersection(
            selected_columns
        )
        and (needs_clip_events or needs_clip_keys)
    )

    collect_clips = (
        needs_clip_events
        or needs_clip_keys
        or needs_clip_end_for_timeline_length
        or needs_detected_sample_rate
    )
    collect_clip_media = collect_clips and (
        needs_detected_sample_rate or needs_clip_media_columns
    )
    # ALS SampleRef already records default rate information. Header I/O is
    # reserved for bit depth or richer details rather than every sample-index
    # export, keeping cheap core maps independent of source-library access.
    inspect_audio_files = collect_clip_media and (
        "bit_depth" in selected_columns or "details" in selected_columns
    )

    return TimelineParseOptions(
        collect_session_scale="key" in selected_event_types,
        collect_clips=collect_clips,
        collect_clip_media=collect_clip_media,
        inspect_audio_files=inspect_audio_files,
    )


def sorted_events(events):
    """
    Sort by wall time, then beat, then event-kind order, then parse order.

    Keep simultaneous source rows, generated bar/beat rows, and duplicate
    markers distinct. The family-priority table gives readable grouping at
    an equal position; insertion sequence resolves the remaining ties.
    Changing this order changes exported row order and fixture expectations.
    """
    return sorted(
        events,
        key=lambda event: (
            event.seconds,
            event.beat,
            EVENT_SORT_ORDER.get(event.event_type, 500),
            event.sequence,
        ),
    )


def extract_timeline(
    als_path,
    grid="none",
    event_types=DEFAULT_EVENT_TYPES,
    columns=DEFAULT_COLUMNS,
    end_beat_override=None,
    sample_rate_override=None,
    precision=DEFAULT_PRECISION,
):
    """
    Parse the Ableton file and build exported timeline events plus metadata.

    Return ``(sorted_events, TimelineMetadata)`` without writing outputs.
    The caller supplies already validated column/event selections, a grid
    mode, optional nonnegative end beat, positive optional export rate,
    and nonnegative precision. This function computes optional-data needs
    first, then parses, normalizes maps, constructs shared lookups, selects
    metadata, builds each family, and finally sorts the combined events.

    Builders share context but do not normalize source times independently.
    Keep the construction sequence and append_event tie-breaker together
    when adding event families. Output selection does not imply source
    availability: unknown metadata remains explicit rather than fabricated.
    """
    parse_options = build_parse_options(
        event_types,
        columns,
        grid,
        end_beat_override,
        sample_rate_override,
    )
    # 1. Read only the data implied by this export shape.
    # 2. Normalize initial/duplicate timing points before constructing lookups.
    # Every event family must use the same normalized maps for consistent timing.
    raw_data = parse_als_timeline_data(als_path, parse_options=parse_options)
    tempo_events = normalized_tempo_events(raw_data.tempo_events)
    time_signature_events = normalized_time_signature_events(
        raw_data.time_signature_events,
        raw_data.manual_time_signature_value,
    )
    beat_to_seconds = build_beat_to_seconds_converter(tempo_events)
    tempo_at_beat = build_tempo_at_beat_lookup(tempo_events)
    time_signature_context_at_beat = build_time_signature_context(
        time_signature_events
    )
    sample_rate, sample_rate_source, detected_rates = choose_sample_rate(
        raw_data,
        sample_rate_override,
    )
    bit_depth_values = detected_bit_depths(raw_data)
    end_beat = (
        end_beat_override
        if end_beat_override is not None
        else detected_end_beat(raw_data, tempo_events, time_signature_events)
    )
    end_seconds = beat_to_seconds(end_beat)
    # Builders share timing functions, selected families, and formatting
    # policy through this run-local context. The nested base dictionary contains
    # exactly the keyword arguments accepted by build_base_event.
    context = {
        "grid": grid,
        "event_types": tuple(event_types),
        "include_details": "details" in columns,
        "precision": precision,
        "base": {
            "beat_to_seconds": beat_to_seconds,
            "tempo_at_beat": tempo_at_beat,
            "time_signature_context_at_beat": time_signature_context_at_beat,
            "sample_rate": sample_rate,
        },
    }
    events = []

    # Build in a fixed sequence, assigning append_event sequence numbers.
    # Final chronological/family sorting happens only after all families have
    # contributed; individual builders do not need to merge sorted streams.
    build_time_signature_events(events, time_signature_events, context)
    build_tempo_events(events, tempo_events, context)
    build_key_events(events, raw_data, context)
    build_locator_events(events, raw_data.locators, context)
    build_clip_events(events, raw_data.clips, context)
    build_grid_events(events, time_signature_events, context, end_beat)
    build_song_end_event(events, context, end_beat)

    metadata = TimelineMetadata(
        sample_rate=sample_rate,
        sample_rate_source=sample_rate_source,
        detected_sample_rates=detected_rates,
        detected_bit_depths=bit_depth_values,
        bit_depth_source=bit_depth_source(bit_depth_values),
        end_beat=end_beat,
        end_seconds=end_seconds,
        grid=grid,
        event_types=tuple(event_types),
        ableton_creator=raw_data.creator,
        ableton_major_version=raw_data.major_version,
        ableton_minor_version=raw_data.minor_version,
    )

    # Only grid generation and the song-end marker use the chosen end beat.
    # Other families retain their collected source positions, including events
    # beyond an explicit end override.
    return sorted_events(events), metadata


def ensure_parent_directory(path):
    """
    Fail early with a clear message when the output directory is missing.

    This command does not create missing directories. Validate the
    chosen parent before opening an output; permission and other open/write
    failures are translated by the relevant writer. Existing files are
    written directly, so multiple outputs are not an atomic bundle.
    """
    parent = path.parent

    if parent and not parent.exists():
        raise TimelineToolError(
            "Output directory does not exist.",
            [("path", display_path(parent))],
        )


def tsv_value(event, column, precision):
    """
    Format one selected event column for TSV output.

    Return text for every supported column; unknown numeric values use
    blank cells and details use a JSON object encoded into one cell.
    ``csv.writer`` handles separators and quoting after this function.
    Do not copy JSON's numeric-ID coercion here: textual exports preserve
    identifier spelling.
    """
    if column == "wall_time":
        return format_wall_time(event.seconds, precision)

    if column == "wall_seconds":
        return format_decimal(event.seconds, precision)

    if column == "sample_index":
        return "" if event.sample_index is None else str(event.sample_index)

    if column == "event_type":
        return event.event_type

    if column == "song_position":
        return event.song_position

    if column == "absolute_beats":
        return format_decimal(event.beat, precision)

    if column == "tempo_bpm":
        return format_decimal(event.tempo_bpm, precision)

    if column == "time_signature":
        return event.time_signature

    if column == "key":
        return event.key

    if column == "name":
        return event.name

    if column == "value":
        return event.value

    if column == "event_id":
        return event.event_id

    if column == "source":
        return event.source

    if column == "source_path":
        return event.source_path

    if column == "sample_rate":
        return "" if event.sample_rate is None else str(event.sample_rate)

    if column == "bit_depth":
        return "" if event.bit_depth is None else str(event.bit_depth)

    if column == "duration_seconds":
        return format_decimal(event.duration_seconds, precision)

    if column == "details":
        return json.dumps(event.details or {}, ensure_ascii=False, sort_keys=True)

    raise TimelineToolError("Unknown export column requested.", [("column", column)])


def json_value(event, column, precision):
    """
    Return one selected event column as a JSON-friendly value.

    Return typed values, preserving None for unavailable numeric fields.
    Numeric-looking event IDs become JSON integers; other IDs stay text.
    Details are a nested object rather than the TSV-encoded JSON string.
    Column validation normally occurs before this serializer is reached.
    """
    if column == "wall_time":
        return format_wall_time(event.seconds, precision)

    if column == "wall_seconds":
        return round(event.seconds, precision)

    if column == "sample_index":
        return event.sample_index

    if column == "event_type":
        return event.event_type

    if column == "song_position":
        return event.song_position

    if column == "absolute_beats":
        return round(event.beat, precision)

    if column == "tempo_bpm":
        return round(event.tempo_bpm, precision)

    if column == "time_signature":
        return event.time_signature

    if column == "key":
        return event.key

    if column == "name":
        return event.name

    if column == "value":
        return event.value

    if column == "event_id":
        return int(event.event_id) if event.event_id.isdigit() else event.event_id

    if column == "source":
        return event.source

    if column == "source_path":
        return event.source_path

    if column == "sample_rate":
        return event.sample_rate

    if column == "bit_depth":
        return event.bit_depth

    if column == "duration_seconds":
        if event.duration_seconds is None:
            return None
        return round(event.duration_seconds, precision)

    if column == "details":
        return event.details or {}

    raise TimelineToolError("Unknown export column requested.", [("column", column)])


def write_tsv(events, output_path, columns, precision, include_heading_row=True):
    """
    Write timeline events to a tab-separated file.

    Write UTF-8 with explicit newline handling and tab-delimited CSV
    quoting, so tabs/newlines in labels do not silently create extra cells.
    The supplied event order and column order are preserved. The file is
    opened directly for replacement, not through an atomic temporary file.
    """
    ensure_parent_directory(output_path)

    try:
        with output_path.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, delimiter="\t", lineterminator="\n")

            if include_heading_row:
                writer.writerow([COLUMN_HEADERS[column] for column in columns])

            for event in events:
                writer.writerow(
                    [tsv_value(event, column, precision) for column in columns]
                )
    except PermissionError as exc:
        raise TimelineToolError(
            "Permission denied while writing the TSV output file.",
            [("path", display_path(output_path))],
        ) from exc
    except OSError as exc:
        raise TimelineToolError(
            "Unable to write the TSV output file.",
            [("path", display_path(output_path)), ("detail", exc)],
        ) from exc


def metadata_payload(metadata, als_path, precision):
    """
    Return JSON-friendly run metadata.

    Report both requested choices and detected evidence. Source paths are
    absolute for provenance; this intentionally varies between checkouts.
    Map/event calculations stay unrounded until this final export boundary.
    """
    return {
        "generated_by": SCRIPT_NAME,
        "version": SCRIPT_VERSION,
        "source_file": display_path(als_path),
        "ableton": {
            "creator": metadata.ableton_creator,
            "major_version": metadata.ableton_major_version,
            "minor_version": metadata.ableton_minor_version,
        },
        "sample_rate": metadata.sample_rate,
        "sample_rate_source": metadata.sample_rate_source,
        "detected_sample_rates": list(metadata.detected_sample_rates),
        "detected_bit_depths": list(metadata.detected_bit_depths),
        "bit_depth_source": metadata.bit_depth_source,
        "end_beat": round(metadata.end_beat, precision),
        "end_wall_seconds": round(metadata.end_seconds, precision),
        "end_wall_time": format_wall_time(metadata.end_seconds, precision),
        "grid": metadata.grid,
        "event_types": list(metadata.event_types),
    }


def build_json_payload(events, metadata, als_path, columns, precision):
    """
    Build the structured JSON timeline export payload.

    Events contain only selected columns, while metadata is included
    regardless of that selection. This materializes the JSON representation
    in memory before writing; the streaming claim applies to XML reading,
    not to a constant-memory JSON encoder.
    """
    return {
        "metadata": metadata_payload(metadata, als_path, precision),
        "columns": list(columns),
        "events": [
            {column: json_value(event, column, precision) for column in columns}
            for event in events
        ],
    }


def write_json_export(
    events,
    metadata,
    json_path,
    als_path,
    columns,
    precision,
    json_format="pretty",
):
    """
    Write timeline events to JSON in compact or human-readable form.

    Pretty and compact modes change whitespace only. The complete
    payload is assembled before opening the output, but output replacement
    is direct and a late filesystem failure can leave a partial file.
    Known write failures become TimelineToolError for main to report.
    """
    ensure_parent_directory(json_path)
    payload = build_json_payload(events, metadata, als_path, columns, precision)

    if json_format == "compact":
        dump_options = {"ensure_ascii": False, "separators": (",", ":")}
    else:
        dump_options = {"ensure_ascii": False, "indent": 2}

    try:
        with json_path.open("w", encoding="utf-8") as out:
            json.dump(payload, out, **dump_options)
            out.write("\n")
    except PermissionError as exc:
        raise TimelineToolError(
            "Permission denied while writing the JSON output file.",
            [("path", display_path(json_path))],
        ) from exc
    except OSError as exc:
        raise TimelineToolError(
            "Unable to write the JSON output file.",
            [("path", display_path(json_path)), ("detail", exc)],
        ) from exc


def normalize_column_name(raw_column_name):
    """
    Normalize one user-supplied export column name or alias.

    Whitespace, case, hyphen spelling, and the alias table are accepted
    at this boundary. An unknown value raises a user-facing error listing
    valid canonical names; it is not silently omitted from an export.
    """
    normalized = raw_column_name.strip().lower().replace("-", "_")
    normalized = COLUMN_ALIASES.get(normalized, normalized)

    if normalized not in ALL_COLUMNS:
        valid_names = ", ".join(ALL_COLUMNS)
        raise TimelineToolError(
            "Unknown export column requested.",
            [("column", raw_column_name), ("valid", valid_names)],
        )

    return normalized


def normalize_event_type(raw_event_type):
    """
    Normalize one user-supplied event type.

    Only non-grid event families are selectable here. Generated bar and
    beat rows are controlled by the separate grid option, keeping those
    potentially large row sets opt-in even when event types are ``all``.
    """
    normalized = raw_event_type.strip().lower().replace("-", "_")

    if normalized not in ALL_EVENT_TYPES:
        valid_names = ", ".join(ALL_EVENT_TYPES)
        raise TimelineToolError(
            "Unknown event type requested.",
            [("event_type", raw_event_type), ("valid", valid_names)],
        )

    return normalized


def dedupe(items):
    """
    Return items in order, keeping only the first instance of each.

    First occurrence wins. A set alone would lose the caller's requested
    column or event-type order, which must survive into TSV/JSON metadata.
    """
    seen = set()
    deduped = []

    for item in items:
        if item not in seen:
            deduped.append(item)
            seen.add(item)

    return tuple(deduped)


def parse_column_list(raw_columns):
    """
    Parse a comma-separated column list from the command line.

    A missing option selects the default columns. Empty comma-separated
    items are ignored, but a list with no meaningful tokens is an error.
    ``all`` and ``default`` expand in place before ordered deduplication.
    """
    if raw_columns is None:
        return DEFAULT_COLUMNS

    columns = []

    for raw_column in raw_columns.split(","):
        token = raw_column.strip()

        if not token:
            continue

        normalized = token.lower().replace("-", "_")

        if normalized in ("all", "default"):
            columns.extend(DEFAULT_COLUMNS)
        else:
            columns.append(normalize_column_name(token))

    if not columns:
        raise TimelineToolError(
            "No export columns were selected.",
            [("columns", raw_columns)],
        )

    return dedupe(columns)


def parse_event_type_list(raw_event_types):
    """
    Parse a comma-separated event-type list from the command line.

    Parsing mirrors column selection, but the allowed names come from
    ALL_EVENT_TYPES. A completely empty selection is rejected rather than
    silently exporting only an optional grid.
    """
    if raw_event_types is None:
        return DEFAULT_EVENT_TYPES

    event_types = []

    for raw_event_type in raw_event_types.split(","):
        token = raw_event_type.strip()

        if not token:
            continue

        normalized = token.lower().replace("-", "_")

        if normalized in ("all", "default"):
            event_types.extend(DEFAULT_EVENT_TYPES)
        else:
            event_types.append(normalize_event_type(token))

    if not event_types:
        raise TimelineToolError(
            "No event types were selected.",
            [("event_types", raw_event_types)],
        )

    return dedupe(event_types)


def parse_args():
    """
    Parse command-line arguments and validate simple numeric options.

    Argument parsing handles shape/choice failures and exits with code 2.
    Numeric guards cover nonnegative precision/end beat and a positive
    sample rate. Comma-separated column/event aliases are resolved later
    in run, where their errors use the ordinary TimelineToolError boundary.
    """
    parser = TimelineArgumentParser(
        description="Extract a precise Ableton arrangement timeline to TSV/JSON.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/extract_timeline.py song.als\n"
            "  python3 src/extract_timeline.py song.als --output=song.timeline.tsv\n"
            "  python3 src/extract_timeline.py song.als --json=song.timeline.json\n"
            "  python3 src/extract_timeline.py song.als --grid=bars\n"
            "  python3 src/extract_timeline.py song.als --grid=beats\n"
            "  python3 src/extract_timeline.py song.als --event-types=tempo,time_signature,key,locator\n"
            "  python3 src/extract_timeline.py song.als --columns=wall_time,event_type,name,value"
        ),
    )

    parser.add_argument(
        "als_path",
        help="Path to the Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )

    parser.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="Output TSV path. Default: <input filename>.timeline.tsv in the current directory.",
    )

    parser.add_argument(
        "-j",
        "--json",
        metavar="PATH",
        help="Also write a JSON timeline export to PATH.",
    )

    parser.add_argument(
        "--json-format",
        choices=("pretty", "compact"),
        default="pretty",
        help="JSON formatting style. Default: pretty.",
    )

    parser.add_argument(
        "--grid",
        choices=("none", "bars", "beats"),
        default="none",
        help="Add generated musical grid rows. Default: none.",
    )

    parser.add_argument(
        "--precision",
        type=int,
        default=DEFAULT_PRECISION,
        help=f"Decimal places for wall time and numeric fields. Default: {DEFAULT_PRECISION}.",
    )

    parser.add_argument(
        "--sample-rate",
        type=int,
        metavar="HZ",
        help="Override the sample rate used for sample-index calculations.",
    )

    parser.add_argument(
        "--end-beat",
        type=float,
        metavar="BEAT",
        help="Override the beat where grid generation and song-end reporting stop.",
    )

    parser.add_argument(
        "--event-types",
        metavar="LIST",
        help="Comma-separated event types. Default: all.",
    )

    parser.add_argument(
        "--columns",
        metavar="LIST",
        help="Comma-separated TSV/JSON columns. Default: all.",
    )

    parser.add_argument(
        "--no-heading-row",
        "--no-header",
        action="store_true",
        help="Omit the TSV heading row entirely.",
    )

    args = parser.parse_args()

    if args.precision < 0:
        parser.error("--precision must be 0 or greater")

    if args.sample_rate is not None and args.sample_rate <= 0:
        parser.error("--sample-rate must be greater than 0")

    if args.end_beat is not None and args.end_beat < 0:
        parser.error("--end-beat must be 0 or greater")

    return args


def run(args):
    """
    Run the extraction workflow and return the values needed for reporting.

    Always write the TSV first, then optional JSON from the same events.
    Return report data instead of printing it; main controls output streams
    and exit status. Elapsed time starts after argument/path selection and
    covers parsing, event construction, and writes, as consumed by
    scripts/benchmark_validation.py.
    """
    als_path = user_path(args.als_path)
    output_path = user_path(args.output) if args.output else default_output_path(als_path)
    json_path = user_path(args.json) if args.json else None
    columns = parse_column_list(args.columns)
    event_types = parse_event_type_list(args.event_types)
    started_at = time.perf_counter()

    events, metadata = extract_timeline(
        als_path,
        grid=args.grid,
        event_types=event_types,
        columns=columns,
        end_beat_override=args.end_beat,
        sample_rate_override=args.sample_rate,
        precision=args.precision,
    )

    # TSV is the mandatory output and is written before optional JSON. A later
    # JSON write error is reported as failure, but it does not roll back the TSV;
    # this workflow does not provide an atomic multi-file transaction.
    write_tsv(
        events,
        output_path=output_path,
        columns=columns,
        precision=args.precision,
        include_heading_row=not args.no_heading_row,
    )

    rows = [
        ("input", display_path(als_path)),
        ("events", len(events)),
        ("grid", args.grid),
        ("sample rate", metadata.sample_rate or "not detected"),
        ("output", display_path(output_path)),
    ]

    if json_path:
        write_json_export(
            events,
            metadata,
            json_path=json_path,
            als_path=als_path,
            columns=columns,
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
    """
    CLI entry point.

    Argument errors exit with 2 before the runtime error handler. Known
    read/export errors print to stderr and exit with 1; a completed workflow
    prints its summary to stdout and exits with the result's code. Imported
    helper calls do not run this entry point because of the module guard.
    """
    args = parse_args()

    try:
        result = run(args)
    except TimelineToolError as exc:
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
