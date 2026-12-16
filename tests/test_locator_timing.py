"""Verify locator intervals and single-pass manifest timing on small Live sets."""

import csv
import gzip
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
import extract_locators as locators  # noqa: E402
import extract_project_manifest as manifest  # noqa: E402


TIMING_XML = """<Ableton><LiveSet>
  <Tracks><AudioTrack Id="1"><Name><UserName Value="Audio" /></Name>
    <AutomationEnvelope><EnvelopeTarget><PointeeId Value="999" /></EnvelopeTarget>
      <Automation><Events><FloatEvent Time="bad" Value="bad" /></Events></Automation>
    </AutomationEnvelope>
  </AudioTrack></Tracks>
  <MainTrack><DeviceChain><Mixer><TimeSignature><Manual Value="201" /></TimeSignature>
    <AutomationEnvelope>
      <Automation><Events><FloatEvent Time="-8" Value="120" />
        <FloatEvent Time="0" Value="120" /><FloatEvent Time="16" Value="60" />
        <FloatEvent Time="16" Value="60" />
      </Events></Automation>
      <EnvelopeTarget><PointeeId Value="8" /></EnvelopeTarget>
    </AutomationEnvelope>
    <AutomationEnvelope><EnvelopeTarget><PointeeId Value="10" /></EnvelopeTarget>
      <Automation><Events><EnumEvent Time="-8" Value="201" />
        <EnumEvent Time="8" Value="202" /></Events></Automation>
    </AutomationEnvelope>
  </Mixer></DeviceChain></MainTrack>
  <Locators><Locators>
    <Locator Id="3"><Time Value="16" /><Name Value="(G) Last" /></Locator>
    <Locator Id="1"><Time Value="0" /><Name Value="(C) First" /></Locator>
    <Locator Id="2"><Time Value="8" /><Name Value="(D) Middle" /></Locator>
  </Locators></Locators>
</LiveSet></Ableton>"""


class LocatorTimingTests(unittest.TestCase):
    """Check intervals against analytic ramp timings and preserve inventory counts."""

    def setUp(self):
        """Create a temporary directory for XML and CLI output files."""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write_set(self, xml=TIMING_XML, compressed=False):
        """Write a minimal Live-like set as plain XML or gzip."""
        path = self.root / "timing.als"
        data = xml.encode("utf-8")
        path.write_bytes(gzip.compress(data) if compressed else data)
        return path

    def test_durations_integrate_ramps_and_ignore_timestamp_offsets(self):
        path = self.write_set()
        first_interval = 16 * math.log(4 / 3)
        last_interval = 16 * math.log(2) - first_interval
        for offset in (-100, 0, 27):
            with self.subTest(offset=offset):
                rows = locators.extract_locator_rows(path, add_offset=offset, strip_keys=True)
                self.assertEqual([row.name for row in rows], ["First", "Middle", "Last"])
                self.assertAlmostEqual(rows[0].duration_seconds, first_interval)
                self.assertAlmostEqual(rows[1].duration_seconds, last_interval)
                self.assertAlmostEqual(rows[2].since_previous_seconds, last_interval)
                self.assertEqual(rows[0].next_locator, "Middle")
                self.assertEqual(rows[1].next_locator, "Last")
                self.assertIsNone(rows[0].since_previous_seconds)
                self.assertIsNone(rows[-1].duration_seconds)
                self.assertIsNone(rows[-1].next_locator)

    def test_duplicate_and_preroll_locators_keep_stable_chronological_intervals(self):
        xml = TIMING_XML.replace(
            '<Locator Id="1">',
            '<Locator Id="0"><Time Value="-4" /><Name Value="Pre-roll" /></Locator>'
            '<Locator Id="4"><Time Value="0" /><Name Value="Same beat" /></Locator>'
            '<Locator Id="1">',
        )
        rows = locators.extract_locator_rows(self.write_set(xml))
        self.assertEqual([row.locator_id for row in rows], ["0", "4", "1", "2", "3"])
        self.assertAlmostEqual(rows[0].duration_seconds, 2.0)
        self.assertEqual(rows[1].duration_seconds, 0.0)
        self.assertEqual(rows[2].since_previous_seconds, 0.0)

    def test_empty_and_single_locator_sets_do_not_invent_intervals(self):
        for content, count in (("", 0), ('<Locator><Time Value="0" /></Locator>', 1)):
            with self.subTest(count=count):
                rows = locators.extract_locator_rows(self.write_set(f"<Ableton>{content}</Ableton>"))
                self.assertEqual(len(rows), count)
                for row in rows:
                    self.assertIsNone(row.duration_seconds)
                    self.assertIsNone(row.since_previous_seconds)
                    self.assertIsNone(row.next_locator)

    def test_cli_duration_columns_use_null_json_and_blank_table_endpoints(self):
        path = self.write_set(compressed=True)
        table = self.root / "locators.tsv"
        output = self.root / "locators.json"
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "src/extract_locators.py"), str(path),
             "--include-duration-seconds", "--include-next-locator",
             "--include-since-previous-seconds", "--output", str(table), "--json", str(output)],
            capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(output.read_text())
        self.assertEqual(payload["locators"][0]["duration_seconds"], 4.603)
        self.assertEqual(payload["locators"][0]["next_locator"], "(D) Middle")
        self.assertIsNone(payload["locators"][-1]["duration_seconds"])
        with table.open(newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual(rows[-1]["Duration (Seconds)"], "")
        self.assertEqual(rows[-1]["Next Locator"], "")
        self.assertEqual(rows[0]["Since Previous (Seconds)"], "")

    def test_manifest_reads_plain_and_gzip_sets_once_and_counts_raw_events(self):
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                path = self.write_set(compressed=compressed)
                original_open = Path.open
                with patch.object(Path, "open", autospec=True, side_effect=original_open) as opened:
                    result = manifest.parse_project_manifest(path)
                self.assertEqual(sum(call.args[0] == path for call in opened.call_args_list), 1)
                self.assertEqual(result.locator_count, 3)
                self.assertEqual(result.tempo_event_count, 4)
                self.assertEqual(result.time_signature_event_count, 2)
                self.assertEqual(len(result.tracks), 1)

    def test_invalid_timing_keeps_inventory_and_existing_zero_count_fallback(self):
        for xml in (
            TIMING_XML.replace('Time="16" Value="60"', 'Time="16" Value="0"'),
            TIMING_XML.replace('<Time Value="16"', '<Time Value="bad"'),
        ):
            result = manifest.parse_project_manifest(self.write_set(xml))
            self.assertEqual(len(result.tracks), 1)
            self.assertEqual((result.locator_count, result.tempo_event_count,
                              result.time_signature_event_count), (0, 0, 0))
