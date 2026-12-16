"""Protect locator interval semantics and shared single-pass timing collection.

These small synthetic sets complement the large CLI fixtures in
``test_cli_validation.py``. Their tempos and locator positions permit independent
analytic answers, making it possible to distinguish correct ramp integration
from a parser that merely agrees with a regenerated golden file.

The tests exercise both library and subprocess entry points. They also protect
``extract_project_manifest.parse_project_manifest``: reusing the locator
collector must preserve raw counts while removing a second ALS read. The XML
below is maintained input data, so its unusual ordering and invalid unrelated
values are intentional and should not be tidied away.
"""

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


# Tests import production modules directly from src, matching their bare sibling
# imports when run as standalone scripts. The subprocess check below still runs
# the real locator CLI, so command-line wiring is covered independently.
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
import extract_locators as locators  # noqa: E402
import extract_project_manifest as manifest  # noqa: E402


# Fixture details carry separate regression signals:
# - Target 999 contains malformed numbers that must be ignored as unrelated
#   automation; validating every FloatEvent would reject an otherwise usable set.
# - Tempo events precede their target ID, requiring buffering until envelope end.
# - The -8 initialization point and repeated beat-16 endpoint remain in raw counts
#   (four events), while normalization collapses them for conversion lookups.
# - BPM falls linearly from 120 at beat zero to 60 at beat sixteen. The midpoint
#   integral is logarithmic, so a constant-tempo or averaged-time shortcut fails.
# - Two raw meter events and a manual fallback distinguish meter counting from
#   lookup normalization. Meter changes affect position labels, not elapsed time.
# - Locator source order is Last, First, Middle; chronological sorting must occur
#   before neighboring labels and durations are assigned.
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
    """Exercise intervals, unknown endpoints, and manifest timing read reuse.

    Each method creates isolated files. Assertions intentionally check numerical
    meaning or source identities rather than implementation-specific collector
    fields, except for the single-read invariant that protects the optimization.
    """

    def setUp(self):
        """Allocate isolated files and register cleanup even if a test assertion fails.

        No source media, real Live installation, or user database is needed. Temporary
        exports therefore cannot overwrite checked-in fixtures or the user's projects.
        """
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write_set(self, xml=TIMING_XML, compressed=False):
        """Replace the test input with plain XML bytes or their gzip representation.

        The same .als suffix is used for both forms so the reader must inspect magic
        bytes rather than choosing decompression from the extension. ``xml`` remains
        caller-supplied fixture data; this helper adds no semantic corrections.
        """
        path = self.root / "timing.als"
        data = xml.encode("utf-8")
        path.write_bytes(gzip.compress(data) if compressed else data)
        return path

    def test_durations_integrate_ramps_and_ignore_timestamp_offsets(self):
        """Protect ramp integration, sorted adjacency, label cleanup, and offset independence.

        The expected logarithms are computed directly from the fixture's linear BPM
        ramp rather than calling the production converter. Negative and positive export
        offsets must leave intervals unchanged, even when visible timestamps would clamp
        at zero. Missing first/last neighbors must remain unknown instead of becoming
        invented zero durations or a guessed rendered ending.
        """
        path = self.write_set()
        # For BPM(b) = 120 - 3.75b, integrating 60/BPM gives
        # 16*log(120/BPM). At beat eight BPM is 90; at beat sixteen it is 60.
        first_interval = 16 * math.log(4 / 3)
        last_interval = 16 * math.log(2) - first_interval
        for offset in (-100, 0, 27):
            with self.subTest(offset=offset):
                rows = locators.extract_locator_rows(path, add_offset=offset, strip_keys=True)
                # Check ordering before adjacency. Correct numeric intervals attached to
                # the wrong source row would still be a regression for downstream tracklists.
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
        """Protect negative source positions and stable ordering of coincident locators.

        The inserted pre-roll point is four quarter notes before zero, lasting two
        seconds at the initial 120 BPM. Two locators at beat zero have a genuine known
        zero interval; they must retain source identity order rather than being dropped
        as duplicate events or treated as missing neighbors.
        """
        xml = TIMING_XML.replace(
            '<Locator Id="1">',
            '<Locator Id="0"><Time Value="-4" /><Name Value="Pre-roll" /></Locator>'
            '<Locator Id="4"><Time Value="0" /><Name Value="Same beat" /></Locator>'
            '<Locator Id="1">',
        )
        rows = locators.extract_locator_rows(self.write_set(xml))
        # Identity order distinguishes stable sorting from deduplication or an
        # arbitrary tie-break. Labels alone would make that guarantee less explicit.
        self.assertEqual([row.locator_id for row in rows], ["0", "4", "1", "2", "3"])
        self.assertAlmostEqual(rows[0].duration_seconds, 2.0)
        self.assertEqual(rows[1].duration_seconds, 0.0)
        self.assertEqual(rows[2].since_previous_seconds, 0.0)

    def test_empty_and_single_locator_sets_do_not_invent_intervals(self):
        """Protect degenerate sets where no neighboring locator exists.

        An empty extraction must return no rows. A lone row has neither a previous
        interval nor a next label/duration, even though the timing layer supplies valid
        default tempo and meter maps. These are missing values, not measured zeros.
        """
        for content, count in (("", 0), ('<Locator><Time Value="0" /></Locator>', 1)):
            with self.subTest(count=count):
                rows = locators.extract_locator_rows(self.write_set(f"<Ableton>{content}</Ableton>"))
                self.assertEqual(len(rows), count)
                for row in rows:
                    self.assertIsNone(row.duration_seconds)
                    self.assertIsNone(row.since_previous_seconds)
                    self.assertIsNone(row.next_locator)

    def test_cli_duration_columns_use_null_json_and_blank_table_endpoints(self):
        """Protect CLI include-flag wiring and format-specific missing-value serialization.

        The gzip input reaches the real command-line script in a separate interpreter.
        The first duration must round to 4.603 seconds, and next labels retain key
        prefixes because --strip-keys was not selected. A final JSON null and blank TSV
        cells must survive writing and parsing without turning into literal text None
        or misleading numeric zeroes.
        """
        path = self.write_set(compressed=True)
        table = self.root / "locators.tsv"
        output = self.root / "locators.json"
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "src/extract_locators.py"), str(path),
             "--include-duration-seconds", "--include-next-locator",
             "--include-since-previous-seconds", "--output", str(table), "--json", str(output)],
            capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        # A zero exit code alone does not prove flags reached the serializers;
        # inspect real JSON types and named TSV cells after the subprocess succeeds.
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
        """Protect the single-input-read optimization without weakening raw count semantics.

        Wrapping Path.open preserves real reads while counting calls for this input.
        Both compression forms must open it once. Expected counts deliberately retain
        pre-zero and duplicate tempo events that export normalization removes; counting
        normalized timing data would report fewer than four tempo events. The surviving
        track confirms timing collection did not consume or clear inventory subtrees.
        """
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                path = self.write_set(compressed=compressed)
                original_open = Path.open
                # Delegate to the genuine method rather than returning fabricated data.
                # Only opens of this ALS count; unrelated file metadata checks may evolve.
                with patch.object(Path, "open", autospec=True, side_effect=original_open) as opened:
                    result = manifest.parse_project_manifest(path)
                self.assertEqual(sum(call.args[0] == path for call in opened.call_args_list), 1)
                self.assertEqual(result.locator_count, 3)
                self.assertEqual(result.tempo_event_count, 4)
                self.assertEqual(result.time_signature_event_count, 2)
                self.assertEqual(len(result.tracks), 1)

    def test_invalid_timing_keeps_inventory_and_existing_zero_count_fallback(self):
        """Protect usable inventory output when relevant timing data cannot be decoded.

        One mutation makes an actual tempo endpoint nonpositive; the other makes a
        locator beat nonnumeric. These are relevant timing failures, unlike target 999's
        ignored malformed automation. Both must zero all timing counts together while
        retaining the successfully parsed audio track, preserving the existing fallback
        contract used by health and audit reports.
        """
        for xml in (
            TIMING_XML.replace('Time="16" Value="60"', 'Time="16" Value="0"'),
            TIMING_XML.replace('<Time Value="16"', '<Time Value="bad"'),
        ):
            result = manifest.parse_project_manifest(self.write_set(xml))
            # The fallback is scoped to timing summaries. Losing the otherwise
            # usable track would turn a reportable timing issue into inventory loss.
            self.assertEqual(len(result.tracks), 1)
            self.assertEqual((result.locator_count, result.tempo_event_count,
                              result.time_signature_event_count), (0, 0, 0))
