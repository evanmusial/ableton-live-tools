#!/usr/bin/env python3

"""
Benchmark Ableton Live Tools against the canonical validation ALS file.

The benchmark runs public CLI commands against a shared real-set fixture,
then reads each command's own reported elapsed time. It exercises normal XML
parsing, event building, and output writing. It does not measure total child
process lifetime: interpreter startup and argument parsing happen outside
those CLI timers.

This is a maintenance command, not a pass/fail performance test. Run
``main`` from a checkout with the canonical validation ALS available. Cases
below define public option combinations and temporary output locations;
``run_suite`` executes each case repeatedly, and ``print_summary`` reduces
its measured seconds to a median.

Optional Git-ref comparisons extract the referenced scripts and declared
import dependencies into temporary files. The current and baseline suites
use the same interpreter and fixture, but run sequentially rather than in
interleaved pairs. Host load, filesystem caches, and Python versions can
influence results, so small differences should not be treated as proof of
a performance change. See docs/Performance and Output Roadmap.md for the
measurement context attached to prior release numbers.
"""

from __future__ import annotations

import argparse
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path


# Anchor the fixture and child working directory to this script's checkout,
# not the caller's current directory. The elapsed regex is coupled to each CLI's
# human report label and therefore forms part of the benchmark interface.
REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATION_ALS = REPO_ROOT / "examples" / "validation" / "RYM_2026-03.als"
ELAPSED_RE = re.compile(r"^\s*elapsed\s+([0-9.]+)s\s*$", re.MULTILINE)

# A case is an export workload, not just a script. Keep lightweight and full
# shapes separate so parser work skipped by a narrow request remains measurable.
# {als} and {tmp} are expanded by build_command without invoking a shell.
BENCHMARK_CASES = (
    {
        "name": "Locators metadata TSV + JSON",
        "script": "extract_locators.py",
        "args": (
            "{als}",
            "--add-offset=27",
            "--columns=all",
            "--output={tmp}/locators_metadata.tsv",
            "--json={tmp}/locators_metadata.json",
            "--json-format=pretty",
        ),
    },
    {
        "name": "Timeline locator-only TSV",
        "script": "extract_timeline.py",
        "args": (
            "{als}",
            "--precision=3",
            "--event-types=locator",
            "--columns=wall_seconds,name,event_id,absolute_beats",
            "--output={tmp}/timeline_locators.tsv",
        ),
    },
    {
        "name": "Timeline beat-grid core TSV",
        "script": "extract_timeline.py",
        "args": (
            "{als}",
            "--grid=beats",
            "--event-types=tempo,time_signature,key,locator",
            "--columns=wall_time,event_type,song_position,absolute_beats,name,value,sample_index",
            "--output={tmp}/timeline_grid.tsv",
        ),
    },
    {
        "name": "Timeline full TSV + JSON",
        "script": "extract_timeline.py",
        "args": (
            "{als}",
            "--output={tmp}/timeline.tsv",
            "--json={tmp}/timeline.json",
        ),
    },
    {
        "name": "Project manifest full bundle",
        "script": "extract_project_manifest.py",
        "args": (
            "{als}",
            "--output-dir={tmp}/project_manifest",
            "--json-format=compact",
        ),
    },
    {
        "name": "Project audit bundle",
        "script": "audit_project.py",
        # The audit case remains current-only in this harness. Its dependencies
        # are not materialized for older refs here, so no baseline audit speedup is
        # reported by the standard comparison command.
        "compare_ref": False,
        "args": (
            "{als}",
            "--fail-on=none",
            "--output-dir={tmp}/project_audit",
            "--json-format=compact",
        ),
    },
)

# This explicit import map is required for isolated reference runs.
# A reference script importing a current dependency would mix implementations
# and make the timing comparison misleading even if the command completed.
REF_SCRIPT_DEPENDENCIES = {
    "extract_project_manifest.py": ("extract_locators.py",),
}


def parse_args() -> argparse.Namespace:
    """
    Parse benchmark controls and reject non-positive run counts.

    The default seven samples per case support a median that is less
    sensitive to one slow run. Invalid run counts are command-line usage
    errors handled by argparse before any subprocess or temporary output
    is created. The Git ref is resolved by git show, not checked out.
    """
    parser = argparse.ArgumentParser(
        description="Benchmark the Ableton Live Tools validation fixture.",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=7,
        help="Number of measured runs per benchmark case. Default: 7.",
    )
    parser.add_argument(
        "--compare-ref",
        metavar="GIT_REF",
        help="Optionally compare the working tree against a git ref, such as main.",
    )
    parser.add_argument(
        "--show-runs",
        action="store_true",
        help="Print individual elapsed times after the summary table.",
    )
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be at least 1")

    return args


def run_command(command: list[str]) -> float:
    """
    Run one CLI benchmark and return its self-reported elapsed seconds.

    ``command`` is an argv list, never shell text. Captured stdout must
    contain the stable elapsed report line and the child must exit zero;
    otherwise raise RuntimeError including output for diagnosis. A health
    failure must therefore be disabled in benchmark case arguments when
    missing fixture media is expected. Returned seconds have only the
    precision printed by the CLI and exclude its unmeasured startup work.
    """
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    # A successful timing label is not enough if the CLI also reported failure.
    # Surface both streams so schema/input/output problems are distinguishable
    # from the harness no longer recognizing the report format.
    if result.returncode != 0:
        raise RuntimeError(
            "Benchmark command failed with exit code "
            f"{result.returncode}:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )

    # Use the tool's processing timer, not subprocess wall time. In particular,
    # do not infer startup or argument-parser costs from the returned measurement.
    match = ELAPSED_RE.search(result.stdout)

    if not match:
        raise RuntimeError(f"Benchmark command did not report elapsed time:\n{result.stdout}")

    return float(match.group(1))


def materialize_ref_scripts(git_ref: str, temp_dir: Path) -> dict[str, Path]:
    """
    Materialize benchmarked scripts and import dependencies from a Git ref.

    Reference scripts run from a temporary directory. Dependencies keep their
    original filenames there so imports behave exactly as they do in ``src``.

    The caller supplies an existing writable temporary directory. Each
    benchmarked entry point gets a ref-prefixed filename, while imported
    dependencies get their real module names so Python resolves baseline
    code rather than accidentally importing the working tree's version.
    Dependencies are explicitly declared below, not discovered recursively;
    new cross-module imports must be reflected in REF_SCRIPT_DEPENDENCIES.
    A missing script or dependency is an error, not a skipped comparison.
    """
    scripts = {}

    script_names = sorted(
        {
            case["script"]
            for case in BENCHMARK_CASES
            if case.get("compare_ref", True)
        }
    )

    for script_name in script_names:
        output_path = temp_dir / f"{git_ref.replace('/', '_')}_{script_name}"
        result = subprocess.run(
            ["git", "show", f"{git_ref}:src/{script_name}"],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        if result.returncode != 0:
            raise RuntimeError(
                f"Unable to read src/{script_name} from {git_ref}:\n{result.stderr}"
            )

        output_path.write_text(result.stdout, encoding="utf-8")
        scripts[script_name] = output_path

    # Dependencies may themselves also be benchmarked entry points. Write a
    # second copy under the canonical import name because ref-prefixed script
    # names alone cannot satisfy ordinary Python imports.
    dependency_names = sorted(
        {
            dependency
            for script_name in script_names
            for dependency in REF_SCRIPT_DEPENDENCIES.get(script_name, ())
        }
    )

    for dependency_name in dependency_names:
        output_path = temp_dir / dependency_name
        result = subprocess.run(
            ["git", "show", f"{git_ref}:src/{dependency_name}"],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        if result.returncode != 0:
            raise RuntimeError(
                f"Unable to read src/{dependency_name} from {git_ref}:\n{result.stderr}"
            )

        output_path.write_text(result.stdout, encoding="utf-8")

    return scripts


def working_tree_scripts() -> dict[str, Path]:
    """
    Return benchmark script paths from the current working tree.

    Return paths in the attached checkout, including local uncommitted
    edits. Repeated cases for one script share the same entry-point path;
    they remain separate benchmark cases because their arguments differ.
    """
    return {
        case["script"]: REPO_ROOT / "src" / case["script"]
        for case in BENCHMARK_CASES
    }


def build_command(
    python_executable: str,
    script_path: Path,
    case_args: tuple[str, ...],
    output_dir: Path,
) -> list[str]:
    """
    Build one isolated CLI command from a benchmark case template.

    Only fixture/output placeholders are expanded inside argument strings.
    Paths and options remain distinct argv entries, so spaces do not need
    shell escaping. ``-B`` avoids writing bytecode into the checkout or
    materialized baseline directory. The caller creates output_dir first.
    """
    formatted_args = [
        arg.format(als=VALIDATION_ALS, tmp=output_dir)
        for arg in case_args
    ]
    return [python_executable, "-B", str(script_path), *formatted_args]


def run_suite(
    scripts: dict[str, Path],
    runs: int,
    python_executable: str,
    temp_root: Path,
    label: str,
) -> dict[str, list[float]]:
    """
    Run every applicable benchmark case and retain each elapsed sample.

    ``scripts`` determines which cases are available; a baseline mapping
    omits current-only cases. Case name, suite label, and run index produce
    separate output directories, avoiding output-file collisions between
    multiple shapes of the same script. Return all samples in seconds so
    summary printing and optional individual-run output share the evidence.
    No warm-up runs are discarded and no statistical pass/fail gate is applied.
    """
    results = {}

    for case in BENCHMARK_CASES:
        # The current-only flag is represented by absence from the reference
        # script mapping. Skip that baseline case without suppressing its current run.
        if case["script"] not in scripts:
            continue

        elapsed_values = []

        for run_index in range(runs):
            # Multiple timeline cases use the same script but different outputs.
            # Namespacing by case name as well as run index prevents reuse of those
            # paths from changing the work or overwriting evidence from another case.
            output_dir = temp_root / label / case["name"].replace(" ", "_") / str(run_index)
            output_dir.mkdir(parents=True, exist_ok=True)
            command = build_command(
                python_executable,
                scripts[case["script"]],
                case["args"],
                output_dir,
            )
            elapsed_values.append(run_command(command))

        results[case["name"]] = elapsed_values

    return results


def change_percent(baseline: float, current: float) -> str:
    """
    Describe a lower current runtime as faster and a higher one as slower.

    Lower runtime is reported as faster. Percentages use the baseline as
    the denominator; an absent/nonpositive reference cannot support a useful
    relative change and yields an empty label.
    """
    if baseline <= 0:
        return ""

    change = ((baseline - current) / baseline) * 100
    return f"{change:.1f}% faster" if change >= 0 else f"{abs(change):.1f}% slower"


def print_summary(current_results, baseline_results=None) -> None:
    """
    Print median runtimes as a Markdown table, with comparison when present.

    Case order follows BENCHMARK_CASES so reports are directly comparable.
    A case omitted from the baseline remains visible as current-only instead
    of implying a zero reference runtime or an infinite improvement.
    """
    if baseline_results:
        print("| Case | Baseline Median | Current Median | Change |")
        print("| --- | ---: | ---: | ---: |")

        for case in BENCHMARK_CASES:
            name = case["name"]
            current = statistics.median(current_results[name])
            if name in baseline_results:
                baseline = statistics.median(baseline_results[name])
                print(
                    f"| {name} | `{baseline:.3f}s` | `{current:.3f}s` | "
                    f"`{change_percent(baseline, current)}` |"
                )
            else:
                print(f"| {name} | n/a | `{current:.3f}s` | `current only` |")
    else:
        print("| Case | Median |")
        print("| --- | ---: |")

        for case in BENCHMARK_CASES:
            name = case["name"]
            current = statistics.median(current_results[name])
            print(f"| {name} | `{current:.3f}s` |")


def print_runs(label: str, results: dict[str, list[float]]) -> None:
    """
    Print individual samples for variance and outlier inspection.

    Keep sample order to expose warm-cache effects and outliers hidden by
    a median. Missing baseline-only entries are skipped, matching run_suite's
    availability rule rather than printing fabricated measurements.
    """
    print(f"\n{label} runs:")

    for case in BENCHMARK_CASES:
        name = case["name"]
        if name not in results:
            continue
        values = ", ".join(f"{value:.3f}s" for value in results[name])
        print(f"- {name}: {values}")


def main() -> int:
    """
    Run the requested benchmark suites and print their summaries.

    TemporaryDirectory owns baseline source copies and every output file,
    cleaning them up even if a subprocess fails. If requested, the entire
    baseline suite runs first, then the current suite with the same Python
    executable. Summaries are printed after temporary output cleanup because
    only numeric samples are needed at that point.
    """
    args = parse_args()
    python_executable = sys.executable or "python3"

    # All generated files live under one owned temporary root. Cleanup is
    # scoped here rather than delegated to each subprocess, which keeps partial
    # outputs from failed cases from accumulating in the checkout.
    with tempfile.TemporaryDirectory(prefix="ableton-live-tools-benchmark-") as temp:
        temp_root = Path(temp)
        baseline_results = None

        if args.compare_ref:
            baseline_scripts = materialize_ref_scripts(args.compare_ref, temp_root)
            baseline_results = run_suite(
                baseline_scripts,
                args.runs,
                python_executable,
                temp_root,
                "baseline",
            )

        current_results = run_suite(
            working_tree_scripts(),
            args.runs,
            python_executable,
            temp_root,
            "current",
        )

    print_summary(current_results, baseline_results)

    if args.show_runs:
        if baseline_results:
            print_runs("Baseline", baseline_results)
        print_runs("Current", current_results)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
