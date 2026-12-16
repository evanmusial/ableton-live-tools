#!/usr/bin/env python3

"""
Compare two Ableton sessions by project meaning instead of raw XML text.

The diff builds stable signatures for the inventory categories the parsers
understand deliberately, including tracks, clips, samples, devices, locators,
tempo events, and time signatures. Incidental serialization changes are ignored.

"Semantic" here means the selected inventory fields explicitly encoded by
the *_entries() functions. It is not a complete musical or sonic equality
test: mixer settings, arbitrary automation, and detailed device state are not
compared. Changes to a signature are reported as removed and added rows.

The CLI flows through main() -> run() -> semantic_snapshot() for each Set,
then build_semantic_diff() and the optional report writers. Snapshot builders
reuse extract_project_manifest.py and extract_locators.py. audit_project.py
calls these same comparison and signature helpers when --before is requested.

See ``docs/Semantic ALS Diff.md`` for CLI and comparison documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International
"""

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import time

from extract_locators import LocatorToolError, extract_locator_data
from extract_project_manifest import (
    ProjectManifestError,
    display_path,
    parse_project_manifest,
    plugin_records,
    safe_text,
    sample_records,
    summary_payload,
    user_path,
)


SCRIPT_NAME = "diff_als_semantic.py"
SCRIPT_VERSION = "2026.06.15"
REPORT_TITLE = "Semantic ALS Diff Results"
# Bound the human-readable added and removed examples per section. Full JSON
# lists and all change counts remain uncapped, so automation loses no rows.
MAX_REPORT_ITEMS = 80

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
FG_GREEN = "\033[38;5;114m"
FG_RED = "\033[38;5;203m"
FG_YELLOW = "\033[38;5;221m"
FG_MUTED = "\033[38;5;244m"
FG_VALUE = "\033[38;5;250m"
FG_TITLE = "\033[38;5;153m"


@dataclass
class DiffSection:
    """Hold added and removed signature occurrences for one comparison category.

    name is the stable category key used in JSON and snapshot dictionaries.
    Lists retain duplicate occurrences: deleting one of two identical signatures
    must still count as one removal. A rename has no special update representation.
    """

    name: str
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)

    @property
    def change_count(self):
        """Count added plus removed occurrences, not matched changed objects.

        A rename commonly contributes two changes: one old signature removed and one
        new signature added. Summary metric changes are counted separately by payload.
        """
        return len(self.added) + len(self.removed)


class DiffArgumentParser(argparse.ArgumentParser):
    """Render invalid command-line usage consistently with other toolkit CLIs.

    Usage exits with code 2. Code 1 is used both for runtime failures and, unless
    disabled, a successfully computed difference; inspect the report status too.
    """

    def error(self, message):
        """Report invalid arguments to stderr and raise SystemExit with code 2.

        Input Sets have not yet been read. main() leaves this distinct from the
        expected runtime-error path and from normal differences found by run().
        """
        print_report(
            "error",
            [("problem", message)],
            stream=sys.stderr,
            status_color=FG_RED,
        )
        raise SystemExit(2)


def stream_supports_color(stream):
    """Return whether the requested stream can receive ANSI color codes.

    Redirection, NO_COLOR, or TERM=dumb keep reports plain. Check the actual
    stream rather than assuming stdout and stderr have the same destination.
    """
    return (
        hasattr(stream, "isatty")
        and stream.isatty()
        and os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM") != "dumb"
    )


def colorize(text, color, *, stream=sys.stdout, bold=False):
    """Return styled text only when the target stream supports it.

    This formats a value without writing it. The final reset prevents a color
    or bold choice from leaking into later fields in a report.
    """
    if not stream_supports_color(stream):
        return text

    prefix = ANSI_BOLD if bold else ""
    return f"{prefix}{color}{text}{ANSI_RESET}"


def print_kv(label, value, *, stream=sys.stdout):
    """Write one aligned label/value row to the caller's output stream.

    Conversion to str happens only for display. The label width is a minimum;
    long labels are preserved rather than truncated.
    """
    label_text = colorize(f"{label:<10}", FG_MUTED, stream=stream)
    value_text = colorize(str(value), FG_VALUE, stream=stream)
    print(f"  {label_text} {value_text}", file=stream)


def print_report(status, rows, *, stream=sys.stdout, status_color=FG_GREEN):
    """Write the toolkit-style title, status, and caller-ordered detail rows.

    Callers choose the status text, color, and exit policy. This function only
    presents the result, allowing the same layout for success and errors.
    """
    title = colorize(REPORT_TITLE, FG_TITLE, stream=stream, bold=True)
    print(title, file=stream)
    print_kv("status", colorize(status, status_color, stream=stream), stream=stream)

    for label, value in rows:
        print_kv(label, value, stream=stream)


def format_elapsed(started_at):
    """Format elapsed seconds from a perf_counter start reading to three decimals.

    started_at must come from that same monotonic clock. The elapsed CLI row
    is parsed by scripts/benchmark_validation.py, so its units/shape matter.
    """
    return f"{time.perf_counter() - started_at:.3f}s"


def ensure_parent_directory(path):
    """Create the parent directory of a requested report Path.

    This permits nested output paths without requiring a separate setup step.
    Permission/OS errors use ProjectManifestError shared with the extraction layer.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while creating the output directory.",
            [("path", display_path(path.parent))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to create the output directory.",
            [("path", display_path(path.parent)), ("detail", exc)],
        ) from exc


def rounded(value):
    """Normalize numeric signature text to at most six decimal places.

    This reduces differences caused only by numeric spelling and trims trailing
    zeroes. Values that cannot be converted are preserved as single-line text,
    including missing empty fields. Six-place equality is the comparison's chosen
    granularity, not a guarantee of sample-accurate or lossless numeric equality.
    """
    # Normalize numeric spelling at the signature boundary. This tolerance
    # affects comparison semantics, so changing precision needs regression checks
    # for every timing-bearing category, not just a formatting test.
    try:
        return f"{float(value):.6f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return safe_text(value)


def track_entries(manifest):
    """Encode the fields this diff recognizes for every top-level track.

    Track index, type, displayed name, selected counts, and color participate;
    Live's track_id does not. Reordering a track therefore changes its signature,
    and can also affect child signatures. No rename/move matching is attempted.
    """
    return [
        "|".join(
            (
                str(track.track_index),
                track.track_type,
                safe_text(track.name),
                f"clips={track.clip_count}",
                f"devices={track.device_count}",
                f"plugins={track.plugin_count}",
                f"native={track.native_device_count}",
                f"color={track.color}",
            )
        )
        for track in manifest.tracks
    ]


def clip_entries(manifest):
    """Encode clip occurrence identity, timing, state, and a stored sample reference.

    Track encounter position/name and clip type/name participate in the signature.
    Beat bounds use rounded numeric text; the sample identifier prefers Path,
    RelativePath, then CRC. The comparison does not inspect note contents, clip
    audio, warp markers, or every property of the underlying XML subtree.
    """
    return [
        "|".join(
            (
                f"track={clip.track_index}:{safe_text(clip.track_name)}",
                clip.clip_type,
                safe_text(clip.name),
                f"start={rounded(clip.start_beat)}",
                f"end={rounded(clip.end_beat)}",
                f"disabled={clip.disabled}",
                f"area={clip.area}",
                f"sample={safe_text(clip.path or clip.relative_path or clip.original_crc)}",
            )
        )
        for clip in manifest.clips
    ]


def sample_entries(manifest):
    """Encode unique stored sample references and selected aggregate metadata.

    Original paths, byte size/CRC, rate, sample-frame duration, and usage count
    participate. Local resolved paths and existence flags are excluded from these
    rows, although missing/existing totals remain in the separate summary snapshot.
    """
    return [
        "|".join(
            (
                safe_text(sample.path),
                safe_text(sample.relative_path),
                f"size={sample.original_file_size}",
                f"crc={sample.original_crc}",
                f"rate={sample.default_sample_rate}",
                f"samples={sample.default_duration_samples}",
                f"uses={sample.usage_count}",
            )
        )
        for sample in sample_records(manifest)
    ]


def device_entries(manifest):
    """Encode all native/third-party device occurrences using selected manifest fields.

    Track/device encounter positions, name/vendor/format, enabled/placeholder
    state, and detected preset label participate. Live device IDs and arbitrary
    device parameter state do not. This helper's source includes native effects;
    it is not an installed-library plug-in inventory.
    """
    return [
        "|".join(
            (
                f"track={device.track_index}:{safe_text(device.track_name)}",
                f"device={device.device_index}",
                device.category,
                device.format,
                safe_text(device.manufacturer),
                safe_text(device.name),
                f"enabled={device.enabled}",
                f"placeholder={device.placeholder}",
                f"preset={safe_text(device.preset_name)}",
            )
        )
        for device in plugin_records(manifest)
    ]


def locator_entries(locator_extraction):
    """Encode locator position, tempo-derived absolute seconds, and source label.

    Sort by absolute beat for deterministic order. The default locator extraction
    has no user offset or key stripping, so exported tracklist normalization and
    numbering do not alter these signatures. The same beat can change seconds if
    an earlier tempo-map edit changes elapsed time.
    """
    return [
        "|".join(
            (
                f"beat={rounded(row.absolute_beats)}",
                f"seconds={rounded(row.absolute_seconds)}",
                safe_text(row.name),
            )
        )
        for row in sorted(locator_extraction.rows, key=lambda item: item.absolute_beats)
    ]


def tempo_entries(locator_extraction):
    """Encode normalized tempo-map beats and BPM values for the comparison.

    Values come from extract_locator_data rather than raw XML occurrence counts.
    Pre-zero events and same-beat duplicates may have been normalized already,
    unlike the raw timing counters also included in the manifest summary.
    """
    return [
        f"beat={rounded(beat)}|bpm={rounded(bpm)}"
        for beat, bpm in locator_extraction.tempo_events
    ]


def time_signature_entries(locator_extraction):
    """Encode the normalized beat and numerator/denominator for each signature event.

    Initial manual/pre-zero state is represented by the locator extractor's
    definite beat-zero event. Raw serialization differences can therefore leave
    these rows unchanged while still changing raw event-count summary metrics.
    """
    return [
        f"beat={rounded(event.beat)}|signature={event.numerator}/{event.denominator}"
        for event in locator_extraction.time_signature_events
    ]


def semantic_snapshot(als_path):
    """Read a Set into the summary and signature lists expected by build_semantic_diff.

    Manifest extraction supplies inventory and raw counts; locator extraction
    separately supplies detailed normalized timing/locator rows. This performs
    those two parsers on the same path without a cross-read snapshot lock, so
    callers should use stable saved files. Expected read/parse failures propagate.
    """
    manifest = parse_project_manifest(als_path)
    # The manifest now gathers timing counts in its single traversal, but it
    # does not retain detailed normalized maps. This extra locator pass is still
    # needed for signature values, not for writing full locator exports.
    locator_extraction = extract_locator_data(als_path)

    return {
        "summary": summary_payload(manifest),
        "tracks": track_entries(manifest),
        "clips": clip_entries(manifest),
        "samples": sample_entries(manifest),
        "devices_and_plugins": device_entries(manifest),
        "locators": locator_entries(locator_extraction),
        "tempo_events": tempo_entries(locator_extraction),
        "time_signature_events": time_signature_entries(locator_extraction),
    }


def multiset_delta(before_items, after_items):
    """Compare unordered signature occurrences and return sorted added/removed lists.

    Counter retains multiplicity that a set would discard. Positive count
    differences expand back to repeated signatures, keeping report counts correct
    when several clips/devices happen to encode to the same semantic row.
    """
    # Count identical rows rather than reducing them to a set. Counter
    # subtraction discards nonpositive results, giving exactly the unmatched
    # occurrences on each side; sort only the resulting display lists.
    before = Counter(before_items)
    after = Counter(after_items)

    added = sorted((after - before).elements())
    removed = sorted((before - after).elements())

    return added, removed


def build_semantic_diff(before_snapshot, after_snapshot):
    """Compare summary metrics and the seven supported signature categories.

    Inputs must follow semantic_snapshot's dictionary schema. Summary keys are
    compared over their union, with absent values represented as None. Signature
    lists are treated as multisets, so their row order alone is ignored. Each
    category always receives a DiffSection, including empty unchanged sections.
    """
    summary_changes = []

    # 1. Compare named aggregate metrics independently from detailed signatures.
    # The union also exposes an added/removed metric instead of silently ignoring
    # a schema difference between caller-supplied snapshots.
    for key in sorted(set(before_snapshot["summary"]) | set(after_snapshot["summary"])):
        before_value = before_snapshot["summary"].get(key)
        after_value = after_snapshot["summary"].get(key)

        if before_value != after_value:
            summary_changes.append(
                {
                    "metric": key,
                    "before": before_value,
                    "after": after_value,
                }
            )

    # 2. Compare the fixed supported categories in stable report order. Adding
    # a new category requires updating both snapshot construction paths, including
    # audit_project.diff_snapshot_from_manifest, before reading its key here.
    sections = []
    for name in (
        "tracks",
        "clips",
        "samples",
        "devices_and_plugins",
        "locators",
        "tempo_events",
        "time_signature_events",
    ):
        added, removed = multiset_delta(before_snapshot[name], after_snapshot[name])
        sections.append(DiffSection(name=name, added=added, removed=removed))

    return summary_changes, sections


def section_to_dict(section):
    """Expose a section's occurrence lists and explicit addition/removal counts.

    These lists are the complete comparison data, unlike the capped Markdown
    display. audit_project.diff_summary consumes the named count fields.
    """
    return {
        "name": section.name,
        "added_count": len(section.added),
        "removed_count": len(section.removed),
        "added": section.added,
        "removed": section.removed,
    }


def diff_payload(before_path, after_path, summary_changes, sections):
    """Build a report payload and determine same/different from all counted changes.

    change_count adds changed summary metrics to signature additions/removals;
    one underlying edit can affect several of these measures. The count is a
    report count, not a number of distinct musical edit operations. No file is
    written here and the caller independently decides whether differences fail.
    """
    # A rename can add and remove a row without changing a summary count. A
    # structural edit can change both detail rows and metrics, and both kinds of
    # evidence contribute to this report-oriented total.
    change_count = len(summary_changes) + sum(section.change_count for section in sections)

    return {
        "metadata": {
            "generated_by": SCRIPT_NAME,
            "version": SCRIPT_VERSION,
            "before_file": display_path(before_path),
            "after_file": display_path(after_path),
        },
        "status": "different" if change_count else "same",
        "change_count": change_count,
        "summary_changes": summary_changes,
        "sections": [section_to_dict(section) for section in sections],
    }


def markdown_table(headers, rows):
    """Format fixed headers and arbitrary report values into a Markdown table.

    safe_text collapses line breaks; escaping backslashes and pipes protects
    cell boundaries. Headers are trusted schema text supplied by these tools.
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


def write_markdown_report(before_path, after_path, summary_changes, sections, path):
    """Replace a readable diff report, creating its parent directories first.

    Every changed section gets full counts, but added and removed lists are each
    capped at MAX_REPORT_ITEMS for readability. JSON contains the complete lists.
    Empty summary and unchanged-category cases get explicit explanatory text.
    Permission/OS failures become the shared ProjectManifestError.
    """
    payload = diff_payload(before_path, after_path, summary_changes, sections)
    lines = [
        "# Semantic ALS Diff",
        "",
        f"- Before: `{Path(before_path).name}`",
        f"- After: `{Path(after_path).name}`",
        f"- Generated by: `{SCRIPT_NAME}`",
        f"- Version: `{SCRIPT_VERSION}`",
        f"- Status: `{payload['status']}`",
        f"- Change count: `{payload['change_count']}`",
        "",
        "## Summary Changes",
        "",
    ]

    # Keep the no-summary-change case explicit. A locator rename, for example,
    # can leave every count unchanged while still producing changed signatures.
    if summary_changes:
        lines.append(
            markdown_table(
                ("Metric", "Before", "After"),
                [
                    (
                        change["metric"].replace("_", " ").title(),
                        change["before"],
                        change["after"],
                    )
                    for change in summary_changes
                ],
            )
        )
    else:
        lines.append("No summary count changes were detected.")

    lines.extend(["", "## Semantic Sections", ""])

    # Skip unchanged sections in the human view, while preserving them in JSON.
    # Cap only the displayed examples; the heading counts describe the full delta.
    for section in sections:
        if not section.change_count:
            continue

        lines.extend(
            [
                f"### {section.name.replace('_', ' ').title()}",
                "",
                f"- Added: `{len(section.added)}`",
                f"- Removed: `{len(section.removed)}`",
                "",
            ]
        )

        if section.added:
            lines.append("#### Added")
            lines.append("")
            lines.extend(f"- `{safe_text(item)}`" for item in section.added[:MAX_REPORT_ITEMS])
            lines.append("")

        if section.removed:
            lines.append("#### Removed")
            lines.append("")
            lines.extend(f"- `{safe_text(item)}`" for item in section.removed[:MAX_REPORT_ITEMS])
            lines.append("")

    # A comparison can have summary-only differences, such as this host finding
    # a different number of files. This message concerns semantic inventory rows,
    # not the payload's overall same/different status.
    if not any(section.change_count for section in sections):
        lines.append("No semantic inventory changes were detected.")
        lines.append("")

    ensure_parent_directory(path)

    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the Markdown semantic diff report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the Markdown semantic diff report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def write_json_report(before_path, after_path, summary_changes, sections, path, json_format):
    """Replace the complete diff JSON with pretty or compact whitespace.

    Parent directories are created first. Both formats preserve Unicode and end
    with a newline. The destination is written directly, so writes are not atomic
    and a later error can leave a partial file; callers receive ProjectManifestError.
    Output Paths must be distinct from inputs because this writer does not guard
    against replacing a source file.
    """
    payload = diff_payload(before_path, after_path, summary_changes, sections)
    dump_options = (
        {"ensure_ascii": False, "separators": (",", ":")}
        if json_format == "compact"
        else {"ensure_ascii": False, "indent": 2}
    )

    ensure_parent_directory(path)

    try:
        with path.open("w", encoding="utf-8") as out:
            json.dump(payload, out, **dump_options)
            out.write("\n")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the JSON semantic diff report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the JSON semantic diff report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def parse_args():
    """Parse baseline/comparison Sets, optional output Paths, and report-only mode.

    Both input paths are required. Formatting choices are validated by argparse;
    file existence is checked later. By default detected differences use exit
    code 1; --no-fail-on-diff changes that policy without hiding differences.
    """
    parser = DiffArgumentParser(
        description="Compare two Ableton .als files by extracted project meaning.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/diff_als_semantic.py before.als after.als\n"
            "  python3 src/diff_als_semantic.py before.als after.als --markdown=diff.md\n"
            "  python3 src/diff_als_semantic.py before.als after.als --json=diff.json\n"
            "  python3 src/diff_als_semantic.py before.als after.als --no-fail-on-diff"
        ),
    )
    parser.add_argument(
        "before_als",
        help="Older/baseline Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )
    parser.add_argument(
        "after_als",
        help="Newer/comparison Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )
    parser.add_argument(
        "--markdown",
        metavar="PATH",
        help="Write a Markdown semantic diff report to PATH.",
    )
    parser.add_argument(
        "-j",
        "--json",
        metavar="PATH",
        help="Write a JSON semantic diff report to PATH.",
    )
    parser.add_argument(
        "--json-format",
        choices=("pretty", "compact"),
        default="pretty",
        help="JSON formatting style. Default: pretty.",
    )
    parser.add_argument(
        "--no-fail-on-diff",
        action="store_true",
        help="Return exit code 0 even when semantic differences are detected.",
    )
    return parser.parse_args()


def run(args):
    """Build two snapshots, compare them, and write each requested report.

    Baseline is parsed before comparison. Writers consume the same computed
    sections without reparsing; Markdown precedes JSON and completed earlier
    outputs are not rolled back on a later failure. Return presentation rows plus
    the independently selected same/different exit code to main().
    """
    before_path = user_path(args.before_als)
    after_path = user_path(args.after_als)
    markdown_path = user_path(args.markdown) if args.markdown else None
    json_path = user_path(args.json) if args.json else None
    started_at = time.perf_counter()

    # Read both saved inputs completely before building the comparison. No
    # output file is opened until extraction and comparison have succeeded.
    before_snapshot = semantic_snapshot(before_path)
    after_snapshot = semantic_snapshot(after_path)
    summary_changes, sections = build_semantic_diff(before_snapshot, after_snapshot)
    payload = diff_payload(before_path, after_path, summary_changes, sections)
    outputs = []

    if markdown_path:
        write_markdown_report(before_path, after_path, summary_changes, sections, markdown_path)
        outputs.append(markdown_path)

    if json_path:
        write_json_report(
            before_path,
            after_path,
            summary_changes,
            sections,
            json_path,
            args.json_format,
        )
        outputs.append(json_path)

    added = sum(len(section.added) for section in sections)
    removed = sum(len(section.removed) for section in sections)
    rows = [
        ("before", display_path(before_path)),
        ("after", display_path(after_path)),
        ("changes", payload["change_count"]),
        ("added", added),
        ("removed", removed),
    ]
    rows.extend(("output", display_path(path)) for path in outputs)
    rows.append(("elapsed", format_elapsed(started_at)))

    # Report-only mode changes the process gate, not the status or contents.
    # Runtime errors still take the exception path and return code 1 in main().
    exit_code = 0 if args.no_fail_on_diff or payload["status"] == "same" else 1

    return {
        "status": payload["status"],
        "status_color": FG_YELLOW if payload["status"] == "different" else FG_GREEN,
        "rows": rows,
        "exit_code": exit_code,
    }


def main():
    """Run the semantic-diff CLI and render expected read/write failures.

    Usage errors exit with code 2 before the runtime handler. A normal difference
    can also return code 1, but it prints a completed comparison on stdout rather
    than the stderr error report used for ProjectManifestError/LocatorToolError.
    """
    args = parse_args()

    try:
        result = run(args)
    except (ProjectManifestError, LocatorToolError) as exc:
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
