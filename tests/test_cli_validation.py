"""End-to-end regression tests for the public Ableton Live Tools CLIs.

This suite runs the six ALS-reading command-line tools in subprocesses against
examples/validation/RYM_2026-03.als. It covers the whole user path: arguments,
compressed XML parsing, report files, serialized values, diagnostics, and exit
status. Plug-in database extraction has its own synthetic catalog suite in
test_plugin_inventory.py; small timing/defensive helpers are covered separately.

The canonical set includes many tracks, clips, devices, locators, and referenced
assets, but the referenced audio/preset files are not bundled here. Missing
media is therefore expected evidence for health tests, not test corruption.
Fixtures and expected counts are described in examples/validation/README.md.

Temporary output directories prevent generated reports from replacing checked-in
examples. Creator-string compatibility cases modify one older fixture's metadata;
they are smoke tests, not independent sets saved by every named Live release.
"""

import csv
import gzip
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


# Resolve fixtures relative to this file, independent of the shell's directory.
# The canonical session and golden reports are maintained data, not files this
# suite may regenerate in place.
REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DIR = REPO_ROOT / "examples" / "validation"
ALS_PATH = EXAMPLES_DIR / "RYM_2026-03.als"
LOCATORS_SCRIPT = REPO_ROOT / "src" / "extract_locators.py"
TIMELINE_SCRIPT = REPO_ROOT / "src" / "extract_timeline.py"
MANIFEST_SCRIPT = REPO_ROOT / "src" / "extract_project_manifest.py"
HEALTH_SCRIPT = REPO_ROOT / "src" / "check_project_health.py"
DIFF_SCRIPT = REPO_ROOT / "src" / "diff_als_semantic.py"
AUDIT_SCRIPT = REPO_ROOT / "src" / "audit_project.py"


class CliValidationTests(unittest.TestCase):
    """Protect complete public workflows against known serialized examples.

    Most cases ask run_cli to require success immediately. Tests expecting a health
    threshold, semantic difference, missing input, or usage error set check=False
    and assert the intended status themselves. Subprocess capture also exercises
    the non-interactive, uncolored diagnostic paths used by automation.

    Golden text/binary comparisons are intentionally strict. Structured comparisons
    normalize only explicitly variable fields, preserving the musical/project data
    that should remain stable across checkouts and script releases.
    """

    def run_cli(self, *args, check=True):
        """Launch the requested script using python3 from PATH and capture both streams.

        args contains the script path followed by its public arguments. The repository
        root is the working directory, making relative fixture references predictable.
        The existing environment is retained, including any opt-in coverage startup
        hook; PYTHONDONTWRITEBYTECODE prevents bytecode artifacts during the run.

        check=True turns a nonzero status into a test failure with full diagnostics.
        With check=False, the caller must assert the expected status and any error/report
        contract. This helper does not treat a deliberate health/diff failure as success.
        """
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        result = subprocess.run(
            ["python3", *map(str, args)],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        if check and result.returncode != 0:
            self.fail(
                "Command failed with exit code "
                f"{result.returncode}:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
            )

        return result

    def assert_files_match(self, expected_path, actual_path):
        """Compare complete UTF-8 contents rather than selected output fragments.

        This guards headings, quoting, field order, formatting, and locator labels as
        well as values. Paths must name existing test/golden files; read errors should
        fail the test rather than be converted into an empty comparison.
        """
        expected = Path(expected_path).read_text(encoding="utf-8")
        actual = Path(actual_path).read_text(encoding="utf-8")
        self.assertEqual(actual, expected)

    def assert_binary_files_match(self, expected_path, actual_path):
        """Compare every byte of a generated binary export with its golden fixture.

        MIDI timing and marker files are not normalized. Exact comparison catches
        changes in chunk lengths, event ordering, delta encodings, and text payloads
        that presence checks alone would miss.
        """
        expected = Path(expected_path).read_bytes()
        actual = Path(actual_path).read_bytes()
        self.assertEqual(actual, expected)

    def write_modified_fixture(self, output_path, replacements):
        """Write a gzip-compressed copy with exact, one-occurrence XML replacements.

        Each requested old byte sequence must exist before replacement. This ensures
        a changed fixture layout cannot silently turn a mutation test into the unchanged
        baseline case. The checked-in ALS is never rewritten; only output_path changes.
        """
        xml_payload = gzip.decompress(ALS_PATH.read_bytes())

        # Assert the mutation's precondition before changing the copy. Otherwise an
        # updated XML fixture could make the intended regression scenario disappear.
        for old_payload, new_payload in replacements:
            self.assertIn(old_payload, xml_payload)
            xml_payload = xml_payload.replace(old_payload, new_payload, 1)

        Path(output_path).write_bytes(gzip.compress(xml_payload))

    def write_creator_fixture(self, output_path, creator):
        """Change only the canonical set's Creator attribute in a temporary copy.

        The original musical/project structure remains from the Live 12.3.6 fixture.
        Callers can exercise metadata tolerance and propagation for a newer label, but
        this helper cannot establish that release's complete serialization compatibility.
        """
        self.write_modified_fixture(
            output_path,
            [
                (
                    b'Creator="Ableton Live 12.3.6"',
                    f'Creator="{creator}"'.encode("utf-8"),
                )
            ],
        )

    def test_extract_locators_highres_fixtures_match(self):
        """Preserve precise locator timestamps, headings, labels, and offset behavior.

        The three-decimal export and 27-second offset are shared by the high-resolution
        TSV and Mixcloud examples. Comparing both full files catches disagreement
        between serializers that consume the same computed locator rows.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators_highres.tsv"
            actual_mixcloud = temp_path / "RYM_2026-03_mixcloud_highres.txt"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--precision=3",
                "--output",
                actual_tsv,
                "--mixcloud",
                actual_mixcloud,
                "--time-header=Time",
                "--label-header=Title",
                "--add-offset=27",
            )

            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_locators_highres.tsv",
                actual_tsv,
            )
            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_mixcloud_highres.txt",
                actual_mixcloud,
            )

    def test_extract_locators_metadata_fixtures_match(self):
        """Preserve all selected locator metadata in TSV and structured JSON.

        The all-column fixture includes tempo, musical position, raw/normalized time,
        identifiers, numbering, and neighboring-locator intervals. Only script version
        and absolute source path are normalized in JSON; all exported values and column
        ordering must otherwise match the canonical example exactly.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators_metadata.tsv"
            actual_json = temp_path / "RYM_2026-03_locators_metadata.json"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--add-offset=27",
                "--columns=all",
                "--output",
                actual_tsv,
                "--json",
                actual_json,
                "--json-format=pretty",
            )

            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_locators_metadata.tsv",
                actual_tsv,
            )

            expected = json.loads(
                (EXAMPLES_DIR / "RYM_2026-03_locators_metadata.json").read_text(
                    encoding="utf-8"
                )
            )
            actual = json.loads(actual_json.read_text(encoding="utf-8"))

            # The fixture records the absolute path from the machine that
            # generated it. The script version also changes as releases are
            # cut. Normalize both fields so clones in other locations can still
            # verify the semantic JSON output.
            expected["version"] = "<normalized>"
            actual["version"] = "<normalized>"
            expected["source_file"] = "<normalized>"
            actual["source_file"] = "<normalized>"
            self.assertEqual(actual, expected)

    def test_extract_locators_audition_marker_fixture_matches(self):
        """Keep Audition's tab-separated marker import format despite its .csv suffix.

        The 27-second offset is applied before marker formatting. Comparing the complete
        fixture protects fixed marker fields and millisecond timestamps, including the
        intentional extension/content mismatch required by this export workflow.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators.tsv"
            actual_audition = temp_path / "RYM_2026-03_audition_markers.csv"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--add-offset=27",
                "--output",
                actual_tsv,
                "--audition",
                actual_audition,
            )

            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_audition_markers.csv",
                actual_audition,
            )

    def test_extract_locators_interchange_format_fixtures_match(self):
        """Preserve distinct CSV, chapter, cue-sheet, and REAPER export contracts.

        One extraction feeds several writers with the same locator rows and offset.
        The explicit rendered-audio filename affects the CUE sheet. Complete fixture
        comparisons catch each format's quoting, timing, headings, and fixed fields
        without assuming that all .csv outputs share the same layout.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators.tsv"
            actual_csv = temp_path / "RYM_2026-03_locators_metadata.csv"
            actual_webvtt = temp_path / "RYM_2026-03_chapters.vtt"
            actual_cue = temp_path / "RYM_2026-03_tracks.cue"
            actual_reaper = temp_path / "RYM_2026-03_reaper_markers.csv"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--add-offset=27",
                "--columns=all",
                "--output",
                actual_tsv,
                "--csv",
                actual_csv,
                "--webvtt",
                actual_webvtt,
                "--cue",
                actual_cue,
                "--cue-audio=RYM_2026-03.wav",
                "--reaper",
                actual_reaper,
            )

            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_locators_metadata.csv",
                actual_csv,
            )
            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_chapters.vtt",
                actual_webvtt,
            )
            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_tracks.cue",
                actual_cue,
            )
            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_reaper_markers.csv",
                actual_reaper,
            )

    def test_extract_locators_markdown_and_midi_fixtures_match(self):
        """Keep the human metadata table and beat-position MIDI marker stream stable.

        Markdown contains all selected wall-clock/musical fields. MIDI uses absolute
        Ableton beats rather than the text export's normalized/offset timestamps.
        Exact text and binary comparisons protect both coordinate-system contracts.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators.tsv"
            actual_markdown = temp_path / "RYM_2026-03_locators_metadata.md"
            actual_midi = temp_path / "RYM_2026-03_markers.mid"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--add-offset=27",
                "--columns=all",
                "--output",
                actual_tsv,
                "--markdown",
                actual_markdown,
                "--midi",
                actual_midi,
            )

            self.assert_files_match(
                EXAMPLES_DIR / "RYM_2026-03_locators_metadata.md",
                actual_markdown,
            )
            self.assert_binary_files_match(
                EXAMPLES_DIR / "RYM_2026-03_markers.mid",
                actual_midi,
            )

    def test_extract_locators_midi_timing_map_fixture_matches(self):
        """Preserve marker, tempo, and time-signature MIDI event serialization.

        The timing-map flag adds timing meta events to the same marker writer. A full
        binary fixture comparison checks the resulting event order and encodings;
        it does not exercise import/playback in a receiving DAW.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators.tsv"
            actual_midi = temp_path / "RYM_2026-03_markers_timing.mid"

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--add-offset=27",
                "--columns=all",
                "--output",
                actual_tsv,
                "--midi",
                actual_midi,
                "--midi-timing-map",
            )

            self.assert_binary_files_match(
                EXAMPLES_DIR / "RYM_2026-03_markers_timing.mid",
                actual_midi,
            )

    def test_extract_locators_daw_midi_presets_write_marker_maps(self):
        """Produce named Standard MIDI marker maps for each DAW convenience option.

        All four options share one writer but select distinct track-name payloads.
        Header/track-chunk and known-marker checks verify the exported container and
        preset naming without claiming a native Logic/Pro Tools/Cubase/Nuendo import test.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            actual_tsv = temp_path / "RYM_2026-03_locators.tsv"
            daw_outputs = {
                "logic": temp_path / "logic_markers.mid",
                "pro_tools": temp_path / "pro_tools_markers.mid",
                "cubase": temp_path / "cubase_markers.mid",
                "nuendo": temp_path / "nuendo_markers.mid",
            }

            self.run_cli(
                LOCATORS_SCRIPT,
                ALS_PATH,
                "--output",
                actual_tsv,
                "--logic-midi",
                daw_outputs["logic"],
                "--pro-tools-midi",
                daw_outputs["pro_tools"],
                "--cubase-midi",
                daw_outputs["cubase"],
                "--nuendo-midi",
                daw_outputs["nuendo"],
            )

            expected_track_names = {
                "logic": b"Logic Pro Marker Map",
                "pro_tools": b"Pro Tools Marker Map",
                "cubase": b"Cubase Marker Map",
                "nuendo": b"Nuendo Marker Map",
            }

            for key, path in daw_outputs.items():
                payload = path.read_bytes()
                self.assertTrue(payload.startswith(b"MThd"), key)
                self.assertIn(b"MTrk", payload, key)
                self.assertIn(expected_track_names[key], payload, key)
                self.assertIn(b"HAYLA - Fall Again", payload, key)

    def test_timeline_locator_rows_match_locator_metadata(self):
        """Keep the independent timeline and locator timing implementations aligned.

        Select absolute seconds, name, locator ID, and raw beats at matching precision.
        Fixture fields are addressed by heading so added metadata columns cannot shift
        the expected identity/time values. Exact row equality protects order and values.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            actual_tsv = Path(temp_dir) / "RYM_2026-03.timeline-locators.tsv"

            self.run_cli(
                TIMELINE_SCRIPT,
                ALS_PATH,
                "--precision=3",
                "--event-types=locator",
                "--columns=wall_seconds,name,event_id,absolute_beats",
                "--output",
                actual_tsv,
            )

            expected_rows = [["Wall Seconds", "Name", "Event ID", "Absolute Beats"]]
            with (EXAMPLES_DIR / "RYM_2026-03_locators_metadata.tsv").open(
                newline="", encoding="utf-8",
            ) as stream:
                for row in csv.DictReader(stream, delimiter="\t"):
                    expected_rows.append([
                        row["Absolute Seconds"], row["Locator Name"],
                        row["Locator ID"], row["Absolute Beats"],
                    ])
            with actual_tsv.open(newline="", encoding="utf-8") as stream:
                timeline_rows = list(csv.reader(stream, delimiter="\t"))

            self.assertEqual(timeline_rows, expected_rows)

    def test_timeline_zero_precision_preserves_integer_values_in_tsv_and_json(self):
        """Keep zero and trailing integer zeroes through the public timeline CLI.

        At 120 BPM, beats 0, 20, and 200 fall at 0, 10, and 100 seconds.
        A twenty-beat clip lasts ten seconds. The final 120-to-100 BPM ramp
        lasts about 10.94 seconds, rounding to 11, and exercises text values
        constructed before either serializer runs.
        Checking TSV and typed JSON together distinguishes actual zero from
        unavailable duration and catches preformatted JSON value corruption.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            als_path = root / "whole-number-timeline.als"
            table_path = root / "timeline.tsv"
            json_path = root / "timeline.json"
            als_path.write_text(
                """<Ableton><LiveSet>
                  <MainTrack><DeviceChain><Mixer><AutomationEnvelope>
                    <EnvelopeTarget><PointeeId Value="8" /></EnvelopeTarget>
                    <Automation><Events>
                      <FloatEvent Time="0" Value="120" />
                      <FloatEvent Time="200" Value="120" />
                      <FloatEvent Time="220" Value="100" />
                    </Events></Automation>
                  </AutomationEnvelope></Mixer></DeviceChain></MainTrack>
                  <Locators><Locators>
                    <Locator Id="1"><Time Value="0" /><Name Value="Start" /></Locator>
                    <Locator Id="2"><Time Value="20" /><Name Value="Ten seconds" /></Locator>
                    <Locator Id="3"><Time Value="200" /><Name Value="Hundred seconds" /></Locator>
                  </Locators></Locators>
                  <Tracks><AudioTrack Id="1"><DeviceChain><MainSequencer>
                    <ClipTimeable><ArrangerAutomation><Events>
                      <AudioClip Id="7" Time="0">
                        <Name Value="Ten-second clip" /><CurrentEnd Value="20" />
                      </AudioClip>
                    </Events></ArrangerAutomation></ClipTimeable>
                  </MainSequencer></DeviceChain></AudioTrack></Tracks>
                </LiveSet></Ableton>""",
                encoding="utf-8",
            )
            self.run_cli(
                TIMELINE_SCRIPT, als_path, "--precision=0",
                "--event-types=tempo,tempo_ramp,locator,clip_start,clip_end",
                "--columns=event_type,wall_seconds,absolute_beats,tempo_bpm,value,duration_seconds",
                "--output", table_path, "--json", json_path,
            )
            with table_path.open(newline="", encoding="utf-8") as stream:
                table = {(row["Event Type"], row["Absolute Beats"]): row
                         for row in csv.DictReader(stream, delimiter="\t")}
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            events = {(row["event_type"], row["absolute_beats"]): row
                      for row in payload["events"]}
            expected = {
                ("tempo", "0"): ("0", "120", "120", ""),
                ("tempo", "200"): ("100", "120", "120", ""),
                ("tempo", "220"): ("111", "100", "100", ""),
                ("tempo_ramp", "200"): ("100", "120", "120 -> 100 BPM", "11"),
                ("locator", "0"): ("0", "120", "Start", ""),
                ("locator", "20"): ("10", "120", "Ten seconds", ""),
                ("locator", "200"): ("100", "120", "Hundred seconds", ""),
                ("clip_start", "0"): ("0", "120", "audio", ""),
                ("clip_end", "20"): ("10", "120", "audio", "10"),
            }
            self.assertEqual(set(table), set(expected))
            self.assertEqual(len(events), len(expected))
            for (event_type, beat), (seconds, bpm, value, duration) in expected.items():
                with self.subTest(event_type=event_type, beat=beat):
                    row = table[event_type, beat]
                    self.assertEqual(
                        (row["Wall Seconds"], row["Tempo (BPM)"], row["Value"], row["Duration Seconds"]),
                        (seconds, bpm, value, duration),
                    )
                    event = events[event_type, float(beat)]
                    self.assertEqual(event["wall_seconds"], float(seconds))
                    self.assertEqual(event["tempo_bpm"], float(bpm))
                    self.assertEqual(event["value"], value)
                    self.assertEqual(event["duration_seconds"], float(duration) if duration else None)

    def test_project_manifest_outputs_inventory_tables(self):
        """Retain the canonical project's complete inventory categories and counts.

        The expected file set checks the bundle interface. Counts distinguish repeated
        references from unique samples/assets, while known native/third-party devices
        and preset suffixes ensure category extraction is not merely returning totals.
        Zero existing samples is expected because fixture media are not distributed.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "project_manifest"

            self.run_cli(
                MANIFEST_SCRIPT,
                ALS_PATH,
                "--output-dir",
                output_dir,
            )

            # File presence protects the bundle shape; the semantic assertions below
            # protect whether those files contain the expected parsed project, not empty data.
            expected_files = (
                "project_inventory.md",
                "project_manifest.json",
                "tracks.tsv",
                "clips.tsv",
                "assets.tsv",
                "samples.tsv",
                "devices.tsv",
                "plugins_by_author.tsv",
                "plugins_by_name.tsv",
            )

            for filename in expected_files:
                self.assertTrue((output_dir / filename).exists(), filename)

            manifest = json.loads(
                (output_dir / "project_manifest.json").read_text(encoding="utf-8")
            )
            # Counts have different aggregation levels: clips are occurrences, samples and
            # assets are deduplicated references, and device rows describe track-local usage.
            summary = manifest["summary"]

            self.assertEqual(summary["track_count"], 160)
            self.assertEqual(summary["audio_track_count"], 92)
            self.assertEqual(summary["group_track_count"], 68)
            self.assertEqual(summary["clip_count"], 742)
            self.assertEqual(summary["audio_clip_count"], 742)
            self.assertEqual(summary["unique_sample_count"], 162)
            self.assertEqual(summary["asset_reference_count"], 932)
            self.assertEqual(summary["unique_asset_count"], 181)
            self.assertEqual(summary["sample_asset_count"], 162)
            self.assertEqual(summary["preset_asset_count"], 19)
            self.assertEqual(summary["device_count"], 161)
            self.assertEqual(summary["third_party_plugin_count"], 55)
            self.assertEqual(summary["ableton_native_device_count"], 106)
            self.assertEqual(summary["locator_count"], 66)
            self.assertEqual(summary["tempo_event_count"], 23)
            self.assertEqual(summary["time_signature_event_count"], 1)

            device_names = {device["name"] for device in manifest["devices"]}
            manufacturers = {device["manufacturer"] for device in manifest["devices"]}

            self.assertIn("Ozone 11 Master Rebalance", device_names)
            self.assertIn("Filter EQ3", device_names)
            self.assertIn("iZotope", manufacturers)
            self.assertIn("Ableton", manufacturers)

            asset_types = {asset["asset_type"] for asset in manifest["assets"]}
            preset_paths = {
                asset["path"]
                for asset in manifest["assets"]
                if asset["asset_type"] == "preset"
            }
            self.assertEqual(asset_types, {"sample", "preset"})
            self.assertTrue(
                any(path.endswith("Default.aupreset") for path in preset_paths)
            )
            self.assertTrue(any(path.endswith(".adg") for path in preset_paths))

            markdown = (output_dir / "project_inventory.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("| Midi Track Count | 0 |", markdown)
            self.assertIn("| Existing Sample Count | 0 |", markdown)

    def test_project_health_reports_missing_samples(self):
        """Report expected missing media while allowing a non-failing diagnostic run.

        --fail-on=none changes the process outcome, not the critical health status.
        The fixture's absent audio and preset references, source Creator metadata,
        structured categories, and Markdown report must remain visible in a successful
        export used for inspection or automation.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            markdown_path = temp_path / "health.md"
            json_path = temp_path / "health.json"

            result = self.run_cli(
                HEALTH_SCRIPT,
                ALS_PATH,
                "--fail-on=none",
                "--markdown",
                markdown_path,
                "--json",
                json_path,
            )

            self.assertEqual(result.returncode, 0)
            self.assertTrue(markdown_path.exists())
            self.assertTrue(json_path.exists())

            health = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(health["status"], "critical")
            self.assertEqual(health["summary"]["unique_sample_count"], 162)
            self.assertEqual(health["summary"]["missing_sample_count"], 162)
            self.assertEqual(
                health["metadata"]["ableton"]["creator"],
                "Ableton Live 12.3.6",
            )
            categories = {finding["category"] for finding in health["findings"]}
            self.assertIn("missing_samples", categories)
            self.assertIn("missing_preset_references", categories)
            self.assertIn("external_preset_references", categories)

            markdown = markdown_path.read_text(encoding="utf-8")
            self.assertIn("# Project Health", markdown)
            self.assertIn("missing_samples", markdown)

    def test_semantic_diff_same_file_has_no_changes(self):
        """Make two parses of the same set produce an empty semantic delta.

        Every section must have zero additions/removals, not merely a same status.
        This catches nondeterministic signature content or host-derived
        fields accidentally becoming changes during an otherwise identical comparison.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            markdown_path = temp_path / "semantic_diff.md"
            json_path = temp_path / "semantic_diff.json"

            result = self.run_cli(
                DIFF_SCRIPT,
                ALS_PATH,
                ALS_PATH,
                "--markdown",
                markdown_path,
                "--json",
                json_path,
            )

            self.assertEqual(result.returncode, 0)
            self.assertTrue(markdown_path.exists())
            self.assertTrue(json_path.exists())

            diff = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(diff["status"], "same")
            self.assertEqual(diff["change_count"], 0)
            self.assertEqual(diff["summary_changes"], [])

            for section in diff["sections"]:
                self.assertEqual(section["added_count"], 0, section["name"])
                self.assertEqual(section["removed_count"], 0, section["name"])

    def test_semantic_diff_detects_locator_name_change(self):
        """Represent a one-locator rename as one removal and one addition.

        Only a known XML-escaped locator name is mutated, preserving counts and timing.
        The two-item semantic delta and unchanged summary demonstrate inventory-signature
        comparison rather than raw XML diffing or an unsupported rename classifier.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            changed_path = temp_path / "RYM_2026-03_changed_locator.als"
            json_path = temp_path / "semantic_diff.json"

            self.write_modified_fixture(
                changed_path,
                [
                    (
                        b'<Name Value="DALEXO - Highs &amp; Lows" />',
                        b'<Name Value="DALEXO - Highs &amp; Lows TEST" />',
                    )
                ],
            )

            result = self.run_cli(
                DIFF_SCRIPT,
                ALS_PATH,
                changed_path,
                "--json",
                json_path,
                check=False,
            )

            self.assertEqual(result.returncode, 1)
            self.assertTrue(json_path.exists())

            diff = json.loads(json_path.read_text(encoding="utf-8"))
            sections = {section["name"]: section for section in diff["sections"]}
            locator_section = sections["locators"]

            self.assertEqual(diff["status"], "different")
            # A signature-based diff has no special rename operation. One old locator
            # signature disappears and one new signature appears, hence two changed items.
            self.assertEqual(diff["change_count"], 2)
            self.assertEqual(diff["summary_changes"], [])
            self.assertEqual(locator_section["added_count"], 1)
            self.assertEqual(locator_section["removed_count"], 1)
            self.assertIn(
                "DALEXO - Highs & Lows TEST",
                locator_section["added"][0],
            )
            self.assertIn(
                "DALEXO - Highs & Lows",
                locator_section["removed"][0],
            )

    def test_project_audit_bundle_writes_reused_reports(self):
        """Keep the default audit bundle and its manifest/health handoff contract.

        The fixture is still critical because media are missing, but --fail-on=none
        permits export with status 0. Expected files, counts, embedded health status,
        and reuse metadata protect the bundled interface. No baseline means no semantic
        diff, and full locator/timeline row exports are intentionally absent.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "project_audit"

            self.run_cli(
                AUDIT_SCRIPT,
                ALS_PATH,
                "--fail-on=none",
                "--output-dir",
                output_dir,
                "--json-format=compact",
            )

            expected_files = (
                "project_audit.md",
                "project_audit.json",
                "project_inventory.md",
                "project_manifest.json",
                "project_health.md",
                "project_health.json",
                "tracks.tsv",
                "clips.tsv",
                "assets.tsv",
                "samples.tsv",
                "devices.tsv",
                "plugins_by_author.tsv",
                "plugins_by_name.tsv",
            )

            for filename in expected_files:
                self.assertTrue((output_dir / filename).exists(), filename)

            audit = json.loads(
                (output_dir / "project_audit.json").read_text(encoding="utf-8")
            )
            summary = audit["summary"]

            self.assertEqual(audit["status"], "critical")
            self.assertEqual(audit["exit_code"], 0)
            self.assertEqual(summary["track_count"], 160)
            self.assertEqual(summary["clip_count"], 742)
            self.assertEqual(summary["unique_asset_count"], 181)
            self.assertEqual(summary["unique_sample_count"], 162)
            self.assertEqual(summary["device_count"], 161)
            self.assertEqual(summary["locator_count"], 66)
            self.assertEqual(audit["health"]["status"], "critical")
            self.assertIsNone(audit["semantic_diff"])
            self.assertTrue(
                audit["metadata"]["performance"]["manifest_reused_for_health"]
            )
            self.assertFalse(
                audit["metadata"]["performance"]["full_locator_exports_written"]
            )
            self.assertFalse(
                audit["metadata"]["performance"]["full_timeline_exports_written"]
            )

    def test_project_audit_same_file_diff_has_no_changes(self):
        """Include optional semantic reports and mirror their unchanged status in audit.

        Providing the same file as --before activates the comparison path. Both diff
        files must exist, and the top-level audit summary must agree with their zero
        change count, catching divergence between bundle and standalone diff payloads.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "project_audit"

            self.run_cli(
                AUDIT_SCRIPT,
                ALS_PATH,
                "--before",
                ALS_PATH,
                "--fail-on=none",
                "--output-dir",
                output_dir,
            )

            self.assertTrue((output_dir / "semantic_diff.md").exists())
            self.assertTrue((output_dir / "semantic_diff.json").exists())

            audit = json.loads(
                (output_dir / "project_audit.json").read_text(encoding="utf-8")
            )
            diff = json.loads(
                (output_dir / "semantic_diff.json").read_text(encoding="utf-8")
            )

            self.assertEqual(diff["status"], "same")
            self.assertEqual(diff["change_count"], 0)
            self.assertEqual(audit["semantic_diff"]["status"], "same")
            self.assertEqual(audit["semantic_diff"]["change_count"], 0)

    def test_ableton_live_12_4_x_compatibility_across_all_clis(self):
        """Exercise creator-label smoke compatibility through all six ALS CLI flows.

        Each case rewrites only Creator on the older canonical set and runs locators,
        timeline, manifest, health, same-file diff, and audit. Metadata must propagate
        through the reports, and the identical diff must remain same. These cases do
        not substitute for representative sets actually saved by the named versions.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            # These are metadata substitutions on one canonical serialization. Adding a
            # version string here expands smoke coverage, not native saved-set qualification.
            for creator_version in (
                "Ableton Live 12.4.3",
                "Ableton Live 12.4.5",
                "Ableton Live 12.4.6",
                "Ableton Live 12.4.7",
                "Ableton Live 12.4.17",
            ):
                with self.subTest(creator_version=creator_version):
                    version_slug = creator_version.rsplit(" ", 1)[-1]
                    als_path = temp_path / f"RYM_2026-03_Ableton_{version_slug}.als"
                    self.write_creator_fixture(als_path, creator_version)

                    locators_path = temp_path / f"{version_slug}_locators.tsv"
                    timeline_path = temp_path / f"{version_slug}_timeline.tsv"
                    manifest_dir = temp_path / f"{version_slug}_manifest"
                    health_path = temp_path / f"{version_slug}_health.json"
                    diff_path = temp_path / f"{version_slug}_diff.json"
                    audit_dir = temp_path / f"{version_slug}_audit"

                    self.run_cli(LOCATORS_SCRIPT, als_path, "--output", locators_path)
                    self.run_cli(TIMELINE_SCRIPT, als_path, "--output", timeline_path)
                    self.run_cli(MANIFEST_SCRIPT, als_path, "--output-dir", manifest_dir)
                    self.run_cli(
                        HEALTH_SCRIPT,
                        als_path,
                        "--fail-on=none",
                        "--json",
                        health_path,
                    )
                    self.run_cli(
                        DIFF_SCRIPT,
                        als_path,
                        als_path,
                        "--json",
                        diff_path,
                    )
                    self.run_cli(
                        AUDIT_SCRIPT,
                        als_path,
                        "--fail-on=none",
                        "--output-dir",
                        audit_dir,
                    )

                    manifest = json.loads(
                        (manifest_dir / "project_manifest.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    health = json.loads(health_path.read_text(encoding="utf-8"))
                    audit = json.loads(
                        (audit_dir / "project_audit.json").read_text(encoding="utf-8")
                    )

                    self.assertTrue(locators_path.exists())
                    self.assertTrue(timeline_path.exists())
                    self.assertEqual(
                        manifest["metadata"]["ableton"]["creator"],
                        creator_version,
                    )
                    self.assertEqual(
                        health["metadata"]["ableton"]["creator"],
                        creator_version,
                    )
                    self.assertEqual(
                        audit["metadata"]["ableton"]["creator"],
                        creator_version,
                    )
                    self.assertEqual(
                        json.loads(diff_path.read_text(encoding="utf-8"))["status"],
                        "same",
                    )

    def test_project_health_and_audit_failure_thresholds(self):
        """Separate factual critical status from configurable process failure policy.

        The same missing-media set is run with default thresholds and --fail-on=none.
        JSON status remains critical in every case, while exit_code and subprocess
        status change together. This protects automation without concealing findings.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            health_json = temp_path / "health.json"
            health_pass_json = temp_path / "health_pass.json"
            audit_dir = temp_path / "audit"
            audit_pass_dir = temp_path / "audit_pass"

            health_result = self.run_cli(
                HEALTH_SCRIPT,
                ALS_PATH,
                "--json",
                health_json,
                check=False,
            )
            health_pass_result = self.run_cli(
                HEALTH_SCRIPT,
                ALS_PATH,
                "--fail-on=none",
                "--json",
                health_pass_json,
                check=False,
            )
            audit_result = self.run_cli(
                AUDIT_SCRIPT,
                ALS_PATH,
                "--output-dir",
                audit_dir,
                check=False,
            )
            audit_pass_result = self.run_cli(
                AUDIT_SCRIPT,
                ALS_PATH,
                "--fail-on=none",
                "--output-dir",
                audit_pass_dir,
                check=False,
            )

            self.assertEqual(health_result.returncode, 1)
            self.assertEqual(health_pass_result.returncode, 0)
            self.assertEqual(audit_result.returncode, 1)
            self.assertEqual(audit_pass_result.returncode, 0)

            health = json.loads(health_json.read_text(encoding="utf-8"))
            health_pass = json.loads(health_pass_json.read_text(encoding="utf-8"))
            audit = json.loads(
                (audit_dir / "project_audit.json").read_text(encoding="utf-8")
            )
            audit_pass = json.loads(
                (audit_pass_dir / "project_audit.json").read_text(encoding="utf-8")
            )

            # Policy can suppress process failure without changing factual findings.
            # Assert both fields so a future implementation cannot equate status 0 with healthy.
            self.assertEqual(health["status"], "critical")
            self.assertEqual(health["exit_code"], 1)
            self.assertEqual(health_pass["status"], "critical")
            self.assertEqual(health_pass["exit_code"], 0)
            self.assertEqual(audit["status"], "critical")
            self.assertEqual(audit["exit_code"], 1)
            self.assertEqual(audit_pass["status"], "critical")
            self.assertEqual(audit_pass["exit_code"], 0)

    def test_missing_input_returns_error_exit_code(self):
        """Give every ALS tool a missing input and require a consistent runtime error.

        The nonexistent path is shared across tools, while generated output locations
        stay under the system temporary directory. Status 1 and the standard error
        summary distinguish an input failure from argparse usage errors or tracebacks.
        """
        missing_file = REPO_ROOT / "examples" / "validation" / "missing.als"

        locator_result = self.run_cli(
            LOCATORS_SCRIPT,
            missing_file,
            "--output",
            Path(tempfile.gettempdir()) / "missing-locators.tsv",
            check=False,
        )
        timeline_result = self.run_cli(
            TIMELINE_SCRIPT,
            missing_file,
            "--output",
            Path(tempfile.gettempdir()) / "missing-timeline.tsv",
            check=False,
        )
        manifest_result = self.run_cli(
            MANIFEST_SCRIPT,
            missing_file,
            "--output-dir",
            Path(tempfile.gettempdir()) / "missing-project-manifest",
            check=False,
        )
        health_result = self.run_cli(
            HEALTH_SCRIPT,
            missing_file,
            check=False,
        )
        diff_result = self.run_cli(
            DIFF_SCRIPT,
            missing_file,
            ALS_PATH,
            check=False,
        )
        audit_result = self.run_cli(
            AUDIT_SCRIPT,
            missing_file,
            "--output-dir",
            Path(tempfile.gettempdir()) / "missing-project-audit",
            check=False,
        )

        self.assertEqual(locator_result.returncode, 1)
        self.assertIn("status     error", locator_result.stderr)
        self.assertEqual(timeline_result.returncode, 1)
        self.assertIn("status     error", timeline_result.stderr)
        self.assertEqual(manifest_result.returncode, 1)
        self.assertIn("status     error", manifest_result.stderr)
        self.assertEqual(health_result.returncode, 1)
        self.assertIn("status     error", health_result.stderr)
        self.assertEqual(diff_result.returncode, 1)
        self.assertIn("status     error", diff_result.stderr)
        self.assertEqual(audit_result.returncode, 1)
        self.assertIn("status     error", audit_result.stderr)

    def test_cue_audio_without_cue_returns_argument_error(self):
        """Reject a rendered-audio filename when no CUE output has been requested.

        This is an option dependency checked before extraction. Status 2 and the named
        requirement message protect a clear usage error instead of silently ignoring
        the filename or attempting to read the set.
        """
        result = self.run_cli(
            LOCATORS_SCRIPT,
            ALS_PATH,
            "--cue-audio=RYM_2026-03.wav",
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("--cue-audio requires --cue", result.stderr)

    def test_midi_timing_map_without_midi_returns_argument_error(self):
        """Reject MIDI timing metadata when no MIDI destination is selected.

        The CLI must report the dependent --midi requirement with status 2. This avoids
        accepting a flag that cannot produce any output and keeps usage failures
        separate from input-file errors.
        """
        result = self.run_cli(
            LOCATORS_SCRIPT,
            ALS_PATH,
            "--midi-timing-map",
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("--midi-timing-map requires --midi", result.stderr)


if __name__ == "__main__":
    unittest.main()
