#!/usr/bin/env python3

"""
Build a repeatable Ableton project audit bundle.

The audit combines project inventory, health findings, and an optional semantic
diff without shelling out to the individual CLIs. It parses the current manifest
once and reuses that object across reports to avoid hidden full-project passes.

This module orchestrates the other tools through Python function calls. The
normal path is main() -> run(): read the current manifest, classify health,
optionally compare a saved baseline, then write the component and top-level
reports. Follow write_bundle_outputs() for file ordering and audit_status()
for display policy. Extraction details live in extract_project_manifest.py;
checks and comparison rules live in check_project_health.py and
diff_als_semantic.py rather than being reimplemented here.

The bundle is a set of reports, not a copied or repaired Live project. Parsing
reads the Set, while writers replace named reports in the selected output
directory. Choose that directory to avoid source-file collisions: there is no
collision guard or bundle transaction, and old report files can remain there.
The outputs mapping describes only the files registered for the current run.

See ``docs/Project Audit Bundle.md`` for CLI and output documentation.

Author: Evan Musial <evan@evan.engineer>
License: Creative Commons Attribution-ShareAlike 4.0 International
"""

import argparse
import json
import os
from pathlib import Path
import sys
import time

# Import report-building functions, not CLI main() wrappers. Keeping orchestration
# in-process permits one current manifest to feed multiple reports and preserves
# the same finding/signature policy used by the standalone commands.
from check_project_health import (
    build_health_findings,
    exit_code_for,
    health_payload,
    severity_counts,
    write_json_report as write_health_json_report,
    write_markdown_report as write_health_markdown_report,
)
from diff_als_semantic import (
    build_semantic_diff,
    clip_entries,
    device_entries,
    diff_payload,
    locator_entries,
    sample_entries,
    semantic_snapshot,
    tempo_entries,
    time_signature_entries,
    track_entries,
    write_json_report as write_diff_json_report,
    write_markdown_report as write_diff_markdown_report,
)
from extract_locators import LocatorToolError, extract_locator_data
from extract_project_manifest import (
    ProjectManifestError,
    display_path,
    ensure_output_dir,
    parse_project_manifest,
    safe_text,
    summary_payload,
    user_path,
    write_json_report as write_manifest_json_report,
    write_markdown_report as write_manifest_markdown_report,
    write_tsv_outputs,
)


SCRIPT_NAME = "audit_project.py"
SCRIPT_VERSION = "2026.07.14"
REPORT_TITLE = "Project Audit Results"
# Bound only the top-level Markdown overview. Health report JSON and the audit
# payload retain all finding categories and the examples already attached to them.
MAX_REPORT_FINDINGS = 8

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
FG_GREEN = "\033[38;5;114m"
FG_RED = "\033[38;5;203m"
FG_YELLOW = "\033[38;5;221m"
FG_MUTED = "\033[38;5;244m"
FG_VALUE = "\033[38;5;250m"
FG_TITLE = "\033[38;5;153m"


class AuditArgumentParser(argparse.ArgumentParser):
    """Use the toolkit's error-report layout for invalid audit arguments.

    argparse usage failures stop with code 2 before work begins. Finding/diff gates
    and expected runtime failures use code 1 through separate paths in run()/main().
    """

    def error(self, message):
        """Write an argument-validation failure to stderr and exit with code 2.

        This does not create the output directory or parse any input Set. Runtime
        handlers must not reinterpret it as a completed audit with critical findings.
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


def default_output_dir(als_path):
    """Name the bundle directory under the current working directory.

    The input basename, including .als, is followed by .project-audit. A Set opened
    from another directory does not move the default reports beside that input.
    """
    return Path.cwd() / f"{als_path.name}.project-audit"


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


def dump_options(json_format):
    """Choose Unicode-preserving JSON whitespace options without changing the data.

    compact removes indentation and optional separator spaces; every other value
    uses the pretty fallback. The CLI restricts callers to compact or pretty.
    """
    if json_format == "compact":
        return {"ensure_ascii": False, "separators": (",", ":")}
    return {"ensure_ascii": False, "indent": 2}


def diff_snapshot_from_manifest(manifest, als_path):
    """Build the current Set's comparison snapshot while reusing its parsed manifest.

    Manifest fields/counters and signature helpers must match semantic_snapshot()
    in diff_als_semantic.py. Detailed locator/timing rows still require a locator
    parser pass, because ProjectManifest retains only timing counts. No locator
    export files are written. Use stable saved inputs to keep both reads coherent.
    """
    # Reuse inventory records, but do not invent detailed timing from raw counts.
    # This is the extra pass enabled by --before; the default audit avoids it.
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


def audit_status(health_report, semantic_diff):
    """Select display status in critical, review, warning, then healthy priority.

    Critical health blocks take precedence over a changed baseline. Otherwise a
    semantic difference requests review before ordinary health warnings. This
    status does not determine the exit code: run() separately applies --fail-on
    and --fail-on-diff, so critical/review can be displayed with code zero.
    """
    # Availability blockers dominate the headline. A diff requiring review does
    # not erase critical health evidence, while review outranks a warning-only
    # health report when there is no blocker.
    if health_report["status"] == "critical":
        return "critical"
    if semantic_diff is not None and semantic_diff["status"] == "different":
        return "review"
    if health_report["status"] == "warning":
        return "warning"
    return "healthy"


def status_color(status):
    """Choose the display color for the top-level audit status.

    Critical is red, warning/review are yellow, and other values use green. The
    selected failure thresholds do not change these evidence-oriented colors.
    """
    if status == "critical":
        return FG_RED
    if status in ("warning", "review"):
        return FG_YELLOW
    return FG_GREEN


def diff_summary(semantic_diff):
    """Return compact comparison counts, or None when no baseline comparison ran.

    Full per-category rows remain in the separate semantic diff output. The total
    change count includes summary metric changes; added/removed counts cover only
    signature occurrences, so these metrics are not interchangeable.
    """
    if semantic_diff is None:
        return None

    added = sum(section["added_count"] for section in semantic_diff["sections"])
    removed = sum(section["removed_count"] for section in semantic_diff["sections"])

    return {
        "status": semantic_diff["status"],
        "change_count": semantic_diff["change_count"],
        "summary_change_count": len(semantic_diff["summary_changes"]),
        "added_count": added,
        "removed_count": removed,
    }


def handoff_summary(health_report, semantic_diff):
    """Expose selected finding-presence flags and the two component statuses.

    Flags use stable health category names rather than interpreting display text.
    They are a convenient subset of the full findings, not a comprehensive ready
    or not-ready verdict. No baseline becomes not_run, distinct from a completed
    comparison that found no differences.
    """
    return {
        "health_status": health_report["status"],
        "semantic_diff_status": semantic_diff["status"] if semantic_diff else "not_run",
        "has_missing_samples": any(
            finding["category"] == "missing_samples"
            for finding in health_report["findings"]
        ),
        "has_placeholder_plugins": any(
            finding["category"] == "placeholder_plugins"
            for finding in health_report["findings"]
        ),
        "has_outside_project_samples": any(
            finding["category"] == "outside_project_samples"
            for finding in health_report["findings"]
        ),
        "has_disabled_material": any(
            finding["category"] in ("disabled_clips", "disabled_devices")
            for finding in health_report["findings"]
        ),
    }


def audit_payload(
    manifest,
    health_report,
    semantic_diff,
    outputs,
    als_path,
    before_path,
    fail_on,
    fail_on_diff,
    exit_code,
):
    """Assemble the top-level JSON-ready audit from already computed component data.

    outputs maps labels to Paths for this run; normalized absolute strings make
    those paths usable by report consumers. The embedded health findings reuse
    their existing bounded item examples. Performance metadata describes the
    orchestration strategy, not measured timings or proof of installed-Live
    compatibility. This function writes no files and does not reparse the Set.
    """
    status = audit_status(health_report, semantic_diff)

    return {
        "metadata": {
            "generated_by": SCRIPT_NAME,
            "version": SCRIPT_VERSION,
            "source_file": display_path(als_path),
            "before_file": display_path(before_path) if before_path else None,
            "fail_on": fail_on,
            "fail_on_diff": fail_on_diff,
            "ableton": {
                "creator": manifest.ableton_creator,
                "major_version": manifest.ableton_major_version,
                "minor_version": manifest.ableton_minor_version,
            },
            # These booleans record which orchestration paths this command uses. They
            # are intentionally distinct from timing measurements or assertions about
            # what Live itself did with the Set.
            "performance": {
                "manifest_reused_for_health": True,
                "full_locator_exports_written": False,
                "full_timeline_exports_written": False,
                "semantic_diff_requested": semantic_diff is not None,
            },
        },
        "status": status,
        "exit_code": exit_code,
        "handoff": handoff_summary(health_report, semantic_diff),
        "summary": summary_payload(manifest),
        "health": {
            "status": health_report["status"],
            "finding_counts": health_report["finding_counts"],
            "findings": health_report["findings"],
        },
        "semantic_diff": diff_summary(semantic_diff),
        "outputs": {
            key: display_path(path)
            for key, path in sorted(outputs.items())
        },
    }


def top_findings(health_report):
    """Select up to eight finding rows in the health checker's priority order.

    Do not sort by item count: a low-count availability blocker should remain
    ahead of a high-count hygiene warning. The full findings stay in health JSON
    and the top-level payload even when this Markdown overview shows a subset.
    """
    return [
        (
            finding["severity"],
            finding["category"],
            finding["count"],
            finding["message"],
        )
        for finding in health_report["findings"][:MAX_REPORT_FINDINGS]
    ]


def write_audit_markdown(payload, path):
    """Replace the top-level human-readable audit report using an assembled payload.

    The caller has already created the directory. This writer renders handoff
    flags, selected inventory metrics, prioritized health findings, optional diff
    counts, and the current run's file registry. It does not inspect disk or decide
    policy. Direct-write failures become ProjectManifestError and may leave a
    partial file; earlier component reports are not rolled back.
    """
    summary = payload["summary"]
    health = payload["health"]
    semantic_diff = payload["semantic_diff"]
    handoff = payload["handoff"]

    lines = [
        "# Project Audit",
        "",
        f"- Source: `{Path(payload['metadata']['source_file']).name}`",
        f"- Generated by: `{SCRIPT_NAME}`",
        f"- Version: `{SCRIPT_VERSION}`",
        f"- Ableton creator: `{payload['metadata']['ableton']['creator'] or 'unknown'}`",
        f"- Status: `{payload['status']}`",
        f"- Exit code with current thresholds: `{payload['exit_code']}`",
        "",
        "## Handoff Summary",
        "",
        markdown_table(
            ("Check", "Value"),
            [
                ("Health status", handoff["health_status"]),
                ("Semantic diff status", handoff["semantic_diff_status"]),
                ("Missing samples", "yes" if handoff["has_missing_samples"] else "no"),
                (
                    "Placeholder plugins",
                    "yes" if handoff["has_placeholder_plugins"] else "no",
                ),
                (
                    "Outside-project samples",
                    "yes" if handoff["has_outside_project_samples"] else "no",
                ),
                (
                    "Disabled material",
                    "yes" if handoff["has_disabled_material"] else "no",
                ),
            ],
        ),
        "",
        "## Project Summary",
        "",
        markdown_table(
            ("Metric", "Value"),
            [
                ("Tracks", summary["track_count"]),
                ("Clips", summary["clip_count"]),
                ("Unique samples", summary["unique_sample_count"]),
                ("Missing samples", summary["missing_sample_count"]),
                ("Devices", summary["device_count"]),
                ("Third-party plugins", summary["third_party_plugin_count"]),
                ("Locators", summary["locator_count"]),
                ("Tempo events", summary["tempo_event_count"]),
                ("Time-signature events", summary["time_signature_event_count"]),
            ],
        ),
        "",
        "## Health Findings",
        "",
        markdown_table(
            ("Severity", "Findings"),
            sorted(health["finding_counts"].items()),
        ),
        "",
    ]

    # Use the health checker's priority order and show a compact excerpt.
    # The complete category list remains available through the component reports.
    finding_rows = top_findings(health)
    if finding_rows:
        lines.extend(
            [
                markdown_table(
                    ("Severity", "Category", "Count", "Message"),
                    finding_rows,
                ),
                "",
            ]
        )
    else:
        lines.extend(["No project-health findings were detected.", ""])

    lines.extend(["## Semantic Diff", ""])

    # No baseline is different from an unchanged baseline. Keep that distinction
    # visible so readers cannot mistake a skipped comparison for a passing one.
    if semantic_diff is None:
        lines.extend(["No baseline was provided, so semantic diff was not run.", ""])
    else:
        lines.extend(
            [
                markdown_table(
                    ("Metric", "Value"),
                    [
                        ("Status", semantic_diff["status"]),
                        ("Change count", semantic_diff["change_count"]),
                        ("Summary changes", semantic_diff["summary_change_count"]),
                        ("Added rows", semantic_diff["added_count"]),
                        ("Removed rows", semantic_diff["removed_count"]),
                    ],
                ),
                "",
            ]
        )

    # Render the registry supplied by write_bundle_outputs, not a directory
    # listing. Old optional files can remain in reused directories and are not
    # part of this run merely because they still exist on disk.
    lines.extend(
        [
            "## Generated Files",
            "",
            markdown_table(
                ("Output", "Path"),
                [
                    (key.replace("_", " ").title(), value)
                    for key, value in sorted(payload["outputs"].items())
                ],
            ),
            "",
        ]
    )

    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the Markdown audit report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the Markdown audit report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def write_audit_json(payload, path, json_format):
    """Replace the top-level JSON audit using the requested whitespace style.

    The parent directory must exist. Unicode is preserved and a final newline is
    added. OS failures become ProjectManifestError; writes are direct rather than
    atomic, matching the component-report writers in this bundle.
    """
    try:
        with path.open("w", encoding="utf-8") as out:
            json.dump(payload, out, **dump_options(json_format))
            out.write("\n")
    except PermissionError as exc:
        raise ProjectManifestError(
            "Permission denied while writing the JSON audit report.",
            [("path", display_path(path))],
        ) from exc
    except OSError as exc:
        raise ProjectManifestError(
            "Unable to write the JSON audit report.",
            [("path", display_path(path)), ("detail", exc)],
        ) from exc


def parse_args():
    """Parse the input Set, optional baseline, output controls, and independent gates.

    Default output includes manifest/health/top-level reports plus TSV tables,
    and finding-based failure defaults to critical. --no-tsv affects only detailed
    tables. --fail-on-diff changes the exit policy only when a baseline actually
    produces a semantic comparison; it does not require --before during parsing.
    """
    parser = AuditArgumentParser(
        description="Build a bundled Ableton project audit report.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 src/audit_project.py song.als\n"
            "  python3 src/audit_project.py song.als --output-dir=song_audit\n"
            "  python3 src/audit_project.py after.als --before=before.als\n"
            "  python3 src/audit_project.py song.als --fail-on=warning --no-tsv"
        ),
    )
    parser.add_argument(
        "als_path",
        help="Path to the Ableton .als file. Plain XML and gzip-compressed ALS files are supported.",
    )
    parser.add_argument(
        "--before",
        metavar="PATH",
        help="Optional older/baseline .als file for semantic diff output.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        metavar="PATH",
        help="Directory for audit outputs. Default: <input filename>.project-audit.",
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
        help="Project-health severity threshold that returns exit code 1. Default: critical.",
    )
    parser.add_argument(
        "--fail-on-diff",
        action="store_true",
        help="Return exit code 1 when --before detects semantic differences.",
    )
    parser.add_argument(
        "--no-tsv",
        action="store_true",
        help="Do not write the detailed manifest TSV tables.",
    )
    return parser.parse_args()


def write_bundle_outputs(
    manifest,
    findings,
    health_report,
    semantic_diff_data,
    diff_sections,
    diff_summary_changes,
    output_dir,
    als_path,
    before_path,
    args,
    exit_code,
):
    """Write component reports, then top-level reports, returning their registry and payload.

    manifest/findings/health_report describe the same already parsed current Set.
    If semantic_diff_data is present, diff_sections and diff_summary_changes must
    be the comparison that produced it, and before_path must identify its baseline.
    args supplies the formatting/output flags and exit_code is precomputed policy.

    The existing output directory is the caller's responsibility. Writes happen
    sequentially: manifest, optional TSV, health, optional diff, then top-level
    audit. No rollback or stale-file removal occurs. Register both top-level Paths
    before building their payload so the file list can include the reports themselves.
    """
    outputs = {}

    # 1. Serialize the same manifest into the overview, full JSON, and optional
    # tables. Each path is registered only after its component write succeeds.
    inventory_markdown = output_dir / "project_inventory.md"
    write_manifest_markdown_report(manifest, inventory_markdown)
    outputs["project_inventory_markdown"] = inventory_markdown

    manifest_json = output_dir / "project_manifest.json"
    write_manifest_json_report(manifest, manifest_json, args.json_format)
    outputs["project_manifest_json"] = manifest_json

    if not args.no_tsv:
        for path in write_tsv_outputs(manifest, output_dir):
            outputs[path.stem] = path

    # 2. Pass the existing manifest and findings to health writers. Calling the
    # standalone health CLI here would repeat parsing and could produce different
    # host-resolution results if files changed between reads.
    health_markdown = output_dir / "project_health.md"
    write_health_markdown_report(
        manifest,
        findings,
        health_markdown,
        als_path,
        args.fail_on,
    )
    outputs["project_health_markdown"] = health_markdown

    health_json = output_dir / "project_health.json"
    write_health_json_report(
        manifest,
        findings,
        health_json,
        als_path,
        args.fail_on,
        args.json_format,
    )
    outputs["project_health_json"] = health_json

    # 3. Only register/write diff outputs for a comparison requested this run.
    # This does not delete semantic_diff files left by an earlier run with
    # a baseline; callers should consult the returned registry.
    if semantic_diff_data is not None:
        diff_markdown = output_dir / "semantic_diff.md"
        write_diff_markdown_report(
            before_path,
            als_path,
            diff_summary_changes,
            diff_sections,
            diff_markdown,
        )
        outputs["semantic_diff_markdown"] = diff_markdown

        diff_json = output_dir / "semantic_diff.json"
        write_diff_json_report(
            before_path,
            als_path,
            diff_summary_changes,
            diff_sections,
            diff_json,
            args.json_format,
        )
        outputs["semantic_diff_json"] = diff_json

    # 4. Reserve the top-level names before assembling their self-describing
    # file registry. Write the summary last so it refers to the component outputs
    # that have already completed. A final write error still has no bundle rollback.
    audit_markdown = output_dir / "project_audit.md"
    audit_json = output_dir / "project_audit.json"
    outputs["project_audit_markdown"] = audit_markdown
    outputs["project_audit_json"] = audit_json

    payload = audit_payload(
        manifest,
        health_report,
        semantic_diff_data,
        outputs,
        als_path,
        before_path,
        args.fail_on,
        args.fail_on_diff,
        exit_code,
    )
    write_audit_markdown(payload, audit_markdown)
    write_audit_json(payload, audit_json, args.json_format)

    return outputs, payload


def run(args):
    """Extract the current Set once, optionally compare a baseline, and write an audit bundle.

    args is the validated argparse namespace. The output directory is created
    before reading inputs and reused if it already exists. Manifest data is shared
    by health and audit summaries. A requested baseline adds its own snapshot reads
    plus current locator extraction for detailed semantic signatures.

    Compute process gates independently of display status, then write reports even
    when findings/differences produce code 1. Expected parsing/write errors instead
    propagate to main(). Successful completion returns terminal rows and the
    selected exit code; it does not certify that Live can load or render the Set.
    """
    als_path = user_path(args.als_path)
    before_path = user_path(args.before) if args.before else None
    output_dir = user_path(args.output_dir) if args.output_dir else default_output_dir(als_path)
    started_at = time.perf_counter()

    # Create/reuse the destination before any input read. This can leave an
    # empty directory after parsing fails and does not clean outputs from older runs.
    ensure_output_dir(output_dir)

    # 1. Parse the current inventory once, then derive health evidence from it.
    # These same objects feed every component writer and the final audit summary.
    manifest = parse_project_manifest(als_path)
    findings = build_health_findings(manifest, als_path)
    health_report = health_payload(manifest, findings, als_path, args.fail_on)
    semantic_diff_data = None
    diff_summary_changes = []
    diff_sections = []

    # 2. Optional comparison work is deliberately outside the default path.
    # The baseline uses the standalone snapshot builder; the current side borrows
    # the inventory we already have and adds only detailed locator/timing extraction.
    if before_path:
        before_snapshot = semantic_snapshot(before_path)
        after_snapshot = diff_snapshot_from_manifest(manifest, als_path)
        diff_summary_changes, diff_sections = build_semantic_diff(
            before_snapshot,
            after_snapshot,
        )
        semantic_diff_data = diff_payload(
            before_path,
            als_path,
            diff_summary_changes,
            diff_sections,
        )

    # 3. Apply two independent process gates. A semantic difference only forces
    # failure when requested; a health finding can independently force failure.
    # The headline status still describes the evidence regardless of these gates.
    exit_code = exit_code_for(findings, args.fail_on)
    if (
        args.fail_on_diff
        and semantic_diff_data is not None
        and semantic_diff_data["status"] == "different"
    ):
        exit_code = 1

    # 4. Write reports even when the chosen policy means code 1. A failing
    # health/diff gate is a completed, useful audit; an exception during a write
    # is a separate runtime failure and is rendered by main().
    outputs, payload = write_bundle_outputs(
        manifest,
        findings,
        health_report,
        semantic_diff_data,
        diff_sections,
        diff_summary_changes,
        output_dir,
        als_path,
        before_path,
        args,
        exit_code,
    )

    counts = severity_counts(findings)
    summary = summary_payload(manifest)
    rows = [
        ("input", display_path(als_path)),
        ("output", display_path(output_dir)),
        ("tracks", summary["track_count"]),
        ("clips", summary["clip_count"]),
        ("assets", summary["unique_asset_count"]),
        ("samples", summary["unique_sample_count"]),
        ("critical", counts["critical"]),
        ("warnings", counts["warning"]),
        ("diff", semantic_diff_data["status"] if semantic_diff_data else "not_run"),
        ("files", len(outputs)),
        ("elapsed", format_elapsed(started_at)),
    ]

    return {
        "status": payload["status"],
        "status_color": status_color(payload["status"]),
        "rows": rows,
        "exit_code": exit_code,
    }


def main():
    """Run the audit CLI and render expected extraction/serialization failures.

    parse_args can exit with usage code 2 before the runtime handler. Shared
    manifest/locator errors produce a stderr error report and code 1. A completed
    audit that fails its chosen policy still prints normal results on stdout.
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
