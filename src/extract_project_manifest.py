#!/usr/bin/env python3

"""
Extract a structured project inventory from an Ableton session.

The parser retains one complete top-level track subtree at a time, preserving
enough parent context for clips, racks, devices, samples, and other file-backed
assets without building the full uncompressed XML tree in memory.

This module is both the Project Manifest command and the shared extraction
layer used by check_project_health.py, diff_als_semantic.py, and
audit_project.py. A "manifest" is an inventory of records read from one
Live Set; it does not load Live, instantiate plug-ins, or open audio streams.
Filesystem checks only establish what this computer can find at read time.

Follow main() -> run() -> parse_project_manifest() to understand the CLI.
Parsing first accumulates records in ProjectManifest, then serializers below
turn that same object into Markdown, JSON, and tab-separated tables (TSV).
For cross-report policy, continue to build_health_findings() in
check_project_health.py or semantic_snapshot() in diff_als_semantic.py.

See ``docs/Project Manifest.md`` for CLI and output documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International
"""

import argparse
import csv
from dataclasses import dataclass, field
import gzip
import json
import os
from pathlib import Path
import re
import sys
import time
import xml.etree.ElementTree as ET
import zlib

from extract_locators import (
    LOCATOR_XML_INTERESTING_END_TAGS,
    LOCATOR_XML_INTERESTING_TAGS,
    LocatorToolError,
    LocatorXMLCollector,
)

SCRIPT_NAME = "extract_project_manifest.py"
SCRIPT_VERSION = "2026.12.16"
REPORT_TITLE = "Project Manifest Results"
XML_READ_CHUNK_SIZE = 4 * 1024 * 1024

# These are the XML track/device spellings this extractor recognizes. MainTrack
# and PreHearTrack are handled through streamed FileRefs instead of TrackRecord
# entries below. Extending a tag map changes exported counts, health findings,
# and semantic signatures, so validate all of those consumers together.
TRACK_TAGS = {
    "AudioTrack": "audio",
    "MidiTrack": "midi",
    "GroupTrack": "group",
    "ReturnTrack": "return",
    "MasterTrack": "master",
}
CLIP_TAGS = {"AudioClip": "audio", "MidiClip": "midi"}
PLUGIN_DEVICE_FORMATS = {
    "AuPluginDevice": "AU",
    "VstPluginDevice": "VST",
    "Vst3PluginDevice": "VST3",
    "PluginDevice": "Plugin",
    "MxDevice": "Max for Live",
}
PLUGIN_INFO_FORMATS = {
    "AuPluginInfo": "AU",
    "VstPluginInfo": "VST",
    "Vst3PluginInfo": "VST3",
    "PluginInfo": "Plugin",
}
# Extensions are classification hints for file references, not decoder support.
# Explicit SampleRef context takes precedence over these filename heuristics.
PRESET_EXTENSIONS = {
    ".adg",
    ".adv",
    ".agr",
    ".alc",
    ".alp",
    ".aupreset",
    ".fxb",
    ".fxp",
    ".vstpreset",
}
AUDIO_EXTENSIONS = {
    ".aif",
    ".aiff",
    ".caf",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".wav",
}
VIDEO_EXTENSIONS = {".avi", ".m4v", ".mov", ".mp4", ".mpeg", ".mpg"}

# Presentation colors use xterm-256 escape sequences. stream_supports_color()
# keeps these out of redirected reports and honors the user's NO_COLOR setting.
ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
FG_GREEN = "\033[38;5;114m"
FG_RED = "\033[38;5;203m"
FG_YELLOW = "\033[38;5;221m"
FG_MUTED = "\033[38;5;244m"
FG_VALUE = "\033[38;5;250m"
FG_TITLE = "\033[38;5;153m"


class ProjectManifestError(Exception):
    """Represent a user-facing failure with structured context for CLI reporting.

    problem is the concise explanation; details is an ordered list of label/value
    pairs such as input path or underlying OS error. main() displays these rather
    than a traceback. Health, diff, and audit import this same exception type.
    """

    def __init__(self, problem, details=None):
        """Store the error summary and an ordered, optional list of report details.

        An omitted or empty details value becomes a fresh list. The exception also
        initializes Exception's message so normal exception inspection remains useful.
        """
        super().__init__(problem)
        self.problem = problem
        self.details = details or []


class ManifestArgumentParser(argparse.ArgumentParser):
    """Format invalid CLI usage using the toolkit's status-report convention.

    Usage failures terminate with code 2 before run() starts. Runtime failures use
    ProjectManifestError and code 1, so callers can distinguish the two cases.
    """

    def error(self, message):
        """Write an argument error to stderr and stop parsing with exit code 2.

        The status renderer is reused, but no extraction or output-directory creation
        has happened at this point. This method raises SystemExit rather than returning.
        """
        print_report(
            "error",
            [("problem", message)],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        raise SystemExit(2)


@dataclass
class TrackRecord:
    """Describe one supported top-level track and the records found inside it.

    track_index is a one-based encounter position assigned by the parser; track_id
    is Live's stored identifier and may be empty. Type/name/color come from XML.
    Counts are populated only after the complete subtree has been inspected.
    Devices in nested racks contribute to the containing top-level track's totals.
    """

    track_index: int
    track_id: str
    track_type: str
    name: str
    color: str = ""
    clip_count: int = 0
    audio_clip_count: int = 0
    midi_clip_count: int = 0
    frozen_clip_count: int = 0
    disabled_clip_count: int = 0
    device_count: int = 0
    plugin_count: int = 0
    native_device_count: int = 0


@dataclass
class ClipRecord:
    """Keep one audio or MIDI clip occurrence and its containing track context.

    start_beat/end_beat are raw XML strings in Ableton beat units, not seconds.
    The optional sample fields also remain strings, preserving missing values as
    empty strings. Default duration is measured in sample frames and default sample
    rate in frames per second. area identifies main or freeze sequencer ancestry;
    an empty area means neither recognized container was found.
    """

    clip_id: str
    clip_type: str
    track_index: int
    track_id: str
    track_name: str
    track_type: str
    name: str
    start_beat: str = ""
    end_beat: str = ""
    disabled: str = ""
    area: str = ""
    path: str = ""
    relative_path: str = ""
    original_file_size: str = ""
    original_crc: str = ""
    default_sample_rate: str = ""
    default_duration_samples: str = ""


@dataclass
class SampleRecord:
    """Aggregate audio-clip references that share the stored sample identity.

    key combines stored paths, original byte size, and original CRC; it is not a
    content hash calculated by this tool. usage_count counts occurrences, whereas
    tracks/clips are sets of distinct display names. Resolution is attempted only
    when a key is first seen; exists reflects a regular file found on this host.
    """

    key: str
    path: str = ""
    relative_path: str = ""
    original_file_size: str = ""
    original_crc: str = ""
    default_sample_rate: str = ""
    default_duration_samples: str = ""
    usage_count: int = 0
    tracks: set = field(default_factory=set)
    clips: set = field(default_factory=set)
    resolved_path: str = ""
    exists: bool = False


@dataclass
class AssetRecord:
    """Aggregate any recognized file-backed reference, including non-audio assets.

    Assets are broader than SampleRecord: they include presets, Max for Live
    devices, and other FileRef contexts. Paths, original byte size, and CRC remain
    stored strings. Context sets collect distinct reference kinds, track names,
    and device names. inside_project is containment under the ALS file's directory,
    not proof that Live's Collect All and Save operation was performed.
    """

    key: str
    asset_type: str
    path: str = ""
    relative_path: str = ""
    original_file_size: str = ""
    original_crc: str = ""
    usage_count: int = 0
    reference_types: set = field(default_factory=set)
    tracks: set = field(default_factory=set)
    devices: set = field(default_factory=set)
    resolved_path: str = ""
    exists: bool = False
    inside_project: bool = False


@dataclass
class DeviceRecord:
    """Describe a device occurrence within one top-level track's device traversal.

    device_index is one-based across all Devices containers visited in that track,
    including nested racks. It is not a globally stable plug-in identity. Enabled
    and placeholder use "true", "false", or an empty string for unavailable data.
    Category separates third-party plug-ins from the native/Max for Live grouping;
    these classifications describe the file, not whether a device can load here.
    """

    track_index: int
    track_id: str
    track_name: str
    track_type: str
    device_index: int
    device_id: str
    device_type: str
    name: str
    user_name: str = ""
    manufacturer: str = ""
    format: str = ""
    category: str = ""
    enabled: str = ""
    placeholder: str = ""
    preset_name: str = ""
    chain_path: str = ""


@dataclass
class ProjectManifest:
    """Own the complete exported inventory for one source Live Set.

    Track, clip, and device lists retain traversal order. Sample and asset maps
    deduplicate by stored-reference keys while preserving occurrence counts and
    context sets. Each instance owns fresh mutable collections via default_factory.
    Timing counts are raw events from LocatorXMLCollector, before tempo-map
    normalization; all three remain zero if recognized timing data is invalid.
    """

    source_file: str
    ableton_creator: str = ""
    ableton_major_version: str = ""
    ableton_minor_version: str = ""
    locator_count: int = 0
    tempo_event_count: int = 0
    time_signature_event_count: int = 0
    tracks: list = field(default_factory=list)
    clips: list = field(default_factory=list)
    samples: dict = field(default_factory=dict)
    assets: dict = field(default_factory=dict)
    devices: list = field(default_factory=list)


def stream_supports_color(stream):
    """Return whether this specific output stream should receive ANSI colors.

    Redirected streams stay plain, NO_COLOR disables styling, and TERM=dumb avoids
    terminal control sequences. The supplied stream may be stdout or stderr.
    """
    return (
        hasattr(stream, "isatty")
        and stream.isatty()
        and os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM") != "dumb"
    )


def colorize(text, color, *, stream=sys.stdout, bold=False):
    """Return styled text for a compatible stream, or the input text unchanged.

    This does not write output. Reset codes are appended so one field's color
    cannot accidentally style following fields in the same report.
    """
    if not stream_supports_color(stream):
        return text

    prefix = ANSI_BOLD if bold else ""
    return f"{prefix}{color}{text}{ANSI_RESET}"


def print_kv(label, value, *, stream=sys.stdout):
    """Write one indented, aligned label/value row to the requested stream.

    Values are converted to text only for presentation. The label width is a
    minimum, so unusually long labels are not truncated.
    """
    label_text = colorize(f"{label:<10}", FG_MUTED, stream=stream)
    value_text = colorize(str(value), FG_VALUE, stream=stream)
    print(f"  {label_text} {value_text}", file=stream)


def print_report(status, rows, *, stream=sys.stdout, status_color=FG_GREEN):
    """Write the CLI report title, status, and caller-ordered detail rows.

    This presentation helper does not choose exit codes or severity. main() passes
    the policy result from run(), keeping display separate from extraction.
    """
    title = colorize(REPORT_TITLE, FG_TITLE, stream=stream, bold=True)
    print(title, file=stream)
    print_kv("status", colorize(status, status_color, stream=stream), stream=stream)

    for label, value in rows:
        print_kv(label, value, stream=stream)


def format_elapsed(started_at):
    """Format seconds elapsed since a perf_counter start reading.

    The caller must use the same monotonic clock for started_at. Three decimal
    places form the elapsed field consumed by scripts/benchmark_validation.py.
    """
    return f"{time.perf_counter() - started_at:.3f}s"


def display_path(path):
    """Return an expanded absolute path for reports without requiring existence.

    resolve(strict=False) normalizes components and any resolvable symlinks. This
    is presentation/canonicalization, not a check that the target file is present.
    """
    return str(Path(path).expanduser().resolve(strict=False))


def user_path(raw_path):
    """Expand a user-provided home shorthand while retaining relative-path meaning.

    Relative CLI paths remain relative to the process working directory. Input
    existence and readability are checked later when the parser opens the file.
    """
    return Path(raw_path).expanduser()


def default_output_dir(als_path):
    """Place the default report directory under the current working directory.

    The full input filename is retained, including .als; the resulting sibling in
    the current directory is named <filename>.project-manifest. It is not placed
    alongside an input located in some other directory.
    """
    return Path.cwd() / f"{als_path.name}.project-manifest"


def ensure_output_dir(path):
    """Create the report directory and missing parents, or raise a reportable error.

    Existing directories are reused, so later writers may replace named report
    files. This does not clear old outputs or provide a transactional bundle.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while creating the output directory.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to create the output directory.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def bool_text(raw_value):
    """Normalize an optional XML boolean to "true", "false", or an empty string.

    Missing/empty stays unknown. Only case-insensitive text "true" is true;
    every other nonempty value becomes false. Do not treat this as a general
    numeric or human-language boolean parser.
    """
    if raw_value is None or raw_value == "":
        return ""
    return "true" if str(raw_value).lower() == "true" else "false"


def value_at(element, path, default=""):
    """Read a Value attribute at an ElementTree child path, using the supplied default.

    Paths describe XML structure, not filesystem paths. A missing element or a
    missing Value attribute returns default; a present empty attribute stays empty.
    Callers must supply a real Element rather than None.
    """
    found = element.find(path)
    if found is None:
        return default
    return found.attrib.get("Value", default)


def first_value_at(element, paths, default=""):
    """Read the first nonempty Value from the supplied XML paths in priority order.

    Empty strings and None fall through to the next candidate. This order is
    significant when Live stores multiple names or preset-reference forms.
    """
    for path in paths:
        value = value_at(element, path, "")
        if value not in ("", None):
            return value
    return default


def direct_child_value(element, tag_name, default=""):
    """Read a Value from one named direct child without searching descendants.

    Device subtrees may contain similarly named children inside nested plug-ins or
    racks. Restricting the lookup prevents those values from naming the outer device.
    """
    child = element.find(f"./{tag_name}")
    if child is None:
        return default
    return child.attrib.get("Value", default)


def safe_text(value):
    """Collapse embedded line breaks while preserving other text for report cells.

    None becomes an empty string. This helper is not complete CSV or Markdown
    escaping: TSV writers still use csv.writer and Markdown tables escape pipes.
    """
    if value is None:
        return ""
    return " ".join(str(value).splitlines())


def display_device_type(device_type):
    """Build a readable fallback label from a device's CamelCase XML tag.

    This is presentation only, including special handling for EQ and MX. It must
    not be used to infer vendor identity or match installed plug-in binaries.
    """
    if not device_type:
        return ""
    spaced = re.sub(r"(?<!^)(?=[A-Z])", " ", device_type)
    return spaced.replace("E Q", "EQ").replace("M X", "MX")


def candidate_sample_paths(clip, als_path):
    """Return ordered path candidates for a clip's sample reference.

    The shared asset resolver owns absolute-versus-relative precedence. This
    wrapper keeps sample resolution consistent with the broader asset inventory.
    """
    return candidate_asset_paths(clip.path, clip.relative_path, als_path)


def candidate_asset_paths(path, relative_path, als_path):
    """Build deduplicated candidate paths in stored-path then relative-path order.

    RelativePath is interpreted against the ALS file's directory unless already
    absolute. The stored Path receives home expansion but no existence check here.
    Deduplication uses the path text, so distinct spellings of the same resolved
    file can remain separate candidates. The first existing regular file wins later.
    """
    candidates = []

    # Prefer the explicit stored path, but keep the relative reference as a
    # fallback for projects moved between computers or directories.
    if path:
        candidates.append(Path(path).expanduser())

    if relative_path:
        relative = Path(relative_path)
        candidates.append(relative if relative.is_absolute() else als_path.parent / relative)

    deduped = []
    seen = set()

    # Deduplicate before probing disk. Preserve candidate order because the
    # resolver uses the first usable file rather than the newest or largest.
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        deduped.append(candidate)
        seen.add(key)

    return deduped


def path_is_inside(candidate, root):
    """Test lexical containment of normalized Path objects, including root itself.

    Callers resolve candidate and root before calling when symlinks matter.
    relative_to supplies Python 3.9-compatible containment without string-prefix
    mistakes such as treating /project-extra as a child of /project.
    """
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def asset_type_for(reference_type, path, relative_path):
    """Classify a FileRef by its parent context and lowercase filename extension.

    Context takes priority for SampleRef; a sample with an unexpected extension
    still counts as a sample. Extension-based categories are an inventory aid,
    not validation of a file's contents or a claim that Live can decode it.
    """
    suffix = Path(path or relative_path).suffix.lower()

    # Apply context rules before extension heuristics. A preset or source
    # reference may carry the same suffix as a regular audio asset.
    if reference_type == "SampleRef":
        return "sample"
    if suffix == ".amxd":
        return "max_for_live_device"
    if "PresetRef" in reference_type or suffix in PRESET_EXTENSIONS:
        return "preset"
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if reference_type == "OriginalFileRef":
        return "source_reference"
    return "file_reference"


def asset_key_for_reference(asset):
    """Build the asset deduplication key from type and original reference fields.

    A unit-separator character joins the fields. Include both paths and recorded
    size/CRC so references are not collapsed merely because their display names
    match. Local resolution results are excluded, keeping identity file-derived.
    """
    return "\x1f".join(
        (
            asset.asset_type,
            asset.path,
            asset.relative_path,
            asset.original_file_size,
            asset.original_crc,
        )
    )


def nearest_device_record(element, parent_map, device_records):
    """Walk XML parents to find the innermost device owning a file reference.

    parent_map and device_records must belong to the same retained track subtree.
    None means no recognized device ancestor; a track-level asset is still valid.
    """
    current = parent_map.get(element)

    while current is not None:
        if current in device_records:
            return device_records[current]
        current = parent_map.get(current)

    return None


def asset_record_from_file_ref(file_ref, track, parent_map, device_records):
    """Convert a track-local FileRef to an asset occurrence, or skip an empty one.

    A pathless SampleRef may still have useful stored size/CRC identity. Other
    reference types require a path. The returned occurrence starts with usage 1
    and has not yet been resolved; update_asset_manifest performs that work once
    for each unique key after track parsing supplies its device ownership.
    """
    parent = parent_map.get(file_ref)
    reference_type = parent.tag if parent is not None else "FileRef"
    path = value_at(file_ref, "./Path")
    relative_path = value_at(file_ref, "./RelativePath")
    original_file_size = value_at(file_ref, "./OriginalFileSize")
    original_crc = value_at(file_ref, "./OriginalCrc")

    # Skip structurally present but empty references. SampleRef is the one
    # exception where size/CRC alone can still identify useful recorded metadata.
    has_path = bool(path or relative_path)
    if not has_path and reference_type != "SampleRef":
        return None
    if not (has_path or original_file_size or original_crc):
        return None

    asset = AssetRecord(
        key="",
        asset_type=asset_type_for(reference_type, path, relative_path),
        path=path,
        relative_path=relative_path,
        original_file_size=original_file_size,
        original_crc=original_crc,
        usage_count=1,
        reference_types={reference_type},
        tracks={track.name},
    )
    device = nearest_device_record(file_ref, parent_map, device_records)
    if device is not None:
        asset.devices.add(device.name)

    asset.key = asset_key_for_reference(asset)
    return asset


def streamed_asset_record(file_ref, reference_type, track_name):
    """Build a file-reference occurrence outside retained top-level track subtrees.

    MainTrack and PreHearTrack use this path because their XML is cleared while
    streaming. It applies the same inclusion/key rules as track-local references,
    but only a known track label is available; no device-parent map is retained.
    """
    path = value_at(file_ref, "./Path")
    relative_path = value_at(file_ref, "./RelativePath")
    original_file_size = value_at(file_ref, "./OriginalFileSize")
    original_crc = value_at(file_ref, "./OriginalCrc")
    has_path = bool(path or relative_path)

    if not has_path and reference_type != "SampleRef":
        return None
    if not (has_path or original_file_size or original_crc):
        return None

    asset = AssetRecord(
        key="",
        asset_type=asset_type_for(reference_type, path, relative_path),
        path=path,
        relative_path=relative_path,
        original_file_size=original_file_size,
        original_crc=original_crc,
        usage_count=1,
        reference_types={reference_type},
        tracks={track_name} if track_name else set(),
    )
    asset.key = asset_key_for_reference(asset)
    return asset


def sample_key_for_clip(clip):
    """Build a sample key from stored path, relative path, byte size, and CRC.

    Clip names, track names, rate, and duration do not participate in identity.
    Consequently the first occurrence supplies rate/duration metadata and later
    occurrences add usage/context rather than replacing those first values.
    """
    return "\x1f".join(
        (
            clip.path,
            clip.relative_path,
            clip.original_file_size,
            clip.original_crc,
        )
    )


def clip_area(clip, parent_map):
    """Find the nearest recognized main or freeze sequencer ancestor of a clip.

    An empty return value preserves the fact that this parser did not recognize
    the clip's playback area; it does not assert that the clip is unused.
    """
    current = parent_map.get(clip)

    while current is not None:
        if current.tag == "FreezeSequencer":
            return "freeze"
        if current.tag == "MainSequencer":
            return "main"
        current = parent_map.get(current)

    return ""


def chain_path_for_device(device, parent_map):
    """Describe containing Devices/DeviceChain structure from outermost to innermost.

    The path records structural tag names, not rack display names or stable rack
    IDs. It helps a person locate nested devices but is not a reconstruction key.
    """
    names = []
    current = parent_map.get(device)

    while current is not None:
        if current.tag in ("Devices", "DeviceChain"):
            names.append(current.tag)
        current = parent_map.get(current)

    return " > ".join(reversed(names))


def plugin_info_for_device(device):
    """Return the first direct child of PluginDesc when that container exists.

    The observed device schema puts the relevant AU/VST information there. This
    helper does not search arbitrary descendants, avoiding a nested device's info.
    Unknown child tags are still returned for best-effort name/vendor extraction.
    """
    plugin_desc = device.find("./PluginDesc")
    if plugin_desc is None:
        return None

    for child in list(plugin_desc):
        return child

    return None


def preset_name_for_device(device):
    """Read known explicit preset fields, then fall back to a preset-reference path.

    Plug-in product names are not assumed to be preset names. The fallback may be
    a complete file path rather than a short preset title; callers preserve it as
    detected rather than inferring what the device currently sounds like.
    """
    plugin_info = plugin_info_for_device(device)

    if plugin_info is not None:
        for path in (
            "./Preset/AuPreset/Name",
            "./Preset/VstPreset/Name",
            "./Preset/Vst3Preset/Name",
            "./Preset/PluginPreset/Name",
        ):
            value = value_at(plugin_info, path, "")
            if value:
                return value

    return first_value_at(
        device,
        (
            "./LastPresetRef/Value/FilePresetRef/FileRef/Path",
            "./LastPresetRef/Value/AbletonDefaultPresetRef/FileRef/Path",
        ),
    )


def device_record_from_element(device, track, device_index, parent_map):
    """Extract names, classification, and state for one device occurrence.

    track provides the containing top-level context and device_index is assigned
    by parse_track_element. Explicit user names override plug-in names; readable
    XML tags are the last fallback. Missing manufacturer becomes Ableton for the
    native/Max grouping and Unknown for third-party formats. No plug-in is loaded.
    """
    plugin_info = plugin_info_for_device(device)
    user_name = direct_child_value(device, "UserName")
    plugin_name = value_at(plugin_info, "./Name") if plugin_info is not None else ""
    manufacturer = (
        value_at(plugin_info, "./Manufacturer") if plugin_info is not None else ""
    )
    plugin_format = ""

    # Prefer the plug-in description's recognized format. Older or incomplete
    # records may only expose a device tag, so retain a second fallback path.
    if plugin_info is not None:
        plugin_format = PLUGIN_INFO_FORMATS.get(plugin_info.tag, "")

    if not plugin_format:
        plugin_format = PLUGIN_DEVICE_FORMATS.get(device.tag, "Ableton Native")

    # Classification is file metadata. Max for Live stays with the native
    # category here even though its device files also appear in the asset list.
    category = (
        "third_party_plugin"
        if plugin_format not in ("Ableton Native", "Max for Live")
        else "ableton_native_device"
    )

    if not manufacturer:
        manufacturer = "Ableton" if category == "ableton_native_device" else "Unknown"

    name = user_name or plugin_name or display_device_type(device.tag)

    return DeviceRecord(
        track_index=track.track_index,
        track_id=track.track_id,
        track_name=track.name,
        track_type=track.track_type,
        device_index=device_index,
        device_id=device.attrib.get("Id", ""),
        device_type=device.tag,
        name=name,
        user_name=user_name,
        manufacturer=manufacturer,
        format=plugin_format,
        category=category,
        enabled=bool_text(value_at(device, "./On/Manual")),
        placeholder=(
            bool_text(value_at(plugin_info, "./IsPlaceholderDevice"))
            if plugin_info is not None
            else ""
        ),
        preset_name=preset_name_for_device(device),
        chain_path=chain_path_for_device(device, parent_map),
    )


def parse_track_element(track_element, track_index, als_path):
    """Extract records from one complete supported top-level track subtree.

    The caller owns the Element until this function returns and clears it only
    afterward. Building a parent map enables nested-rack and freeze ancestry.
    Passes collect clips, then devices, then assets, because assets can refer to
    device records built in the preceding pass. The returned tuple contains the
    track, clip/device lists, and unresolved sample/asset occurrences for merging.
    als_path is accepted as part of the extraction interface; path resolution is
    performed by the caller's merge functions, not within this track walk.
    """
    track = TrackRecord(
        track_index=track_index,
        track_id=track_element.attrib.get("Id", ""),
        track_type=TRACK_TAGS.get(track_element.tag, track_element.tag),
        name=first_value_at(track_element, ("./Name/UserName",), track_element.tag),
        color=value_at(track_element, "./Color"),
    )
    # ElementTree children do not know their parent. Build this temporary reverse
    # map once while the complete track is retained; nothing in it survives the
    # track's later clear(), and exported records contain ordinary values instead.
    parent_map = {child: parent for parent in track_element.iter() for child in parent}
    clips = []
    devices = []
    sample_updates = []
    asset_updates = []
    device_records = {}

    # 1. Find every supported clip under this top-level track, including clips
    # inside freeze data. Copy values now because the XML subtree will be cleared.
    for clip in track_element.iter():
        if clip.tag not in CLIP_TAGS:
            continue

        clip_type = CLIP_TAGS[clip.tag]
        sample_ref = clip.find("./SampleRef")
        file_ref = sample_ref.find("./FileRef") if sample_ref is not None else None
        record = ClipRecord(
            clip_id=clip.attrib.get("Id", ""),
            clip_type=clip_type,
            track_index=track.track_index,
            track_id=track.track_id,
            track_name=track.name,
            track_type=track.track_type,
            name=clip.attrib.get("Name")
            or value_at(clip, "./Name", "")
            or f"{clip_type.title()} Clip",
            start_beat=clip.attrib.get("Time", ""),
            end_beat=value_at(clip, "./CurrentEnd"),
            disabled=bool_text(value_at(clip, "./Disabled")),
            area=clip_area(clip, parent_map),
            path=value_at(file_ref, "./Path") if file_ref is not None else "",
            relative_path=(
                value_at(file_ref, "./RelativePath") if file_ref is not None else ""
            ),
            original_file_size=(
                value_at(file_ref, "./OriginalFileSize") if file_ref is not None else ""
            ),
            original_crc=(
                value_at(file_ref, "./OriginalCrc") if file_ref is not None else ""
            ),
            default_sample_rate=(
                value_at(sample_ref, "./DefaultSampleRate")
                if sample_ref is not None
                else ""
            ),
            default_duration_samples=(
                value_at(sample_ref, "./DefaultDuration")
                if sample_ref is not None
                else ""
            ),
        )
        clips.append(record)

        # Counts describe occurrences, including disabled and frozen material.
        # Those conditions matter to handoff reports even if the clip does not play.
        if record.disabled == "true":
            track.disabled_clip_count += 1
        if record.area == "freeze":
            track.frozen_clip_count += 1
        if clip_type == "audio":
            track.audio_clip_count += 1
            if record.path or record.relative_path or record.original_crc:
                sample_updates.append(record)
        elif clip_type == "midi":
            track.midi_clip_count += 1

    # 2. Visit each Devices container, including nested racks. The index counts
    # all encountered devices within this top-level track rather than restarting
    # inside each rack. Save element-to-record links for the following asset pass.
    for devices_element in track_element.iter("Devices"):
        for device in list(devices_element):
            device_index = len(devices) + 1
            record = device_record_from_element(
                device,
                track,
                device_index,
                parent_map,
            )
            devices.append(record)
            device_records[device] = record

    # 3. Associate file references with their nearest recognized device after
    # all device records exist. Resolve and deduplicate only after returning to
    # the project-level merge, which can see occurrences from earlier tracks.
    for file_ref in track_element.iter("FileRef"):
        asset = asset_record_from_file_ref(
            file_ref,
            track,
            parent_map,
            device_records,
        )
        if asset is not None:
            asset_updates.append(asset)

    track.clip_count = len(clips)
    track.device_count = len(devices)
    track.plugin_count = sum(
        1 for device in devices if device.category == "third_party_plugin"
    )
    track.native_device_count = track.device_count - track.plugin_count

    return track, clips, devices, sample_updates, asset_updates


def update_sample_manifest(samples, clip, als_path):
    """Merge a clip's sample into the supplied map, resolving only its first occurrence.

    samples is mutated in place. Resolution tries candidates until a regular
    file is found; if none exists, the last tried path remains as diagnostic
    resolved_path with exists false. Every occurrence increments usage even when
    repeated track/clip names add no new entries to the context sets.
    """
    key = sample_key_for_clip(clip)

    if key not in samples:
        sample = SampleRecord(
            key=key,
            path=clip.path,
            relative_path=clip.relative_path,
            original_file_size=clip.original_file_size,
            original_crc=clip.original_crc,
            default_sample_rate=clip.default_sample_rate,
            default_duration_samples=clip.default_duration_samples,
        )

        # Probe each candidate at most once for this stored sample key. The last
        # failed candidate remains diagnostic context if no regular file exists.
        for candidate in candidate_sample_paths(clip, als_path):
            sample.resolved_path = str(candidate)
            sample.exists = candidate.exists() and candidate.is_file()

            if sample.exists:
                break

        samples[key] = sample

    # A repeated reference still adds one use. Sets retain distinct display
    # names, so two clips with the same name increase usage without adding labels.
    sample = samples[key]
    sample.usage_count += 1
    sample.tracks.add(clip.track_name)
    sample.clips.add(clip.name)


def resolve_asset_record(asset, als_path):
    """Resolve a unique asset when it is first inserted into the manifest.

    The asset is mutated in place. Choose the first existing regular file, or the
    first candidate as a diagnostic path when all are missing. Missing paths can
    still be classified as inside/outside the project using non-strict resolution.
    With no candidates, leave the record's empty path and false flags unchanged.
    """
    candidates = candidate_asset_paths(asset.path, asset.relative_path, als_path)
    selected = next(
        (candidate for candidate in candidates if candidate.exists() and candidate.is_file()),
        candidates[0] if candidates else None,
    )
    # Pathless sample references can carry only size/CRC. They remain useful
    # inventory rows even though no local existence or containment check is possible.
    if selected is None:
        return

    normalized = selected.resolve(strict=False)
    asset.resolved_path = str(normalized)
    asset.exists = selected.exists() and selected.is_file()
    asset.inside_project = path_is_inside(
        normalized,
        als_path.parent.resolve(strict=False),
    )


def update_asset_manifest(assets, asset, als_path):
    """Resolve the first occurrence of a key and merge later reference context.

    assets is mutated in place; repeated references do not trigger another round
    of filesystem lookups. Counts are added, sets are unioned, and any supplied
    positive existence/containment evidence is retained. This function aggregates
    reference occurrences, not distinct files by content.
    """
    if asset.key not in assets:
        resolve_asset_record(asset, als_path)
        assets[asset.key] = asset
        return

    existing = assets[asset.key]
    existing.usage_count += asset.usage_count
    existing.reference_types.update(asset.reference_types)
    existing.tracks.update(asset.tracks)
    existing.devices.update(asset.devices)
    if not existing.resolved_path and asset.resolved_path:
        existing.resolved_path = asset.resolved_path
    existing.exists = existing.exists or asset.exists
    existing.inside_project = existing.inside_project or asset.inside_project


def parse_project_manifest(als_path):
    """Read one plain-XML or gzipped Live Set into a reusable ProjectManifest.

    The input Path is opened once. ElementTree retains each supported top-level
    track until its close event so track-local ancestry can be inspected, then
    clears it before continuing. FileRef children outside those tracks survive
    until their FileRef closes, allowing Main/PreHear assets to be extracted.

    A LocatorXMLCollector borrows the same path stack and sees timing attributes
    before any XML clears. It supplies raw occurrence counts, not normalized maps.
    Malformed recognized timing disables all three counts but preserves inventory
    extraction. Filesystem, decompression, and malformed XML failures instead
    raise ProjectManifestError with a reportable input-path context.
    """
    manifest = ProjectManifest(
        source_file=display_path(als_path),
    )
    # The parser and timing collector share this mutable ancestry stack. Append
    # before notifying the collector, and notify closing records before popping.
    # No collector callback owns or changes the stack itself.
    path = []
    timing = LocatorXMLCollector(path)
    track_index = 0
    active_track_depth = None

    try:
        with als_path.open("rb") as als_file:
            first_two_bytes = als_file.read(2)
            als_file.seek(0)

            # Inspect the gzip magic bytes rather than trusting the .als suffix. The
            # inner context closes the selected stream on success or failure; the outer
            # context also owns the underlying file when gzip wraps it.
            xml_stream = (
                gzip.GzipFile(fileobj=als_file)
                if first_two_bytes == b"\x1f\x8b"
                else als_file
            )

            with xml_stream:
                parser = ET.iterparse(xml_stream, events=("start", "end"))

                for event, element in parser:
                    if event == "start":
                        path.append(element.tag)

                        if timing is not None and element.tag in LOCATOR_XML_INTERESTING_TAGS:
                            try:
                                timing.start_element(element.tag, element.attrib)
                            except (LocatorToolError, ValueError, OverflowError):
                                # Keep the existing zero-count fallback for invalid
                                # timing data while still exporting the inventory.
                                timing = None

                        # Capture creator/schema metadata from the root; do not confuse the file
                        # format version fields with the installed Live version on this computer.
                        if element.tag == "Ableton":
                            manifest.ableton_creator = element.attrib.get("Creator", "")
                            manifest.ableton_major_version = element.attrib.get(
                                "MajorVersion", ""
                            )
                            manifest.ableton_minor_version = element.attrib.get(
                                "MinorVersion", ""
                            )

                        # Only tracks directly under recognized top-level containers begin a
                        # retained subtree. Nested rack structures are inspected later as part of
                        # their owning track, not promoted to independent project tracks.
                        if element.tag in TRACK_TAGS and len(path) >= 3:
                            parent_tag = path[-2]

                            if parent_tag in ("Tracks", "ReturnTracks", "LiveSet"):
                                active_track_depth = len(path)
                        continue

                    # The collector has copied start attributes, so it can finalize an envelope
                    # or locator before ElementTree children are cleared. Once invalid, timing
                    # stays disabled for the rest of this file; partial counts are not published.
                    if timing is not None and element.tag in LOCATOR_XML_INTERESTING_END_TAGS:
                        try:
                            timing.end_element(element.tag)
                        except (LocatorToolError, ValueError, OverflowError):
                            timing = None

                    if (
                        active_track_depth is not None
                        and len(path) == active_track_depth
                        and element.tag in TRACK_TAGS
                    ):
                        # Children remain intact until the top-level track closes;
                        # parse_track_element needs the complete subtree and then
                        # element.clear releases it before the next track arrives.
                        parent_tag = path[-2]
                        is_top_level_track = parent_tag in (
                            "Tracks",
                            "ReturnTracks",
                            "LiveSet",
                        )

                        if is_top_level_track:
                            track_index += 1
                            (
                                track,
                                clips,
                                devices,
                                sample_updates,
                                asset_updates,
                            ) = parse_track_element(element, track_index, als_path)
                            manifest.tracks.append(track)
                            manifest.clips.extend(clips)
                            manifest.devices.extend(devices)

                            for clip in sample_updates:
                                update_sample_manifest(manifest.samples, clip, als_path)

                            for asset in asset_updates:
                                update_asset_manifest(manifest.assets, asset, als_path)

                        # All exported records have been copied into project-owned collections.
                        # Release the track XML only after sample and asset merges finish, and skip
                        # the generic close-event cleanup to avoid popping this path level twice.
                        active_track_depth = None
                        path.pop()
                        element.clear()
                        continue

                    if element.tag == "FileRef" and active_track_depth is None:
                        # MainTrack and PreHearTrack assets sit outside the normal
                        # track collections, so capture their FileRefs directly.
                        reference_type = path[-2] if len(path) >= 2 else "FileRef"
                        track_name = ""
                        if "MainTrack" in path:
                            track_name = "Main Track"
                        elif "PreHearTrack" in path:
                            track_name = "PreHear Track"
                        asset = streamed_asset_record(
                            element,
                            reference_type,
                            track_name,
                        )
                        if asset is not None:
                            update_asset_manifest(manifest.assets, asset, als_path)

                    # Outside a retained track, keep direct FileRef children alive until the
                    # parent FileRef closes. Clearing a Path child immediately would erase the
                    # Value attribute needed by streamed_asset_record on the next close event.
                    preserve_for_file_ref = (
                        active_track_depth is None
                        and len(path) >= 2
                        and path[-2] == "FileRef"
                    )
                    path.pop()

                    # FileRef children must survive until the FileRef close event;
                    # clearing Path or RelativePath earlier would erase its value.
                    if active_track_depth is None and not preserve_for_file_ref:
                        element.clear()
    except FileNotFoundError as exc:
        raise ProjectManifestError(
            "Ableton session file was not found.",
            [("path", display_path(als_path))],
        ) from exc
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while reading the Ableton session file.",
            [("path", display_path(als_path))],
        ) from exc
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ProjectManifestError(
            "Ableton session file looks gzipped, but it could not be decompressed.",
            [("path", display_path(als_path))],
        ) from exc
    except ET.ParseError as exc:
        raise ProjectManifestError(
            "Ableton session file could not be parsed as XML.",
            [("path", display_path(als_path)), ("detail", exc)],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to read the Ableton session file.",
            [("path", display_path(als_path)), ("detail", exc)],
        ) from exc

    # Publish raw occurrence counts only after the XML traversal completes.
    # Do not normalize duplicate/pre-zero tempo events here: the inventory counts
    # records in the file, while locator exports build a normalized timing map.
    if timing is not None:
        manifest.locator_count = len(timing.locator_sources)
        manifest.tempo_event_count = len(timing.tempo_changes)
        manifest.time_signature_event_count = len(timing.time_signature_changes)
    return manifest


def sample_records(manifest):
    """Return a new, deterministically ordered list of unique sample records.

    Records themselves are shared with the manifest; only the outer list is new.
    Case-insensitive stored paths then CRC establish report ordering, independent
    of which referencing clip was encountered first.
    """
    return sorted(
        manifest.samples.values(),
        key=lambda sample: (
            sample.path.lower(),
            sample.relative_path.lower(),
            sample.original_crc,
        ),
    )


def asset_records(manifest):
    """Return a new list of shared asset records ordered by type, paths, and CRC.

    This ordering is reused by health checks and serializers so their rows agree.
    It does not mutate the insertion order of the manifest's asset map.
    """
    return sorted(
        manifest.assets.values(),
        key=lambda asset: (
            asset.asset_type,
            asset.path.lower(),
            asset.relative_path.lower(),
            asset.original_crc,
        ),
    )


def plugin_records(manifest):
    """Return a shallow device-list copy that includes native and Max devices too.

    Despite the helper's historical name, it is not a third-party-only filter.
    Consumers such as health checks examine category when they need that subset.
    """
    return list(manifest.devices)


def plugins_by_author(manifest):
    """Sort all device records by manufacturer, name, track, then device position.

    Device records are shared with the manifest. Lowercase text provides stable
    case-insensitive display order; no vendor identities are merged by this view.
    """
    return sorted(
        plugin_records(manifest),
        key=lambda item: (
            item.manufacturer.lower(),
            item.name.lower(),
            item.track_name.lower(),
            item.device_index,
        ),
    )


def plugins_by_name(manifest):
    """Sort all devices by displayed name, manufacturer, track, then device position.

    This is another view of the same full device inventory, including native
    effects. It does not drop duplicate occurrences or inspect installed versions.
    """
    return sorted(
        plugin_records(manifest),
        key=lambda item: (
            item.name.lower(),
            item.manufacturer.lower(),
            item.track_name.lower(),
            item.device_index,
        ),
    )


def summary_payload(manifest):
    """Calculate project counts from the current manifest without reparsing the set.

    Distinguish occurrence counts from unique sample/asset keys: one file used by
    many clips contributes many references but one unique entry. Native counts
    include every device outside the third_party_plugin category. Missing/external
    metrics reflect this host's earlier resolution results, while timing counts
    are copied from the raw collector. Consumers depend on these named metrics.
    """
    sample_list = sample_records(manifest)
    assets = asset_records(manifest)
    devices = plugin_records(manifest)
    third_party = [item for item in devices if item.category == "third_party_plugin"]
    native = [item for item in devices if item.category != "third_party_plugin"]

    # Reference totals add usage counts; unique totals count deduplication keys.
    # Keep these separate when changing identity rules, because health and audit
    # reports expose both and semantic diffs compare the named metrics.
    return {
        "track_count": len(manifest.tracks),
        "audio_track_count": sum(1 for item in manifest.tracks if item.track_type == "audio"),
        "midi_track_count": sum(1 for item in manifest.tracks if item.track_type == "midi"),
        "group_track_count": sum(1 for item in manifest.tracks if item.track_type == "group"),
        "return_track_count": sum(1 for item in manifest.tracks if item.track_type == "return"),
        "master_track_count": sum(1 for item in manifest.tracks if item.track_type == "master"),
        "clip_count": len(manifest.clips),
        "audio_clip_count": sum(1 for item in manifest.clips if item.clip_type == "audio"),
        "midi_clip_count": sum(1 for item in manifest.clips if item.clip_type == "midi"),
        "freeze_clip_count": sum(1 for item in manifest.clips if item.area == "freeze"),
        "sample_reference_count": sum(item.usage_count for item in sample_list),
        "unique_sample_count": len(sample_list),
        "missing_sample_count": sum(1 for item in sample_list if not item.exists),
        "existing_sample_count": sum(1 for item in sample_list if item.exists),
        "asset_reference_count": sum(item.usage_count for item in assets),
        "unique_asset_count": len(assets),
        "sample_asset_count": sum(1 for item in assets if item.asset_type == "sample"),
        "preset_asset_count": sum(1 for item in assets if item.asset_type == "preset"),
        "max_for_live_asset_count": sum(
            1 for item in assets if item.asset_type == "max_for_live_device"
        ),
        "missing_asset_count": sum(1 for item in assets if not item.exists),
        "external_asset_count": sum(1 for item in assets if not item.inside_project),
        "device_count": len(devices),
        "third_party_plugin_count": len(third_party),
        "ableton_native_device_count": len(native),
        "plugin_author_count": len({item.manufacturer for item in devices if item.manufacturer}),
        "locator_count": manifest.locator_count,
        "tempo_event_count": manifest.tempo_event_count,
        "time_signature_event_count": manifest.time_signature_event_count,
    }


def track_to_dict(track):
    """Expose track identity and counters using the JSON schema field names.

    The returned dictionary is new; values describe the already parsed record.
    Keep field names compatible with manifest_payload(), TSV views, and consumers.
    """
    return {
        "track_index": track.track_index,
        "track_id": track.track_id,
        "track_type": track.track_type,
        "name": track.name,
        "color": track.color,
        "clip_count": track.clip_count,
        "audio_clip_count": track.audio_clip_count,
        "midi_clip_count": track.midi_clip_count,
        "frozen_clip_count": track.frozen_clip_count,
        "disabled_clip_count": track.disabled_clip_count,
        "device_count": track.device_count,
        "plugin_count": track.plugin_count,
        "native_device_count": track.native_device_count,
    }


def clip_to_dict(clip):
    """Expose a clip occurrence while preserving raw timing and sample strings.

    The returned dictionary is new; values describe the already parsed record.
    Keep field names compatible with manifest_payload(), TSV views, and consumers.
    """
    return {
        "clip_id": clip.clip_id,
        "clip_type": clip.clip_type,
        "track_index": clip.track_index,
        "track_id": clip.track_id,
        "track_name": clip.track_name,
        "track_type": clip.track_type,
        "name": clip.name,
        "start_beat": clip.start_beat,
        "end_beat": clip.end_beat,
        "disabled": clip.disabled,
        "area": clip.area,
        "path": clip.path,
        "relative_path": clip.relative_path,
        "original_file_size": clip.original_file_size,
        "original_crc": clip.original_crc,
        "default_sample_rate": clip.default_sample_rate,
        "default_duration_samples": clip.default_duration_samples,
    }


def sample_to_dict(sample):
    """Expose a unique sample, sorting its context sets for deterministic JSON.

    The returned dictionary is new; values describe the already parsed record.
    Keep field names compatible with manifest_payload(), TSV views, and consumers.
    """
    return {
        "path": sample.path,
        "relative_path": sample.relative_path,
        "original_file_size": sample.original_file_size,
        "original_crc": sample.original_crc,
        "default_sample_rate": sample.default_sample_rate,
        "default_duration_samples": sample.default_duration_samples,
        "usage_count": sample.usage_count,
        "tracks": sorted(sample.tracks),
        "clips": sorted(sample.clips),
        "resolved_path": sample.resolved_path,
        "exists": sample.exists,
    }


def asset_to_dict(asset):
    """Expose a unique asset with sorted context and host resolution facts.

    The returned dictionary is new; values describe the already parsed record.
    Keep field names compatible with manifest_payload(), TSV views, and consumers.
    """
    return {
        "asset_type": asset.asset_type,
        "path": asset.path,
        "relative_path": asset.relative_path,
        "original_file_size": asset.original_file_size,
        "original_crc": asset.original_crc,
        "usage_count": asset.usage_count,
        "reference_types": sorted(asset.reference_types),
        "tracks": sorted(asset.tracks),
        "devices": sorted(asset.devices),
        "resolved_path": asset.resolved_path,
        "exists": asset.exists,
        "inside_project": asset.inside_project,
    }


def device_to_dict(device):
    """Expose a device occurrence without changing unknown state into booleans.

    The returned dictionary is new; values describe the already parsed record.
    Keep field names compatible with manifest_payload(), TSV views, and consumers.
    """
    return {
        "track_index": device.track_index,
        "track_id": device.track_id,
        "track_name": device.track_name,
        "track_type": device.track_type,
        "device_index": device.device_index,
        "device_id": device.device_id,
        "device_type": device.device_type,
        "name": device.name,
        "user_name": device.user_name,
        "manufacturer": device.manufacturer,
        "format": device.format,
        "category": device.category,
        "enabled": device.enabled,
        "placeholder": device.placeholder,
        "preset_name": device.preset_name,
        "chain_path": device.chain_path,
    }


def manifest_payload(manifest):
    """Assemble the complete JSON-ready view of a manifest and its sorted views.

    Explicit serializers below define the public field names. Sets become sorted
    arrays, and plugin views intentionally repeat device data in different orders
    for downstream convenience. No XML or filesystem work happens during assembly.
    """
    return {
        "metadata": {
            "generated_by": SCRIPT_NAME,
            "version": SCRIPT_VERSION,
            "source_file": manifest.source_file,
            "ableton": {
                "creator": manifest.ableton_creator,
                "major_version": manifest.ableton_major_version,
                "minor_version": manifest.ableton_minor_version,
            },
        },
        "summary": summary_payload(manifest),
        "tracks": [track_to_dict(item) for item in manifest.tracks],
        "clips": [clip_to_dict(item) for item in manifest.clips],
        "assets": [asset_to_dict(item) for item in asset_records(manifest)],
        "samples": [sample_to_dict(item) for item in sample_records(manifest)],
        "devices": [device_to_dict(item) for item in manifest.devices],
        "plugins_by_author": [device_to_dict(item) for item in plugins_by_author(manifest)],
        "plugins_by_name": [device_to_dict(item) for item in plugins_by_name(manifest)],
    }


def write_tsv(path, headers, rows):
    """Replace one UTF-8 TSV file using the supplied header and row order.

    The parent directory must already exist. csv.writer handles quoting tabs and
    embedded newlines, and the explicit newline policy keeps exports consistent.
    Permission/OS failures become ProjectManifestError. Writes go directly to the
    destination, so an interrupted write can leave a partial file. The caller
    must keep output Paths distinct from source files; there is no collision guard.
    """
    try:
        with path.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, delimiter="\t", lineterminator="\n")
            writer.writerow(headers)
            writer.writerows(rows)
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing a TSV output file.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write a TSV output file.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def write_tsv_outputs(manifest, output_dir):
    """Write seven detailed tables into an existing directory and return their Paths.

    Track/clip/device rows preserve source encounter order; unique asset/sample
    rows and the two manufacturer/name views use deterministic sorting helpers.
    All device tables share the same column schema, including native effects.
    Header and row tuple order must be kept in sync when adding a column.
    """
    outputs = []

    # Write source-ordered occurrence tables first. Header tuples are the
    # external spreadsheet schema and must align positionally with each row tuple.
    tracks_path = output_dir / "tracks.tsv"
    write_tsv(
        tracks_path,
        (
            "Track #",
            "Track ID",
            "Type",
            "Name",
            "Color",
            "Clips",
            "Audio Clips",
            "MIDI Clips",
            "Freeze Clips",
            "Disabled Clips",
            "Devices",
            "Third-Party Plugins",
            "Ableton Native Devices",
        ),
        [
            (
                item.track_index,
                item.track_id,
                item.track_type,
                item.name,
                item.color,
                item.clip_count,
                item.audio_clip_count,
                item.midi_clip_count,
                item.frozen_clip_count,
                item.disabled_clip_count,
                item.device_count,
                item.plugin_count,
                item.native_device_count,
            )
            for item in manifest.tracks
        ],
    )
    outputs.append(tracks_path)

    clips_path = output_dir / "clips.tsv"
    write_tsv(
        clips_path,
        (
            "Clip ID",
            "Type",
            "Track #",
            "Track",
            "Track Type",
            "Name",
            "Start Beat",
            "End Beat",
            "Disabled",
            "Area",
            "Path",
            "Relative Path",
            "Original File Size",
            "Original CRC",
            "Default Sample Rate",
            "Default Duration Samples",
        ),
        [
            (
                item.clip_id,
                item.clip_type,
                item.track_index,
                item.track_name,
                item.track_type,
                item.name,
                item.start_beat,
                item.end_beat,
                item.disabled,
                item.area,
                item.path,
                item.relative_path,
                item.original_file_size,
                item.original_crc,
                item.default_sample_rate,
                item.default_duration_samples,
            )
            for item in manifest.clips
        ],
    )
    outputs.append(clips_path)

    # The unified asset table includes samples plus non-audio references. The
    # following sample table remains separate for sample-specific rate, duration,
    # and clip-name context that the broader asset records do not contain.
    assets_path = output_dir / "assets.tsv"
    write_tsv(
        assets_path,
        (
            "Asset Type",
            "Path",
            "Relative Path",
            "Original File Size",
            "Original CRC",
            "Usage Count",
            "Reference Types",
            "Tracks",
            "Devices",
            "Resolved Path",
            "Exists",
            "Inside Project",
        ),
        [
            (
                item.asset_type,
                item.path,
                item.relative_path,
                item.original_file_size,
                item.original_crc,
                item.usage_count,
                "; ".join(sorted(item.reference_types)),
                "; ".join(sorted(item.tracks)),
                "; ".join(sorted(item.devices)),
                item.resolved_path,
                "true" if item.exists else "false",
                "true" if item.inside_project else "false",
            )
            for item in asset_records(manifest)
        ],
    )
    outputs.append(assets_path)

    samples_path = output_dir / "samples.tsv"
    write_tsv(
        samples_path,
        (
            "Path",
            "Relative Path",
            "Original File Size",
            "Original CRC",
            "Default Sample Rate",
            "Default Duration Samples",
            "Usage Count",
            "Tracks",
            "Clips",
            "Resolved Path",
            "Exists",
        ),
        [
            (
                item.path,
                item.relative_path,
                item.original_file_size,
                item.original_crc,
                item.default_sample_rate,
                item.default_duration_samples,
                item.usage_count,
                "; ".join(sorted(item.tracks)),
                "; ".join(sorted(item.clips)),
                item.resolved_path,
                "true" if item.exists else "false",
            )
            for item in sample_records(manifest)
        ],
    )
    outputs.append(samples_path)

    # All three device views share these columns. They include native effects
    # as well as third-party plug-ins; the two sorted views are not extra devices.
    devices_path = output_dir / "devices.tsv"
    device_headers = (
        "Track #",
        "Track",
        "Track Type",
        "Device #",
        "Device ID",
        "Device Type",
        "Name",
        "User Name",
        "Manufacturer",
        "Format",
        "Category",
        "Enabled",
        "Placeholder",
        "Preset Name",
        "Chain Path",
    )
    device_rows = [
        (
            item.track_index,
            item.track_name,
            item.track_type,
            item.device_index,
            item.device_id,
            item.device_type,
            item.name,
            item.user_name,
            item.manufacturer,
            item.format,
            item.category,
            item.enabled,
            item.placeholder,
            item.preset_name,
            item.chain_path,
        )
        for item in manifest.devices
    ]
    write_tsv(devices_path, device_headers, device_rows)
    outputs.append(devices_path)

    plugins_author_path = output_dir / "plugins_by_author.tsv"
    write_tsv(
        plugins_author_path,
        device_headers,
        [
            (
                item.track_index,
                item.track_name,
                item.track_type,
                item.device_index,
                item.device_id,
                item.device_type,
                item.name,
                item.user_name,
                item.manufacturer,
                item.format,
                item.category,
                item.enabled,
                item.placeholder,
                item.preset_name,
                item.chain_path,
            )
            for item in plugins_by_author(manifest)
        ],
    )
    outputs.append(plugins_author_path)

    plugins_name_path = output_dir / "plugins_by_name.tsv"
    write_tsv(
        plugins_name_path,
        device_headers,
        [
            (
                item.track_index,
                item.track_name,
                item.track_type,
                item.device_index,
                item.device_id,
                item.device_type,
                item.name,
                item.user_name,
                item.manufacturer,
                item.format,
                item.category,
                item.enabled,
                item.placeholder,
                item.preset_name,
                item.chain_path,
            )
            for item in plugins_by_name(manifest)
        ],
    )
    outputs.append(plugins_name_path)

    return outputs


def markdown_table(headers, rows):
    """Build a Markdown table from caller-provided headers and row values.

    Values are collapsed to a line, then backslashes and pipes are escaped so
    source text cannot accidentally split a cell. Headers are trusted fixed text.
    """
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _header in headers) + " |",
    ]

    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                safe_text(value).replace("\\", "\\\\").replace("|", "\\|")
                for value in row
            )
            + " |"
        )

    return "\n".join(lines)


def write_markdown_report(manifest, path):
    """Replace the compact human-readable inventory report at the supplied Path.

    The parent directory must exist. Summary counts cover the whole manifest;
    author and example tables are capped at 12 or 20 rows for readability. JSON
    and TSV provide full detail. Permission/OS failures raise ProjectManifestError.
    """
    summary = summary_payload(manifest)
    top_authors = {}

    for device in manifest.devices:
        top_authors[device.manufacturer] = top_authors.get(device.manufacturer, 0) + 1

    # This page is an overview: rank the most frequent manufacturers, then show
    # small deterministic slices of detailed inventories. Full JSON/TSV outputs
    # remain the authoritative way to retrieve every exported row.
    author_rows = sorted(
        top_authors.items(),
        key=lambda item: (-item[1], item[0].lower()),
    )[:12]
    device_rows = [
        (item.manufacturer, item.name, item.format, item.track_name)
        for item in plugins_by_author(manifest)[:20]
    ]
    asset_rows = [
        (
            item.asset_type,
            item.usage_count,
            item.path or item.relative_path or item.original_crc,
            "yes" if item.exists else "no",
            "yes" if item.inside_project else "no",
        )
        for item in asset_records(manifest)[:20]
    ]
    sample_rows = [
        (
            item.usage_count,
            item.path or item.relative_path or item.original_crc,
            "yes" if item.exists else "no",
        )
        for item in sample_records(manifest)[:20]
    ]

    lines = [
        "# Project Inventory",
        "",
        f"- Source: `{Path(manifest.source_file).name}`",
        f"- Generated by: `{SCRIPT_NAME}`",
        f"- Version: `{SCRIPT_VERSION}`",
        "",
        "## Summary",
        "",
        markdown_table(
            ("Metric", "Value"),
            [(key.replace("_", " ").title(), value) for key, value in summary.items()],
        ),
        "",
        "## Plugin/Effect Authors",
        "",
        markdown_table(("Author", "Devices"), author_rows),
        "",
        "## First Plugin/Effect Rows",
        "",
        markdown_table(("Author", "Name", "Format", "Track"), device_rows),
        "",
        "## First Asset Rows",
        "",
        markdown_table(
            ("Type", "Uses", "Asset", "Exists", "Inside Project"),
            asset_rows,
        ),
        "",
        "## First Sample Rows",
        "",
        markdown_table(("Uses", "Sample", "Exists"), sample_rows),
        "",
    ]

    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the Markdown report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the Markdown report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def write_json_report(manifest, path, json_format):
    """Replace the full manifest JSON in pretty or compact form.

    The caller creates the parent directory first. Both styles preserve Unicode
    and the same data; only whitespace changes. The trailing newline supports
    command-line inspection. File write failures become ProjectManifestError.
    """
    payload = manifest_payload(manifest)

    if json_format == "compact":
        dump_options = {"ensure_ascii": False, "separators": (",", ":")}
    else:
        dump_options = {"ensure_ascii": False, "indent": 2}

    try:
        with path.open("w", encoding="utf-8") as out:
            json.dump(payload, out, **dump_options)
            out.write("\n")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the JSON report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the JSON report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def parse_args():
    """Parse the ALS path, output location, and independent output suppression flags.

    All three output formats default to enabled. Suppression affects writing, not
    the parsed inventory. argparse enforces formatting choices and uses the custom
    error renderer for usage failures; input reading is deferred to run().
    """
    parser = ManifestArgumentParser(
        description="Extract Ableton project assets, samples, devices, and plugins.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/extract_project_manifest.py song.als\n"
            "  python3 src/extract_project_manifest.py song.als --output-dir=song_manifest\n"
            "  python3 src/extract_project_manifest.py song.als --json-format=compact\n"
            "  python3 src/extract_project_manifest.py song.als --no-markdown"
        ),
    )
    parser.add_argument(
        "als_path",
        help="Path to the Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        metavar="PATH",
        help="Directory for Markdown, JSON, and TSV outputs. Default: <input filename>.project-manifest.",
    )
    parser.add_argument(
        "--json-format",
        choices=("pretty", "compact"),
        default="pretty",
        help="JSON formatting style. Default: pretty.",
    )
    parser.add_argument(
        "--no-json",
        action="store_true",
        help="Do not write project_manifest.json.",
    )
    parser.add_argument(
        "--no-markdown",
        action="store_true",
        help="Do not write project_inventory.md.",
    )
    parser.add_argument(
        "--no-tsv",
        action="store_true",
        help="Do not write TSV tables.",
    )
    return parser.parse_args()


def run(args):
    """Parse one set and write each enabled manifest output in a fixed order.

    The parsed argparse namespace supplies Paths as strings and output flags.
    This function creates/reuses the output directory before reading the input,
    parses once, then writes Markdown, JSON, and TSV in that order. There is no
    rollback if a later output fails. On success it returns terminal rows and
    code 0; missing referenced media are inventory data, not extraction failures.
    """
    als_path = user_path(args.als_path)
    output_dir = user_path(args.output_dir) if args.output_dir else default_output_dir(als_path)
    started_at = time.perf_counter()

    # Prepare the destination once, then reuse one manifest for every format.
    # The directory can remain even if input parsing later fails.
    ensure_output_dir(output_dir)
    manifest = parse_project_manifest(als_path)
    summary = summary_payload(manifest)
    outputs = []

    # Output flags only control serialization. All requested writers consume
    # the same parsed data, and each successful path is listed in terminal output.
    if not args.no_markdown:
        markdown_path = output_dir / "project_inventory.md"
        write_markdown_report(manifest, markdown_path)
        outputs.append(markdown_path)

    if not args.no_json:
        json_path = output_dir / "project_manifest.json"
        write_json_report(manifest, json_path, args.json_format)
        outputs.append(json_path)

    if not args.no_tsv:
        outputs.extend(write_tsv_outputs(manifest, output_dir))

    rows = [
        ("input", display_path(als_path)),
        ("tracks", summary["track_count"]),
        ("clips", summary["clip_count"]),
        ("assets", summary["unique_asset_count"]),
        ("samples", summary["unique_sample_count"]),
        ("devices", summary["device_count"]),
    ]
    rows.extend(("output", display_path(path)) for path in outputs)
    rows.append(("elapsed", format_elapsed(started_at)))

    return {
        "status": "complete",
        "status_color": FG_GREEN,
        "rows": rows,
        "exit_code": 0,
    }


def main():
    """Run the CLI and translate expected extraction/write failures to exit code 1.

    Argument parsing can terminate with code 2 before this function's runtime
    handler. Successful extraction prints the result to stdout; expected runtime
    errors go to stderr. Importing the module does not execute this entry point.
    """
    args = parse_args()

    try:
        result = run(args)
    except ProjectManifestError as exc:
        print_report(
            "error",
            [("problem", exc.problem), *exc.details],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        return 1

    print_report(
        result["status"],
        result["rows"],
        status_color=result["status_color"],
    )
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
