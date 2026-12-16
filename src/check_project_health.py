#!/usr/bin/env python3

"""
Report Ableton project conditions that affect availability and portability.

The checker reuses the streaming project manifest and produces findings for
archive, transfer, collaboration, and CI review. Findings concern operational
health, not the creative quality of the session.

The standalone path is main() -> run() -> parse_project_manifest() ->
build_health_findings(), followed by optional report writers. audit_project.py
calls the same finding and payload functions with its already parsed manifest,
so new checks belong here rather than in a second audit-specific parser.

A finding is one category of concern with an affected-item count and a bounded
list of examples. Overall status describes what was found; --fail-on separately
determines whether those findings make the process fail. Neither a healthy
status nor an existing file proves that Live can open or render the whole Set.

See ``docs/Project Health Checker.md`` for CLI and finding documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International
"""

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import time

from extract_project_manifest import (
    ProjectManifestError,
    asset_records,
    display_path,
    parse_project_manifest,
    plugin_records,
    safe_text,
    sample_records,
    summary_payload,
    user_path,
)


SCRIPT_NAME = "check_project_health.py"
SCRIPT_VERSION = "2026.07.14"
REPORT_TITLE = "Project Health Results"
# This character-count threshold is a portability warning heuristic, not a
# universal OS path limit. It examines the resolved path text, not byte length.
LONG_PATH_WARNING_LENGTH = 240

# These colors affect terminal presentation only. Severity strings/category keys
# remain the durable interface used by JSON reports and audit_project.py.
ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
FG_GREEN = "\033[38;5;114m"
FG_RED = "\033[38;5;203m"
FG_YELLOW = "\033[38;5;221m"
FG_MUTED = "\033[38;5;244m"
FG_VALUE = "\033[38;5;250m"
FG_TITLE = "\033[38;5;153m"


@dataclass
class HealthFinding:
    """Represent one category of project-health evidence and example affected items.

    severity is critical, warning, or info; category is the stable machine-facing
    key used by JSON consumers and audit handoff flags. count measures affected
    items or values, not finding objects. items is often capped at 50 examples at
    construction time, even in JSON; it is not guaranteed to enumerate every use.
    """

    severity: str
    category: str
    message: str
    count: int = 0
    items: list = field(default_factory=list)


class HealthArgumentParser(argparse.ArgumentParser):
    """Report malformed command-line usage with the toolkit's error layout.

    Usage exits with code 2 before any parsing or report writing. Runtime errors
    and finding-based failures use code 1 but are handled through different paths.
    """

    def error(self, message):
        """Write the parser's explanation to stderr and raise SystemExit with code 2.

        This override changes presentation, not argparse's validation or the point at
        which it stops. main() does not convert usage errors into runtime errors.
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
    """Create parent directories for an optional health report Path.

    Existing directories are reused. Permission/OS failures become the shared
    ProjectManifestError so both the standalone and audit CLIs can report them.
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


def path_is_inside(candidate, root):
    """Test containment of caller-normalized paths using Python 3.9-compatible logic.

    candidate.relative_to(root) avoids false string-prefix matches and includes
    root itself. This helper does not resolve paths or establish file existence.
    """
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def sample_label(sample):
    """Choose stored sample identity text for a useful human-readable finding item.

    Prefer explicit path, then relative path, then recorded CRC or byte size. The
    final fallback keeps pathless incomplete records visible in a report rather
    than silently losing the affected item.
    """
    return (
        sample.path
        or sample.relative_path
        or sample.original_crc
        or sample.original_file_size
        or "(unnamed sample reference)"
    )


def asset_label(asset):
    """Build an asset label using stored identity plus available ownership context.

    Distinct device names are preferred to track names, and sorted for stable
    output. These labels explain findings; they are not keys for deduplication.
    """
    label = asset.path or asset.relative_path or asset.original_crc or "(unnamed asset)"
    context = ", ".join(sorted(asset.devices)) or ", ".join(sorted(asset.tracks))
    return f"{label} [{context}]" if context else label


def sample_candidate_path(sample, als_path):
    """Choose the manifest's best sample path for containment and length checks.

    A resolved_path can be a diagnostic missing-file candidate, not proof of an
    existing file. Without one, prefer stored Path, then interpret RelativePath
    against the ALS directory. Return None when no path information is available.
    """
    if sample.resolved_path:
        return Path(sample.resolved_path).expanduser()
    if sample.path:
        return Path(sample.path).expanduser()
    if sample.relative_path:
        relative = Path(sample.relative_path)
        return relative if relative.is_absolute() else als_path.parent / relative
    return None


def severity_counts(findings):
    """Count finding objects by severity, retaining explicit zeroes for standard keys.

    A missing-sample finding with 100 affected samples adds one critical finding,
    not 100. Unknown severity strings are retained as additional keys, although
    built-in checks use only critical, warning, and info.
    """
    counts = {"critical": 0, "warning": 0, "info": 0}

    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1

    return counts


def health_status(findings):
    """Choose critical, warning, or healthy from the strongest finding severity.

    Info findings do not lower the displayed status. This is independent of the
    --fail-on threshold, so a report can be critical while its requested exit
    code is zero, or healthy while --fail-on=any fails on an info finding.
    """
    counts = severity_counts(findings)

    if counts["critical"]:
        return "critical"
    if counts["warning"]:
        return "warning"
    return "healthy"


def status_color(status):
    """Map displayed health status to red, yellow, or green presentation.

    Color follows evidence severity rather than the process exit code. Unrecognized
    status values use the same green fallback as healthy.
    """
    if status == "critical":
        return FG_RED
    if status == "warning":
        return FG_YELLOW
    return FG_GREEN


def exit_code_for(findings, fail_on):
    """Return 0 or 1 according to the caller's finding threshold.

    Supported CLI values are none, critical, warning, and any. none suppresses only
    finding-based failures; input/write errors still fail elsewhere. warning also
    includes critical findings. The final branch treats any other supplied value
    like any, so internal callers should pass the same validated CLI choices.
    """
    counts = severity_counts(findings)

    if fail_on == "none":
        return 0
    if fail_on == "critical":
        return 1 if counts["critical"] else 0
    if fail_on == "warning":
        return 1 if counts["critical"] or counts["warning"] else 0
    return 1 if findings else 0


def finding_to_dict(finding):
    """Expose a finding using stable JSON field names and a shallow copy of items.

    count remains the complete affected count even when items contains only its
    bounded examples. Changing category names also affects audit handoff checks.
    """
    return {
        "severity": finding.severity,
        "category": finding.category,
        "message": finding.message,
        "count": finding.count,
        "items": list(finding.items),
    }


def build_health_findings(manifest, als_path):
    """Inspect a parsed manifest and return prioritized findings without reparsing XML.

    als_path establishes the project root as its containing directory. Existence
    and device-state fields come from Project Manifest; this checker additionally
    normalizes sample paths for containment/length checks. It does not instantiate
    devices, decode audio, or repair references.

    The append order is the display priority: availability blockers first, then
    portability/hygiene warnings, then context-only information. Most affected-item
    examples are capped at 50 while count retains the complete total. Add new
    checks only when the underlying manifest field has a deliberate interpretation.
    """
    findings = []
    # Take the manifest's deterministic views so affected-item examples have
    # stable ordering. These helpers include native devices as well as plug-ins.
    samples = sample_records(manifest)
    assets = asset_records(manifest)
    devices = plugin_records(manifest)
    summary = summary_payload(manifest)
    project_root = als_path.parent.resolve(strict=False)

    # 1. Surface availability blockers. Missing media are assessed from earlier
    # resolution, while placeholder flags are explicit state stored in the Set.
    # Neither check attempts to load a plug-in or search the whole computer.
    missing_samples = [sample for sample in samples if not sample.exists]
    if missing_samples:
        findings.append(
            HealthFinding(
                "critical",
                "missing_samples",
                "Sample references are missing or could not be resolved.",
                count=len(missing_samples),
                items=[sample_label(sample) for sample in missing_samples[:50]],
            )
        )

    placeholder_plugins = [device for device in devices if device.placeholder == "true"]
    if placeholder_plugins:
        findings.append(
            HealthFinding(
                "critical",
                "placeholder_plugins",
                "Plugin devices are placeholders and may be unavailable.",
                count=len(placeholder_plugins),
                items=[
                    f"{device.track_name}: {device.manufacturer} {device.name}".strip()
                    for device in placeholder_plugins[:50]
                ],
            )
        )

    # 2. Evaluate portability independently from existence. A missing reference
    # can also be external, and a valid external file still needs attention when
    # transferring the project. Keep both findings rather than hiding one.
    outside_project_samples = []
    long_path_samples = []

    for sample in samples:
        candidate = sample_candidate_path(sample, als_path)
        label = sample_label(sample)

        if candidate is not None:
            # Normalize even missing paths so containment and length are meaningful.
            # Resolvable symlinks affect this host's result; the stored path is still
            # retained in the sample record for source provenance.
            normalized = candidate.resolve(strict=False)
            if not path_is_inside(normalized, project_root):
                outside_project_samples.append(label)

            if len(str(normalized)) > LONG_PATH_WARNING_LENGTH:
                long_path_samples.append(str(normalized))
        elif len(label) > LONG_PATH_WARNING_LENGTH:
            long_path_samples.append(label)

    if outside_project_samples:
        findings.append(
            HealthFinding(
                "warning",
                "outside_project_samples",
                "Sample references appear to point outside the ALS file's folder.",
                count=len(outside_project_samples),
                items=outside_project_samples[:50],
            )
        )

    if long_path_samples:
        findings.append(
            HealthFinding(
                "warning",
                "long_sample_paths",
                f"Sample paths exceed {LONG_PATH_WARNING_LENGTH} characters.",
                count=len(long_path_samples),
                items=long_path_samples[:50],
            )
        )

    # 3. Inspect preset-file references separately from audio availability. A
    # missing preset file is a warning because device state may still be embedded
    # in the Set; this check does not prove that the device state is unusable.
    preset_assets = [asset for asset in assets if asset.asset_type == "preset"]
    missing_presets = [asset for asset in preset_assets if not asset.exists]
    if missing_presets:
        findings.append(
            HealthFinding(
                "warning",
                "missing_preset_references",
                (
                    "Referenced preset files were not found locally. Device state may "
                    "still be embedded in the ALS, but the named preset files could not "
                    "be verified."
                ),
                count=len(missing_presets),
                items=[asset_label(asset) for asset in missing_presets[:50]],
            )
        )

    external_presets = [asset for asset in preset_assets if not asset.inside_project]
    if external_presets:
        findings.append(
            HealthFinding(
                "warning",
                "external_preset_references",
                "Preset file references point outside the ALS file's folder.",
                count=len(external_presets),
                items=[asset_label(asset) for asset in external_presets[:50]],
            )
        )

    # 4. Compare nonempty sample-rate strings recorded in SampleRef metadata.
    # This does not open audio files or numerically normalize alternate spellings
    # of the same rate; it reports distinct stored values as this parser sees them.
    sample_rates = sorted(
        {
            sample.default_sample_rate
            for sample in samples
            if sample.default_sample_rate not in ("", None)
        }
    )
    if len(sample_rates) > 1:
        findings.append(
            HealthFinding(
                "warning",
                "mixed_sample_rates",
                "Referenced samples report multiple default sample rates.",
                count=len(sample_rates),
                items=sample_rates,
            )
        )

    # 5. Report explicit disabled states as handoff context, not a judgment of
    # creative intent. Unknown empty states are not treated as disabled.
    disabled_clips = [clip for clip in manifest.clips if clip.disabled == "true"]
    if disabled_clips:
        findings.append(
            HealthFinding(
                "warning",
                "disabled_clips",
                "Disabled clips are present.",
                count=len(disabled_clips),
                items=[
                    f"{clip.track_name}: {clip.name or clip.clip_id}"
                    for clip in disabled_clips[:50]
                ],
            )
        )

    disabled_devices = [device for device in devices if device.enabled == "false"]
    if disabled_devices:
        findings.append(
            HealthFinding(
                "warning",
                "disabled_devices",
                "Disabled devices/plugins are present.",
                count=len(disabled_devices),
                items=[
                    f"{device.track_name}: {device.manufacturer} {device.name}".strip()
                    for device in disabled_devices[:50]
                ],
            )
        )

    # 6. Warn only about the parser's explicit Unknown manufacturer fallback for
    # third-party devices. Native devices receive Ableton as their fallback and
    # should not be included merely because their XML lacks a vendor field.
    unknown_plugins = [
        device
        for device in devices
        if device.category == "third_party_plugin" and device.manufacturer == "Unknown"
    ]
    if unknown_plugins:
        findings.append(
            HealthFinding(
                "warning",
                "unknown_plugin_authors",
                "Third-party plugins with unknown manufacturers are present.",
                count=len(unknown_plugins),
                items=[f"{device.track_name}: {device.name}" for device in unknown_plugins[:50]],
            )
        )

    unnamed_tracks = [track for track in manifest.tracks if not track.name]
    if unnamed_tracks:
        findings.append(
            HealthFinding(
                "warning",
                "unnamed_tracks",
                "Tracks without names are present.",
                count=len(unnamed_tracks),
                items=[f"track {track.track_index} ({track.track_type})" for track in unnamed_tracks[:50]],
            )
        )

    # 7. Add nonblocking context after warnings. Freeze media may be needed to
    # reconstruct playback even though the presence of freeze clips is not itself
    # an availability failure.
    if summary["freeze_clip_count"]:
        findings.append(
            HealthFinding(
                "info",
                "frozen_clips",
                "Freeze clips are present; include freeze/sample media when archiving.",
                count=summary["freeze_clip_count"],
                items=[],
            )
        )

    # An empty sample inventory is visible evidence, not necessarily an empty
    # project: MIDI-only material can be valid. This info finding leaves displayed
    # health healthy, but it still counts under the --fail-on=any policy.
    if not samples:
        findings.append(
            HealthFinding(
                "info",
                "no_sample_references",
                "No sample/audio file references were detected.",
                count=0,
                items=[],
            )
        )

    return findings


def health_payload(manifest, findings, als_path, fail_on):
    """Build a JSON-ready health result with evidence status and requested exit policy.

    The same data shape is consumed by audit_project.py. Metadata records the
    chosen threshold and the Set's stored Ableton creator/schema fields; it does
    not report the version installed on this machine. No files are written here.
    """
    status = health_status(findings)

    return {
        "metadata": {
            "generated_by": SCRIPT_NAME,
            "version": SCRIPT_VERSION,
            "source_file": display_path(als_path),
            "fail_on": fail_on,
            "ableton": {
                "creator": manifest.ableton_creator,
                "major_version": manifest.ableton_major_version,
                "minor_version": manifest.ableton_minor_version,
            },
        },
        "status": status,
        "exit_code": exit_code_for(findings, fail_on),
        "summary": summary_payload(manifest),
        "finding_counts": severity_counts(findings),
        "findings": [finding_to_dict(finding) for finding in findings],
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


def write_markdown_report(manifest, findings, path, als_path, fail_on):
    """Replace the optional health Markdown report, creating its parent directories.

    All findings are listed in priority order, with the bounded examples already
    held by each finding. This writer does not determine severity or exit policy;
    health_payload supplies those values. OS failures raise ProjectManifestError.
    """
    payload = health_payload(manifest, findings, als_path, fail_on)
    lines = [
        "# Project Health",
        "",
        f"- Source: `{Path(als_path).name}`",
        f"- Generated by: `{SCRIPT_NAME}`",
        f"- Version: `{SCRIPT_VERSION}`",
        f"- Ableton creator: `{payload['metadata']['ableton']['creator'] or 'unknown'}`",
        f"- Ableton major version: `{payload['metadata']['ableton']['major_version'] or 'unknown'}`",
        f"- Ableton minor version: `{payload['metadata']['ableton']['minor_version'] or 'unknown'}`",
        f"- Status: `{payload['status']}`",
        f"- Exit code with current threshold: `{payload['exit_code']}`",
        "",
        "## Finding Counts",
        "",
        markdown_table(
            ("Severity", "Findings"),
            sorted(payload["finding_counts"].items()),
        ),
        "",
        "## Project Summary",
        "",
        markdown_table(
            ("Metric", "Value"),
            [(key.replace("_", " ").title(), value) for key, value in payload["summary"].items()],
        ),
        "",
        "## Findings",
        "",
    ]

    # Distinguish an empty finding list from findings whose affected count is
    # zero. The latter still has a meaningful category and explanatory message.
    if not findings:
        lines.extend(["No project-health findings were detected.", ""])
    else:
        for finding in findings:
            lines.extend(
                [
                    f"### {finding.severity.title()}: {finding.category}",
                    "",
                    finding.message,
                    "",
                    f"- Count: `{finding.count}`",
                ]
            )
            if finding.items:
                lines.append("- First affected items:")
                lines.extend(f"  - `{safe_text(item)}`" for item in finding.items)
            lines.append("")

    ensure_parent_directory(path)

    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the Markdown health report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the Markdown health report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def write_json_report(manifest, findings, path, als_path, fail_on, json_format):
    """Replace the health JSON report, creating parent directories as needed.

    Pretty/compact formatting changes whitespace only; Unicode is preserved in
    either form. Writes go directly to the destination rather than a temporary
    file, so a later error can leave a partial output for the caller to inspect.
    Callers must choose an output Path distinct from input files.
    """
    payload = health_payload(manifest, findings, als_path, fail_on)
    # Both serialization styles carry identical evidence. Keep presentation
    # whitespace out of policy so compact JSON remains suitable for automation.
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
            "Permission denied while writing the JSON health report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the JSON health report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def parse_args():
    """Parse an input Set, optional report Paths, and the finding failure threshold.

    Default behavior writes only the terminal summary and fails on critical
    findings. argparse validates fail-on and JSON-format choices; input existence
    and output writability are handled after parsing when run() performs the work.
    """
    parser = HealthArgumentParser(
        description="Check Ableton project health from an .als session file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/check_project_health.py song.als\n"
            "  python3 src/check_project_health.py song.als --markdown=health.md\n"
            "  python3 src/check_project_health.py song.als --json=health.json\n"
            "  python3 src/check_project_health.py song.als --fail-on=warning\n"
            "  python3 src/check_project_health.py song.als --fail-on=none --json=health.json"
        ),
    )
    parser.add_argument(
        "als_path",
        help="Path to the Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )
    parser.add_argument(
        "--markdown",
        metavar="PATH",
        help="Write a Markdown project-health report to PATH.",
    )
    parser.add_argument(
        "-j",
        "--json",
        metavar="PATH",
        help="Write a JSON project-health report to PATH.",
    )
    parser.add_argument(
        "--json-format",
        choices=("pretty", "compact"),
        default="pretty",
        help="JSON formatting style. Default: pretty.",
    )
    parser.add_argument(
        "--fail-on",
        choices=("critical", "warning", "any", "none"),
        default="critical",
        help="Finding severity threshold that returns exit code 1. Default: critical.",
    )
    return parser.parse_args()


def run(args):
    """Parse once, classify findings, and write the requested health report formats.

    args is the validated argparse namespace. Markdown is written before JSON;
    neither is required for terminal-only use. The result dictionary carries a
    human status separately from the selected threshold's exit code. Earlier
    reports are not rolled back if a later write fails.
    """
    als_path = user_path(args.als_path)
    markdown_path = user_path(args.markdown) if args.markdown else None
    json_path = user_path(args.json) if args.json else None
    started_at = time.perf_counter()

    # Extract once, then reuse the resulting records for findings, counts, and
    # each writer. audit_project.run uses these same functions on its own manifest.
    manifest = parse_project_manifest(als_path)
    findings = build_health_findings(manifest, als_path)
    status = health_status(findings)
    counts = severity_counts(findings)
    outputs = []

    # Optional output paths control only writing. Findings and exit policy
    # remain the same for terminal-only, Markdown, JSON, or both reports.
    if markdown_path:
        write_markdown_report(manifest, findings, markdown_path, als_path, args.fail_on)
        outputs.append(markdown_path)

    if json_path:
        write_json_report(
            manifest,
            findings,
            json_path,
            als_path,
            args.fail_on,
            args.json_format,
        )
        outputs.append(json_path)

    rows = [
        ("input", display_path(als_path)),
        ("ableton", manifest.ableton_creator or "unknown"),
        ("critical", counts["critical"]),
        ("warnings", counts["warning"]),
        ("info", counts["info"]),
    ]
    rows.extend(("output", display_path(path)) for path in outputs)
    rows.append(("elapsed", format_elapsed(started_at)))

    return {
        "status": status,
        "status_color": status_color(status),
        "rows": rows,
        "exit_code": exit_code_for(findings, args.fail_on),
    }


def main():
    """Run the health CLI and render expected runtime failures without a traceback.

    Usage errors terminate with code 2 during parse_args. ProjectManifestError
    becomes a stderr report and code 1. Finding-based code 1 is still a completed
    report, so normal result output remains on stdout in that case.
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
