"""
Focused unit tests for helper branches behind the public CLI workflows.

These tests complement test_cli_validation.py's real-ALS subprocess runs.
They build small records or binary/XML fragments so a failure identifies a
specific helper contract, fallback, or I/O error boundary. The tests import
production modules from src directly; they do not launch or control Live.

Read the classes in pipeline order: shared CLI/value helpers, raw timeline
and serializers, locator exports, manifest/health records, then semantic
diff and audit composition. Fixtures intentionally include incomplete,
contradictory, or unavailable data that normal happy-path sets may not expose.
Patches are scoped with context managers so altered filesystem/CLI behavior
cannot leak into later tests. The broad I/O matrix at the end verifies the
public exception types without requiring real permission changes.
"""

import argparse
import gzip
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
# Production scripts import sibling modules by their script-level names.
# Prepending src reproduces that import layout without packaging or installing
# the toolkit. Keep the noqa directives below: imports follow this path setup.
sys.path.insert(0, str(SRC_DIR))

import audit_project  # noqa: E402
import check_project_health  # noqa: E402
import diff_als_semantic  # noqa: E402
import extract_locators  # noqa: E402
import extract_project_manifest  # noqa: E402
import extract_timeline  # noqa: E402


class TtyStream(io.StringIO):
    """
    String stream that behaves like an interactive terminal.

    StringIO normally has no terminal capabilities, which would bypass
    color branches. This in-memory stream supplies only the capability being
    tested; it does not need an actual terminal, shell, or system color setting.
    """

    def isatty(self):
        """Report terminal support for color-helper tests."""
        return True


class HelperCoverageTests(unittest.TestCase):
    """
    Exercise small helper branches that are awkward through CLI fixtures.

    The six session-file CLIs carry similar report and argument helpers.
    Testing their common expectations side by side prevents drift in exit
    codes, path handling, and numeric fallback behavior without assuming
    that their underlying record types or formatting are interchangeable.
    """

    def test_color_helpers_emit_ansi_for_tty_streams(self):
        """
        Protect terminal color output across every session-file CLI.

        Force a TTY-capable stream and clear NO_COLOR only inside a restored
        patch scope. Checking bold, foreground, and reset codes distinguishes
        complete color wrapping from a partial escape sequence; the report
        assertion also exercises the helper through its normal caller.
        """
        modules = (
            audit_project,
            check_project_health,
            diff_als_semantic,
            extract_locators,
            extract_project_manifest,
            extract_timeline,
        )

        with patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
            os.environ.pop("NO_COLOR", None)

            for module in modules:
                stream = TtyStream()
                colored = module.colorize(
                    "done",
                    module.FG_GREEN,
                    stream=stream,
                    bold=True,
                )
                self.assertIn(module.ANSI_BOLD, colored)
                self.assertIn(module.FG_GREEN, colored)
                self.assertIn(module.ANSI_RESET, colored)

                module.print_report(
                    "complete",
                    [("count", 1)],
                    stream=stream,
                    status_color=module.FG_GREEN,
                )
                self.assertIn("complete", stream.getvalue())

    def test_argument_parser_error_paths(self):
        """
        Keep invalid options on the conventional usage-error exit path.

        Each argv vector violates one numeric range, choice, or incompatible
        option contract before any ALS read is needed. Patching sys.argv and
        stderr isolates parser behavior. Exit code 2 plus a specific diagnostic
        separates intentional validation from an arbitrary runtime exception.
        """
        # Each tuple carries one intentionally invalid request and its diagnostic
        # oracle. Do not replace these with arbitrary invalid strings: range guards,
        # argparse choices, and incompatible options exercise different exits.
        parser_cases = (
            (
                extract_locators,
                ["extract_locators.py", "song.als", "--precision=-1"],
                "--precision must be 0 or greater",
            ),
            (
                extract_locators,
                ["extract_locators.py", "song.als", "--track-number-offset=-2"],
                "--track-number-offset only accepts -1 or greater",
            ),
            (
                extract_locators,
                [
                    "extract_locators.py",
                    "song.als",
                    "--no-heading-row",
                    "--time-header=Time",
                ],
                "--no-heading-row cannot be combined",
            ),
            (
                extract_timeline,
                ["extract_timeline.py", "song.als", "--precision=-1"],
                "--precision must be 0 or greater",
            ),
            (
                extract_timeline,
                ["extract_timeline.py", "song.als", "--sample-rate=0"],
                "--sample-rate must be greater than 0",
            ),
            (
                extract_timeline,
                ["extract_timeline.py", "song.als", "--end-beat=-1"],
                "--end-beat must be 0 or greater",
            ),
            (
                extract_project_manifest,
                ["extract_project_manifest.py", "song.als", "--json-format=wide"],
                "invalid choice",
            ),
            (
                check_project_health,
                ["check_project_health.py", "song.als", "--fail-on=bad"],
                "invalid choice",
            ),
            (
                diff_als_semantic,
                ["diff_als_semantic.py", "a.als", "b.als", "--json-format=bad"],
                "invalid choice",
            ),
            (
                audit_project,
                ["audit_project.py", "song.als", "--fail-on=bad"],
                "invalid choice",
            ),
        )

        for module, argv, message in parser_cases:
            with self.subTest(module=module.SCRIPT_NAME, argv=argv):
                with patch.object(sys, "argv", argv), patch(
                    "sys.stderr",
                    new_callable=io.StringIO,
                ) as stderr:
                    with self.assertRaises(SystemExit) as caught:
                        module.parse_args()

                self.assertEqual(caught.exception.code, 2)
                self.assertIn(message, stderr.getvalue())

    def test_shared_path_and_value_helpers(self):
        """
        Preserve default output naming and tolerant display conversions.

        Absolute and relative paths must keep their distinct resolution rules.
        Missing/blank values, multiline labels, and device-tag spelling cover
        fallbacks that affect human reports rather than timing math. The tiny
        ElementTree fragment verifies that a missing direct child returns the
        requested fallback instead of borrowing an unrelated descendant.
        """
        absolute_path = Path(tempfile.gettempdir()) / "song.als"

        self.assertEqual(extract_locators.user_path(absolute_path), absolute_path)
        self.assertEqual(
            extract_locators.user_path("relative.als"),
            Path.cwd() / "relative.als",
        )
        self.assertTrue(
            str(extract_locators.default_output_path(Path("song.als"))).endswith(
                "song.als.txt"
            )
        )
        self.assertEqual(extract_timeline.user_path(absolute_path), absolute_path)
        self.assertEqual(
            extract_timeline.user_path("relative.als"),
            Path.cwd() / "relative.als",
        )
        self.assertTrue(
            str(extract_timeline.default_output_path(Path("song.als"))).endswith(
                "song.als.timeline.tsv"
            )
        )
        self.assertTrue(
            str(extract_project_manifest.default_output_dir(Path("song.als"))).endswith(
                "song.als.project-manifest"
            )
        )
        self.assertTrue(
            str(audit_project.default_output_dir(Path("song.als"))).endswith(
                "song.als.project-audit"
            )
        )

        self.assertEqual(extract_locators.strip_key_prefix("(D#) Artist"), "Artist")
        self.assertEqual(extract_project_manifest.bool_text(None), "")
        self.assertEqual(extract_project_manifest.safe_text(None), "")
        self.assertEqual(extract_project_manifest.safe_text("a\nb"), "a b")
        self.assertEqual(extract_project_manifest.display_device_type(""), "")
        self.assertEqual(
            extract_project_manifest.display_device_type("AutoFilterEQ"),
            "Auto Filter EQ",
        )

        element = ET.fromstring("<Root><Child Value='yes' /></Root>")
        self.assertEqual(
            extract_project_manifest.direct_child_value(element, "Missing", "fallback"),
            "fallback",
        )

    def test_numeric_and_time_helpers_cover_error_branches(self):
        """
        Distinguish absent metadata, corrupt values, and display boundaries.

        Absent numeric attributes use defaults, but malformed present text must
        raise a tool-specific error. Reversed beat bounds, rounded clock carries,
        unknown scales, missing sample grids, and mixed bit depths exercise the
        fallback branches whose visible results can otherwise look plausible
        while conveying the wrong evidence or units.
        """
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.require_positive_bpm(0, "tempo")
        self.assertEqual(extract_locators.float_value(None, 1.5, "value"), 1.5)
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.float_value("bad", 1.5, "value")
        self.assertEqual(extract_locators.int_value(None, 7, "value"), 7)
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.int_value("bad", 7, "value")
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.decode_time_signature_value(999)
        self.assertEqual(extract_locators.seconds_for_segment(2, 120, 1, 130), 0.0)

        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.require_positive_bpm(0, "tempo")
        self.assertEqual(extract_timeline.float_value(None, 1.5, "value"), 1.5)
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.float_value("bad", 1.5, "value")
        self.assertEqual(extract_timeline.int_value(None, 7, "value"), 7)
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.int_value("bad", 7, "value")
        self.assertTrue(extract_timeline.bool_value(None, True))
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.decode_time_signature_value(999)
        self.assertEqual(extract_timeline.seconds_for_segment(2, 120, 1, 130), 0.0)
        self.assertEqual(extract_timeline.format_wall_time(9.6, 0), "00:00:10")
        self.assertEqual(extract_timeline.format_wall_time(3599.9999, 3), "01:00:00.000")
        self.assertEqual(
            extract_timeline.scale_label(extract_timeline.ScaleInfo(None, None, None)),
            "",
        )
        self.assertEqual(
            extract_timeline.scale_label(extract_timeline.ScaleInfo(None, 99, False)),
            "unknown root scale_id=99 (scale mode off)",
        )
        self.assertEqual(
            extract_timeline.scale_label(extract_timeline.ScaleInfo(3, None, None)),
            "D# unknown scale",
        )
        self.assertEqual(extract_timeline.sample_index_at_seconds(-1, None), None)
        self.assertEqual(extract_timeline.sample_index_at_seconds(-1, 48_000), 0)
        self.assertEqual(extract_timeline.bit_depth_source(()), "not_detected")
        self.assertEqual(extract_timeline.bit_depth_source((24,)), "audio_file")
        self.assertEqual(
            extract_timeline.bit_depth_source((16, 24)),
            "mixed_audio_files",
        )

    def test_decimal_formatters_preserve_integer_zeroes_at_zero_precision(self):
        """Preserve significant integer zeroes in both numeric formatting helpers.

        Whole-number precision has no fractional padding to trim. These cases
        cover zero becoming an empty cell, positive/negative multiples of ten,
        rounding into a trailing zero, and Python's existing ties-to-even rule.
        Fractional cases separately protect compact formatting and positive-zero
        normalization, which should behave the same at nonzero precision.
        """
        for formatter, precision_name in (
            (extract_timeline.format_decimal, "precision"),
            (extract_locators.format_decimal, "decimal_places"),
        ):
            for value, expected in (
                (0, "0"), (-0.0, "0"), (-0.4, "0"),
                (10, "10"), (120, "120"), (1000, "1000"),
                (-120, "-120"), (119.6, "120"), (-119.6, "-120"),
                (9.6, "10"), (10.5, "10"),
            ):
                with self.subTest(tool=formatter.__module__, value=value, precision=0):
                    self.assertEqual(formatter(value, **{precision_name: 0}), expected)

            for value, expected in ((120, "120"), (120.125, "120.125"), (-0.0004, "0")):
                with self.subTest(tool=formatter.__module__, value=value, precision=3):
                    self.assertEqual(formatter(value, **{precision_name: 3}), expected)

        # Unknown timeline metadata must remain a blank cell, distinct from
        # a real zero. The locator helper does not accept unavailable values.
        self.assertEqual(extract_timeline.format_decimal(None, precision=0), "")


class TimelineCoverageTests(unittest.TestCase):
    """
    Cover timeline branches that do not need a large ALS fixture.

    Synthetic raw records separate event construction from XML parsing.
    Small file-backed fixtures separately cover parsing/media enrichment,
    so a serializer or event-family regression does not require inspecting
    hundreds of unrelated nodes from the canonical full-set fixture.
    """

    def timeline_raw_data(self):
        """
        Return synthetic raw timeline data with every event family represented.

        Tempo first ramps and then stays flat, and the meter changes after
        six quarter notes. Clips cover known/unknown endpoints, unknown scale
        IDs, disabled scale mode, and conflicting media rates/bit depths. Those
        contrasts make metadata provenance and optional-row assertions meaningful
        without implying that any source media actually exists at the paths.
        """
        # The first two tempo points form a ramp; the next pair is flat.
        # Different source rates make automatic global sample-grid selection ambiguous,
        # while an explicit user rate can still make every event's sample index usable.
        return extract_timeline.TimelineRawData(
            tempo_events=(
                extract_timeline.TempoEvent(0.0, 100.0),
                extract_timeline.TempoEvent(4.0, 140.0),
                extract_timeline.TempoEvent(8.0, 140.0),
            ),
            time_signature_events=(
                extract_timeline.TimeSignatureEvent(0.0, 3, 4),
                extract_timeline.TimeSignatureEvent(6.0, 4, 4),
            ),
            manual_time_signature_value=None,
            locators=(extract_timeline.LocatorSource("12", 2.0, "Marker"),),
            clips=(
                extract_timeline.ClipSource(
                    clip_id="101",
                    clip_type="audio",
                    name="Clip One",
                    start_beat=1.0,
                    end_beat=5.0,
                    scale=extract_timeline.ScaleInfo(1, 99, False),
                    sample_rate=44_100,
                    bit_depth=24,
                    default_duration_samples=176_400,
                    path="/outside/sample.wav",
                ),
                extract_timeline.ClipSource(
                    clip_id="102",
                    clip_type="midi",
                    name="Clip Two",
                    start_beat=9.0,
                    end_beat=None,
                    scale=extract_timeline.ScaleInfo(None, None, None),
                    sample_rate=48_000,
                    bit_depth=16,
                    relative_path="Samples/two.wav",
                ),
                extract_timeline.ClipSource(
                    clip_id="103",
                    clip_type="audio",
                    name="No Start",
                    start_beat=None,
                    end_beat=None,
                    scale=extract_timeline.ScaleInfo(2, 0, True),
                ),
            ),
            session_scale=extract_timeline.ScaleInfo(0, 0, True),
            creator="Ableton Live Test",
            major_version="5",
            minor_version="12.4_500",
        )

    def test_extract_timeline_builds_all_event_families(self):
        """
        Protect event construction independently of serialized XML details.

        Substitute the deliberately mixed raw fixture, request every event
        family and a beat grid, and supply a target sample rate. Family presence
        checks catch dropped builder calls. Metadata assertions prove that the
        user-selected grid rate coexists with conflicting detected source rates
        and bit depths instead of erasing their provenance.
        """
        raw_data = self.timeline_raw_data()

        with patch.object(extract_timeline, "parse_als_timeline_data", return_value=raw_data):
            events, metadata = extract_timeline.extract_timeline(
                Path("song.als"),
                grid="beats",
                event_types=extract_timeline.ALL_EVENT_TYPES,
                columns=extract_timeline.ALL_COLUMNS,
                end_beat_override=8.0,
                sample_rate_override=48_000,
                precision=3,
            )

        event_types = {event.event_type for event in events}

        self.assertIn("tempo_ramp", event_types)
        self.assertIn("time_signature", event_types)
        self.assertIn("key", event_types)
        self.assertIn("locator", event_types)
        self.assertIn("clip_start", event_types)
        self.assertIn("clip_end", event_types)
        self.assertIn("bar", event_types)
        self.assertIn("beat", event_types)
        self.assertIn("song_end", event_types)
        self.assertEqual(metadata.sample_rate, 48_000)
        self.assertEqual(metadata.sample_rate_source, "user")
        self.assertEqual(metadata.detected_sample_rates, (44100, 48000))
        self.assertEqual(metadata.detected_bit_depths, (16, 24))
        self.assertEqual(metadata.bit_depth_source, "mixed_audio_files")

    def test_timeline_serializers_cover_all_columns(self):
        """
        Keep the selected-column schema usable in both TSV and JSON.

        The populated clip-end event supplies every optional field; the loop
        therefore exercises actual serializer cases rather than only blank
        fallbacks. A later None duration checks JSON null explicitly. Temporary
        exports cover header omission and compact JSON, while the integer-ID
        assertion protects JSON's intentional numeric coercion of digit IDs.
        """
        event = extract_timeline.TimelineEvent(
            event_type="clip_end",
            beat=2.5,
            seconds=3.25,
            sample_index=156_000,
            song_position="1.3.3",
            bar_number=1,
            displayed_beat=3,
            sixteenth=3,
            tempo_bpm=128.0,
            time_signature="4/4",
            key="C Major",
            name="Clip",
            value="audio",
            event_id="42",
            source="audio_clip",
            source_path="Samples/clip.wav",
            sample_rate=48_000,
            bit_depth=24,
            duration_seconds=1.25,
            details={"clip_id": "42"},
        )
        metadata = extract_timeline.TimelineMetadata(
            sample_rate=48_000,
            sample_rate_source="user",
            detected_sample_rates=(44_100, 48_000),
            detected_bit_depths=(16, 24),
            bit_depth_source="mixed_audio_files",
            end_beat=8.0,
            end_seconds=4.0,
            grid="beats",
            event_types=("clip_end",),
            ableton_creator="Ableton Live Test",
            ableton_major_version="5",
            ableton_minor_version="12.4_500",
        )

        for column in extract_timeline.ALL_COLUMNS:
            self.assertIsNotNone(extract_timeline.tsv_value(event, column, 3))
            self.assertIsNotNone(extract_timeline.json_value(event, column, 3))

        # A populated row proves every named serializer branch works; now make
        # one field unavailable to verify that JSON represents unknown duration as
        # null instead of a fabricated zero or empty numeric string.
        event.duration_seconds = None
        self.assertIsNone(extract_timeline.json_value(event, "duration_seconds", 3))
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.tsv_value(event, "unknown", 3)
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.json_value(event, "unknown", 3)

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            tsv_path = temp_path / "timeline.tsv"
            json_path = temp_path / "timeline.json"

            extract_timeline.write_tsv(
                [event],
                tsv_path,
                ("event_type", "details"),
                3,
                include_heading_row=False,
            )
            extract_timeline.write_json_export(
                [event],
                metadata,
                json_path,
                Path("song.als"),
                extract_timeline.ALL_COLUMNS,
                3,
                json_format="compact",
            )

            self.assertIn("clip_end", tsv_path.read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(json_path.read_text(encoding="utf-8"))["events"][0][
                    "event_id"
                ],
                42,
            )

    def test_timeline_list_parsers_and_parse_options(self):
        """
        Protect selection precedence, normalization, and lightweight parsing.

        Default expansion, aliases, repeated names, and empty tokens must keep
        stable ordered selections; entirely invalid/empty requests must fail.
        The explicit end/rate overrides remove reasons to collect clips for a
        tempo-only export. Repeated timing positions prove last-source-event
        wins, while mixed rates remain ambiguous without a user override.
        """
        self.assertEqual(
            extract_timeline.parse_column_list("default,time,seconds,,"),
            extract_timeline.DEFAULT_COLUMNS,
        )
        self.assertEqual(
            extract_timeline.parse_event_type_list("default,tempo-ramp,,"),
            extract_timeline.DEFAULT_EVENT_TYPES,
        )

        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.parse_column_list(",,")
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.parse_column_list("bad")
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.parse_event_type_list(",,")
        with self.assertRaises(extract_timeline.TimelineToolError):
            extract_timeline.parse_event_type_list("bad")

        # Supplying end and sample-rate overrides removes indirect reasons to
        # read clips. This assertion protects the cheap parse path, not just the
        # absence of clip-start/clip-end rows in the selected event family list.
        no_clip_options = extract_timeline.build_parse_options(
            event_types=("tempo",),
            columns=("wall_time",),
            grid="none",
            end_beat_override=4.0,
            sample_rate_override=48_000,
        )
        self.assertFalse(no_clip_options.collect_clips)

        self.assertEqual(
            extract_timeline.normalized_tempo_events(()),
            (extract_timeline.TempoEvent(0.0, extract_timeline.DEFAULT_BPM),),
        )
        self.assertEqual(
            extract_timeline.normalized_tempo_events(
                (
                    extract_timeline.TempoEvent(0.0, 120.0),
                    extract_timeline.TempoEvent(4.0, 130.0),
                    extract_timeline.TempoEvent(4.0, 140.0),
                )
            )[-1].bpm,
            140.0,
        )
        self.assertEqual(
            extract_timeline.normalized_time_signature_events(
                (
                    extract_timeline.TimeSignatureEvent(0.0, 3, 4),
                    extract_timeline.TimeSignatureEvent(4.0, 5, 4),
                    extract_timeline.TimeSignatureEvent(4.0, 7, 8),
                ),
                None,
            )[-1].numerator,
            7,
        )
        tempo_lookup = extract_timeline.build_tempo_at_beat_lookup(
            (
                extract_timeline.TempoEvent(0.0, 120.0),
                extract_timeline.TempoEvent(4.0, 130.0),
                extract_timeline.TempoEvent(4.0, 140.0),
            )
        )
        self.assertEqual(tempo_lookup(4.0), 140.0)
        self.assertEqual(
            extract_timeline.choose_sample_rate(self.timeline_raw_data())[1],
            "mixed",
        )
        self.assertEqual(
            extract_timeline.detected_end_beat(
                self.timeline_raw_data(),
                (extract_timeline.TempoEvent(0.0, 120.0),),
                (extract_timeline.TimeSignatureEvent(0.0, 4, 4),),
            ),
            9.0,
        )
        absolute_media_path = Path(tempfile.gettempdir()) / "absolute.wav"
        self.assertEqual(
            extract_timeline.candidate_audio_paths(
                extract_timeline.ClipSource(
                    clip_id="absolute",
                    clip_type="audio",
                    name="Absolute",
                    relative_path=str(absolute_media_path),
                ),
                Path("song.als"),
            ),
            [absolute_media_path],
        )
        extract_timeline.build_locator_events([], (), {"event_types": ()})
        extract_timeline.build_grid_events(
            [],
            (extract_timeline.TimeSignatureEvent(10.0, 4, 4),),
            {"grid": "bars"},
            2.0,
        )

    def test_timeline_audio_metadata_readers(self):
        """
        Decode header facts without requiring valid playable audio payloads.

        The binary fragments contain exactly the fields these readers inspect:
        WAV fmt, AIFF COMM with extended-float rate, and packed FLAC STREAMINFO.
        Odd-length JUNK chunks test alignment. Truncation, unknown signatures,
        and inaccessible files must yield no metadata rather than guessed rates.
        Disk-backed dispatch tests distinguish format selection from the direct
        in-memory chunk-reader tests.
        """
        wav_payload = b"".join(
            (
                b"RIFF",
                (40).to_bytes(4, "little"),
                b"WAVE",
                b"fmt ",
                (16).to_bytes(4, "little"),
                struct.pack("<HHIIHH", 1, 2, 48_000, 192_000, 4, 24),
            )
        )
        # A one-byte JUNK payload requires an additional pad byte before fmt.
        # Without honoring that alignment, the reader would parse the next chunk ID
        # and size at the wrong byte offset despite a recognizable WAVE signature.
        odd_prefixed_wav = b"RIFF\x00\x00\x00\x00WAVEJUNK\x01\x00\x00\x00x\x00" + wav_payload[12:]
        aiff_rate = (16398).to_bytes(2, "big") + (44_100 << 48).to_bytes(8, "big")
        aiff_payload = b"FORM\x00\x00\x00\x26AIFFCOMM\x00\x00\x00\x12" + struct.pack(
            ">hIh",
            2,
            100,
            24,
        ) + aiff_rate
        odd_prefixed_aiff = (
            b"FORM\x00\x00\x00\x31AIFFJUNK\x00\x00\x00\x01x\x00"
            + aiff_payload[12:]
        )
        # Only the header bitfields used by the metadata reader are populated.
        # This is deliberately not a full playable FLAC file; the oracle is extraction
        # of the 20-bit rate and five-bit stored depth-minus-one fields.
        packed = (48_000 << 44) | ((24 - 1) << 36)
        flac_payload = b"fLaC" + bytes([0x80]) + (18).to_bytes(3, "big")
        flac_payload += b"\x00" * 10 + packed.to_bytes(8, "big")

        self.assertEqual(
            extract_timeline.read_wav_metadata(io.BytesIO(wav_payload)),
            {"sample_rate": 48000, "bit_depth": 24},
        )
        self.assertEqual(
            extract_timeline.read_wav_metadata(io.BytesIO(odd_prefixed_wav)),
            {"sample_rate": 48000, "bit_depth": 24},
        )
        self.assertEqual(extract_timeline.read_wav_metadata(io.BytesIO(b"bad")), {})
        self.assertEqual(extract_timeline.read_wav_metadata(io.BytesIO(b"RIFF1234WAVE")), {})
        self.assertEqual(extract_timeline.extended_80_to_float(b"short"), None)
        self.assertEqual(extract_timeline.extended_80_to_float(b"\x00" * 10), 0.0)
        self.assertEqual(
            extract_timeline.read_aiff_metadata(io.BytesIO(aiff_payload)),
            {"sample_rate": 44100, "bit_depth": 24},
        )
        self.assertEqual(
            extract_timeline.read_aiff_metadata(io.BytesIO(odd_prefixed_aiff)),
            {"sample_rate": 44100, "bit_depth": 24},
        )
        self.assertEqual(extract_timeline.read_aiff_metadata(io.BytesIO(b"bad")), {})
        self.assertEqual(extract_timeline.read_aiff_metadata(io.BytesIO(b"FORM1234AIFF")), {})
        self.assertEqual(
            extract_timeline.read_flac_metadata(io.BytesIO(flac_payload)),
            {"sample_rate": 48000, "bit_depth": 24},
        )
        self.assertEqual(extract_timeline.read_flac_metadata(io.BytesIO(b"bad")), {})
        self.assertEqual(extract_timeline.read_flac_metadata(io.BytesIO(b"fLaC")), {})
        self.assertEqual(
            extract_timeline.read_flac_metadata(
                io.BytesIO(b"fLaC" + bytes([0x81]) + (0).to_bytes(3, "big"))
            ),
            {},
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            wav_path = temp_path / "clip.wav"
            aiff_path = temp_path / "clip.aif"
            flac_path = temp_path / "clip.flac"
            unknown_path = temp_path / "clip.bin"
            wav_path.write_bytes(wav_payload)
            aiff_path.write_bytes(aiff_payload)
            flac_path.write_bytes(flac_payload)
            unknown_path.write_bytes(b"????")

            self.assertEqual(
                extract_timeline.read_audio_file_metadata(wav_path)["sample_rate"],
                48000,
            )
            self.assertEqual(
                extract_timeline.read_audio_file_metadata(aiff_path)["sample_rate"],
                44100,
            )
            self.assertEqual(
                extract_timeline.read_audio_file_metadata(flac_path)["sample_rate"],
                48000,
            )
            self.assertEqual(extract_timeline.read_audio_file_metadata(unknown_path), {})

            with patch.object(Path, "open", side_effect=OSError("io")):
                self.assertEqual(extract_timeline.read_audio_file_metadata(wav_path), {})

    def test_timeline_parses_plain_xml_and_media_options(self):
        """
        Keep XML collection and optional media-header work independently gated.

        The set is plain XML despite its .als suffix and points to a tiny WAV
        by relative path. With media collection off, the reference stays absent;
        with it on, path and bit depth become available. Default raw-parser
        options still preserve creator metadata. The final run call verifies
        that a narrow locator export can write optional compact JSON from the
        same raw set without enabling unrelated output columns.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            plain_als = temp_path / "plain.als"
            audio_path = temp_path / "clip.wav"
            audio_path.write_bytes(
                b"RIFF"
                + (36).to_bytes(4, "little")
                + b"WAVEfmt "
                + (16).to_bytes(4, "little")
                + struct.pack("<HHIIHH", 1, 1, 44100, 88200, 2, 16)
            )
            plain_als.write_text(
                """
                <Ableton Creator="Ableton Live Test" MajorVersion="5" MinorVersion="12">
                  <LiveSet>
                    <ScaleInformation>
                      <Root Value="0" />
                      <Name Value="0" />
                      <InKey Value="true" />
                    </ScaleInformation>
                    <MainTrack><DeviceChain><Mixer><TimeSignature><Manual Value="201" /></TimeSignature></Mixer></DeviceChain></MainTrack>
                    <Tracks>
                      <AudioTrack Id="1">
                        <AudioClip Id="2" Name="Clip" Time="1">
                          <CurrentEnd Value="5" />
                          <ScaleInformation><Root Value="1" /><Name Value="1" /></ScaleInformation>
                          <SampleRef>
                            <DefaultSampleRate Value="44100" />
                            <DefaultDuration Value="176400" />
                            <FileRef>
                              <Path Value="" />
                              <RelativePath Value="clip.wav" />
                            </FileRef>
                          </SampleRef>
                        </AudioClip>
                      </AudioTrack>
                    </Tracks>
                    <Locators>
                      <Locator Id="3"><Time Value="2" /><Name Value="Marker" /></Locator>
                    </Locators>
                  </LiveSet>
                </Ableton>
                """,
                encoding="utf-8",
            )

            # Both parses see identical XML. Only option flags differ, so changes in
            # path/depth metadata below isolate optional collection and header inspection
            # rather than fixture content or whether the .als extension implies gzip.
            raw_without_media = extract_timeline.parse_als_timeline_data(
                plain_als,
                parse_options=extract_timeline.TimelineParseOptions(
                    collect_session_scale=True,
                    collect_clips=True,
                    collect_clip_media=False,
                    inspect_audio_files=False,
                ),
            )
            raw_with_media = extract_timeline.parse_als_timeline_data(
                plain_als,
                parse_options=extract_timeline.TimelineParseOptions(
                    collect_session_scale=True,
                    collect_clips=True,
                    collect_clip_media=True,
                    inspect_audio_files=True,
                ),
            )
            raw_default_options = extract_timeline.parse_als_timeline_data(plain_als)
            raw_default_stream_options = extract_timeline.parse_als_xml_stream(
                io.BytesIO(plain_als.read_bytes())
            )

            self.assertEqual(raw_without_media.clips[0].relative_path, "")
            self.assertEqual(raw_with_media.clips[0].relative_path, "clip.wav")
            self.assertEqual(raw_with_media.clips[0].bit_depth, 16)
            self.assertEqual(raw_default_options.creator, "Ableton Live Test")
            self.assertEqual(raw_default_stream_options.creator, "Ableton Live Test")

            timeline_json = temp_path / "timeline.json"
            result = extract_timeline.run(
                argparse.Namespace(
                    als_path=str(plain_als),
                    output=str(temp_path / "timeline.tsv"),
                    json=str(timeline_json),
                    columns="event_type,name",
                    event_types="locator",
                    grid="none",
                    end_beat=None,
                    sample_rate=None,
                    precision=3,
                    json_format="compact",
                    no_heading_row=False,
                )
            )
            self.assertEqual(result["status"], "complete")
            self.assertTrue(timeline_json.exists())

    def test_timeline_read_error_branches(self):
        """
        Translate file, gzip, and XML read failures into TimelineToolError.

        Magic gzip bytes followed by invalid content distinguish decompression
        failure from malformed plain XML. Patched open calls cover permission
        and generic I/O errors without changing actual host file permissions.
        All cases must use the same public exception family consumed by main.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            corrupt_gzip = temp_path / "corrupt.als"
            bad_xml = temp_path / "bad.als"
            corrupt_gzip.write_bytes(b"\x1f\x8bnot really gzip")
            bad_xml.write_text("<Ableton>", encoding="utf-8")

            for error in (PermissionError("no"), OSError("io")):
                with self.subTest(error=type(error).__name__):
                    with patch.object(Path, "open", side_effect=error):
                        with self.assertRaises(extract_timeline.TimelineToolError):
                            extract_timeline.parse_als_timeline_data(temp_path / "x.als")

            with self.assertRaises(extract_timeline.TimelineToolError):
                extract_timeline.parse_als_timeline_data(corrupt_gzip)
            with self.assertRaises(extract_timeline.TimelineToolError):
                extract_timeline.parse_als_timeline_data(bad_xml)


class LocatorCoverageTests(unittest.TestCase):
    """
    Cover locator helper branches outside the golden CLI fixtures.

    Golden CLI fixtures protect precise exported bytes elsewhere. These
    checks target optional serializer branches, older wrapper APIs, column
    selection precedence, and failure reporting with minimal independent data.
    """

    def locator_row(self):
        """
        Return one representative locator row for serializer helper tests.

        The nonnumeric ID exercises text preservation in JSON. A pipe and
        newline in the name exercise output escaping, while explicit interval
        values ensure every optional column has real data rather than silently
        passing through the unknown-endpoint path.
        """
        return extract_locators.LocatorExportRow(
            output_seconds=62.5,
            name="Artist | Track\nName",
            locator_id="abc",
            absolute_beats=16.0,
            absolute_seconds=62.5,
            normalized_seconds=0.0,
            tempo_bpm=128.1234,
            song_position="5.1.1",
            time_signature="4/4",
            bar_number=5,
            time_signature_section_start="1.1.1",
            track_number=3,
            duration_seconds=10.25,
            next_locator="Next Track",
            since_previous_seconds=5.5,
        )

    def test_locator_serializers_and_column_parsers(self):
        """
        Protect all locator fields and explicit all-column precedence.

        The representative row has values for every column, including intervals.
        Unknown columns must fail in serializers and selection normalization.
        Ordered expansion/deduplication keeps aliases from adding extra fields;
        all_columns must override a narrower explicit list while include flags
        remain available to append optional fields in normal CLI use.
        """
        row = self.locator_row()

        for column in extract_locators.ALL_TSV_COLUMNS:
            self.assertIsNotNone(
                extract_locators.tsv_value(row, column, precision=3)
            )
            self.assertIsNotNone(
                extract_locators.json_value(row, column, precision=3)
            )

        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.tsv_value(row, "unknown", precision=3)
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.json_value(row, "unknown", precision=3)
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.normalize_column_name("unknown")
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.parse_column_list(",,")

        self.assertEqual(
            extract_locators.parse_column_list("default,all,name,,"),
            extract_locators.ALL_TSV_COLUMNS,
        )
        args = argparse.Namespace(
            columns="time",
            all_columns=True,
            **{f"include_{column}": False for column in extract_locators.OPTIONAL_TSV_COLUMNS},
        )
        self.assertEqual(
            extract_locators.selected_columns_from_args(args),
            extract_locators.ALL_TSV_COLUMNS,
        )

    def test_locator_timing_and_midi_edge_helpers(self):
        """
        Keep timing boundaries and MIDI encoding rules explicit.

        Clock rounding must carry into the next minute, and REAPER timestamps
        must retain hours. Unsupported MIDI denominators fail instead of emitting
        an invalid exponent. Empty maps, duplicate automation positions, meter
        section changes, constant-tempo extension, and duplicate lookup points
        protect normalization and lookup contracts separately from file parsing.
        """
        self.assertEqual(extract_locators.format_timestamp(59.9999, 3), "01:00.000")
        self.assertEqual(extract_locators.format_reaper_time(3661.25), "1:01:01.250")
        with self.assertRaises(extract_locators.LocatorToolError):
            extract_locators.midi_time_signature_payload(
                extract_locators.TimeSignatureEvent(0, 3, 3)
            )
        self.assertEqual(extract_locators.normalized_tempo_events(()), [(0.0, 120.0)])
        self.assertEqual(
            extract_locators.normalized_tempo_events([(0, 100), (4, 120), (4, 130)])[-1],
            (4, 130),
        )
        self.assertEqual(
            extract_locators.normalized_time_signature_events(
                (
                    extract_locators.TimeSignatureEvent(-1, 3, 4),
                    extract_locators.TimeSignatureEvent(4, 5, 4),
                    extract_locators.TimeSignatureEvent(4, 7, 8),
                ),
                None,
            )[-1].numerator,
            7,
        )
        context_at_beat = extract_locators.build_time_signature_context(
            (
                extract_locators.TimeSignatureEvent(0, 3, 4),
                extract_locators.TimeSignatureEvent(8, 4, 4),
            )
        )
        self.assertEqual(context_at_beat(9).song_position, "3.2.1")
        converter = extract_locators.build_beat_to_seconds_converter(
            [(0, 120), (4, 120)]
        )
        self.assertAlmostEqual(converter(8), 4.0)
        tempo_lookup = extract_locators.build_tempo_at_beat_lookup(
            [(0, 120), (4, 140), (4, 150)]
        )
        self.assertEqual(tempo_lookup(4), 150)

    def test_locator_plain_xml_and_no_locator_result(self):
        """
        Preserve plain-XML input, wrapper compatibility, and empty-set reporting.

        The first file contains one key-prefixed marker at a nonzero beat.
        New row extraction can strip its prefix while the older tuple wrapper
        preserves the source label by default. Replacing the file with a locator-
        free set must produce the distinct no-locators status, not a read error.
        The final compact JSON check covers that optional formatting path.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            als_path = Path(temp_dir) / "empty.als"
            als_path.write_text(
                """
                <Ableton Creator="Ableton Live Test">
                  <LiveSet>
                    <MainTrack><DeviceChain><Mixer><TimeSignature><Manual Value="201" /></TimeSignature></Mixer></DeviceChain></MainTrack>
                    <Locators>
                      <Locator Id="1"><Time Value="4" /><Name Value="(C) Marker" /></Locator>
                    </Locators>
                  </LiveSet>
                </Ableton>
                """,
                encoding="utf-8",
            )
            args = argparse.Namespace(
                als_path=str(als_path),
                output=str(Path(temp_dir) / "locators.tsv"),
                mixcloud=None,
                csv=None,
                audition=None,
                webvtt=None,
                cue=None,
                cue_audio=None,
                markdown=None,
                reaper=None,
                midi=None,
                json=None,
                columns=None,
                all_columns=False,
                add_offset=0.0,
                strip_keys=False,
                track_number_offset=0,
                precision=0,
                time_header=None,
                label_header=None,
                no_heading_row=False,
                json_format="pretty",
                midi_timing_map=False,
                **{
                    f"include_{column}": False
                    for column in extract_locators.OPTIONAL_TSV_COLUMNS
                },
                **{name: None for name, _track in extract_locators.DAW_MIDI_PRESETS},
            )

            result = extract_locators.run(args)

            self.assertEqual(result["status"], "complete")
            self.assertEqual(
                extract_locators.extract_locator_rows(als_path, strip_keys=True)[0].name,
                "Marker",
            )
            self.assertEqual(
                extract_locators.extract_locators_with_ramps(als_path)[0][1],
                "(C) Marker",
            )

            # Reuse the temporary input path with a locator-free payload. The earlier
            # output files need not be deleted: the no-locators status is determined by
            # the input rows, not by leftover export presence.
            empty_als = Path(temp_dir) / "empty.als"
            empty_als.write_text(
                """
                <Ableton Creator="Ableton Live Test">
                  <LiveSet>
                    <MainTrack><DeviceChain><Mixer><TimeSignature><Manual Value="201" /></TimeSignature></Mixer></DeviceChain></MainTrack>
                  </LiveSet>
                </Ableton>
                """,
                encoding="utf-8",
            )
            args.als_path = str(empty_als)
            self.assertEqual(extract_locators.run(args)["status"], "no locators")

            compact_json = Path(temp_dir) / "locators.json"
            extract_locators.write_json_export(
                extract_locators.extract_locator_rows(als_path),
                compact_json,
                ("time", "label"),
                als_path,
                json_format="compact",
            )
            self.assertTrue(compact_json.read_text(encoding="utf-8").startswith("{"))

    def test_locator_read_error_branches(self):
        """
        Keep locator read errors within the CLI's public exception boundary.

        Permission and generic I/O failures are injected at Path.open. Separate
        corrupt-gzip and incomplete-XML files exercise different decoding stages
        with real bytes. Both should surface LocatorToolError rather than raw
        library exceptions that bypass the command's friendly report handler.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            corrupt_gzip = temp_path / "corrupt.als"
            bad_xml = temp_path / "bad.als"
            corrupt_gzip.write_bytes(b"\x1f\x8bnot really gzip")
            bad_xml.write_text("<Ableton>", encoding="utf-8")

            for error in (PermissionError("no"), OSError("io")):
                with self.subTest(error=type(error).__name__):
                    with patch.object(Path, "open", side_effect=error):
                        with self.assertRaises(extract_locators.LocatorToolError):
                            extract_locators.parse_als_locator_data(temp_path / "x.als")

            with self.assertRaises(extract_locators.LocatorToolError):
                extract_locators.parse_als_locator_data(corrupt_gzip)
            with self.assertRaises(extract_locators.LocatorToolError):
                extract_locators.parse_als_locator_data(bad_xml)


class ManifestAndHealthCoverageTests(unittest.TestCase):
    """
    Cover manifest and health branches using synthetic records.

    ElementTree fragments exercise local ancestry rules, while manually
    assembled dataclasses make each health category's evidence explicit.
    Neither test layer instantiates plug-ins or checks that a file is usable
    audio; filesystem existence and serialized metadata are the intended facts.
    """

    def sample_manifest(self, temp_path):
        """
        Build a project manifest with every health-finding category.

        The empty track name, disabled frozen audio clip, missing/outside
        sample, overlong existing path, conflicting rates, unavailable preset,
        and disabled placeholder plug-in are independent warning/critical inputs.
        All flags use the parser's normalized string forms ("true"/"false"),
        which differ from the booleans used for filesystem existence. This is a
        fixture for finding construction, not a realistic healthy Live project.
        """
        manifest = extract_project_manifest.ProjectManifest(
            source_file=str(temp_path / "song.als"),
            ableton_creator="Ableton Live Test",
            ableton_major_version="5",
            ableton_minor_version="12.4_500",
        )
        manifest.tracks.append(
            extract_project_manifest.TrackRecord(
                track_index=1,
                track_id="",
                track_type="audio",
                name="",
            )
        )
        manifest.clips.append(
            extract_project_manifest.ClipRecord(
                clip_id="1",
                clip_type="audio",
                track_index=1,
                track_id="1",
                track_name="Audio",
                track_type="audio",
                name="Muted",
                disabled="true",
                area="freeze",
            )
        )
        manifest.samples["missing"] = extract_project_manifest.SampleRecord(
            key="missing",
            path="/outside/missing.wav",
            default_sample_rate="44100",
            usage_count=1,
            tracks={"Audio"},
            clips={"Muted"},
            exists=False,
        )
        manifest.samples["long"] = extract_project_manifest.SampleRecord(
            key="long",
            path="/outside/" + ("a" * 260) + ".wav",
            default_sample_rate="48000",
            usage_count=1,
            tracks={"Audio"},
            clips={"Muted"},
            exists=True,
        )
        manifest.assets["preset"] = extract_project_manifest.AssetRecord(
            key="preset",
            asset_type="preset",
            path="/outside/Default.aupreset",
            usage_count=1,
            reference_types={"PresetRef"},
            tracks={"Audio"},
            devices={"Plugin"},
            exists=False,
            inside_project=False,
        )
        manifest.devices.append(
            extract_project_manifest.DeviceRecord(
                track_index=1,
                track_id="1",
                track_name="Audio",
                track_type="audio",
                device_index=1,
                device_id="device",
                device_type="Vst3PluginDevice",
                name="Plugin",
                manufacturer="Unknown",
                format="VST3",
                category="third_party_plugin",
                enabled="false",
                placeholder="true",
            )
        )
        return manifest

    def test_manifest_asset_helpers_cover_classification_and_dedupe(self):
        """
        Protect file-reference identity, optional references, and portability facts.

        The temporary media file is only existence evidence. Repeated absolute/
        relative candidates must not duplicate it. Sample references can retain
        CRC-only identity, while empty references must be omitted. Repeated
        sample/asset occurrences increase usage without creating extra unique
        records; an existing local path also establishes inside-project status.
        A later incoming reference may fill a previously unresolved shared asset.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            als_path = temp_path / "song.als"
            media_path = temp_path / "media.wav"
            media_path.write_text("media", encoding="utf-8")
            track = extract_project_manifest.TrackRecord(1, "1", "audio", "Audio")

            self.assertEqual(
                extract_project_manifest.candidate_asset_paths(
                    str(media_path),
                    str(media_path),
                    als_path,
                ),
                [media_path],
            )
            self.assertFalse(
                extract_project_manifest.path_is_inside(
                    Path("/outside/file.wav"),
                    temp_path,
                )
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("SampleRef", "", ""),
                "sample",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("FileRef", "device.amxd", ""),
                "max_for_live_device",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("PresetRef", "preset.adg", ""),
                "preset",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("FileRef", "movie.mov", ""),
                "video",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("FileRef", "song.wav", ""),
                "audio",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("OriginalFileRef", "", ""),
                "source_reference",
            )
            self.assertEqual(
                extract_project_manifest.asset_type_for("FileRef", "unknown.dat", ""),
                "file_reference",
            )

            # CRC-only SampleRef carries useful identity even without a path.
            # An ordinary FileRef needs a path, and a fully empty SampleRef has no
            # usable evidence. The parent map makes that contextual distinction explicit.
            empty_ref = ET.fromstring("<FileRef />")
            sample_ref_parent = ET.fromstring(
                "<SampleRef><FileRef><OriginalCrc Value='123' /></FileRef></SampleRef>"
            )
            sample_ref = sample_ref_parent.find("./FileRef")
            path_ref = ET.fromstring(
                "<FileRef><RelativePath Value='media.wav' /><OriginalCrc Value='456' /></FileRef>"
            )

            self.assertIsNone(
                extract_project_manifest.asset_record_from_file_ref(
                    empty_ref,
                    track,
                    {},
                    {},
                )
            )
            self.assertIsNotNone(
                extract_project_manifest.asset_record_from_file_ref(
                    sample_ref,
                    track,
                    {sample_ref: sample_ref_parent},
                    {},
                )
            )
            sample_empty_parent = ET.fromstring("<SampleRef><FileRef /></SampleRef>")
            sample_empty_ref = sample_empty_parent.find("./FileRef")
            self.assertIsNone(
                extract_project_manifest.asset_record_from_file_ref(
                    sample_empty_ref,
                    track,
                    {sample_empty_ref: sample_empty_parent},
                    {},
                )
            )
            streamed = extract_project_manifest.streamed_asset_record(
                sample_ref,
                "SampleRef",
                "Main Track",
            )
            self.assertIsNotNone(streamed)
            self.assertIsNone(
                extract_project_manifest.streamed_asset_record(
                    empty_ref,
                    "FileRef",
                    "",
                )
            )
            self.assertIsNone(
                extract_project_manifest.streamed_asset_record(
                    empty_ref,
                    "SampleRef",
                    "",
                )
            )

            clip = extract_project_manifest.ClipRecord(
                clip_id="clip",
                clip_type="audio",
                track_index=1,
                track_id="1",
                track_name="Audio",
                track_type="audio",
                name="Clip",
                relative_path="media.wav",
            )
            # Two occurrences of one source must aggregate usage while preserving
            # one unique identity and one resolved existence result. This is reference
            # counting in the manifest, not two separate media files.
            samples = {}
            extract_project_manifest.update_sample_manifest(samples, clip, als_path)
            extract_project_manifest.update_sample_manifest(samples, clip, als_path)
            self.assertEqual(samples[next(iter(samples))].usage_count, 2)
            self.assertTrue(samples[next(iter(samples))].exists)

            asset = extract_project_manifest.asset_record_from_file_ref(
                path_ref,
                track,
                {},
                {},
            )
            assets = {}
            extract_project_manifest.update_asset_manifest(assets, asset, als_path)
            extract_project_manifest.update_asset_manifest(assets, asset, als_path)
            self.assertEqual(assets[asset.key].usage_count, 2)
            self.assertTrue(assets[asset.key].inside_project)

            empty_asset = extract_project_manifest.AssetRecord(
                key="empty",
                asset_type="file_reference",
            )
            extract_project_manifest.resolve_asset_record(empty_asset, als_path)
            self.assertEqual(empty_asset.resolved_path, "")

            # The first shared record lacks resolution facts. A later occurrence
            # can enrich it without discarding prior identity or usage information;
            # this protects merge behavior independently from initial path resolution.
            existing_asset = extract_project_manifest.AssetRecord(
                key="shared",
                asset_type="sample",
            )
            incoming_asset = extract_project_manifest.AssetRecord(
                key="shared",
                asset_type="sample",
                usage_count=1,
                resolved_path=str(media_path),
                exists=True,
                inside_project=True,
            )
            assets = {"shared": existing_asset}
            extract_project_manifest.update_asset_manifest(
                assets,
                incoming_asset,
                als_path,
            )
            self.assertEqual(assets["shared"].resolved_path, str(media_path))

    def test_manifest_xml_helpers_cover_devices_and_clip_area(self):
        """
        Separate device fallbacks and freeze/main clip ancestry.

        A named VST3 device lacking manufacturer metadata must stay Unknown,
        whereas a native device gets Ableton. An empty plug-in description must
        not become invented plug-in information. Parent maps distinguish frozen
        and main sequencer clips, and a combined track proves those classifications
        feed disabled/MIDI counts and audio-only sample updates correctly.
        """
        plugin_device = ET.fromstring(
            """
            <Vst3PluginDevice Id="5">
              <PluginDesc><Vst3PluginInfo><Name Value="Plugin" /></Vst3PluginInfo></PluginDesc>
              <On><Manual Value="true" /></On>
            </Vst3PluginDevice>
            """
        )
        native_device = ET.fromstring("<AutoFilter Id='6' />")
        empty_plugin = ET.fromstring("<VstPluginDevice><PluginDesc /></VstPluginDevice>")
        freeze_clip = ET.fromstring(
            "<FreezeSequencer><AudioClip Id='1' /></FreezeSequencer>"
        )
        main_clip = ET.fromstring("<MainSequencer><MidiClip Id='2' /></MainSequencer>")
        track = extract_project_manifest.TrackRecord(1, "1", "audio", "Audio")
        freeze_parent = list(freeze_clip.iter())[1]
        main_parent = list(main_clip.iter())[1]

        self.assertIsNone(extract_project_manifest.plugin_info_for_device(native_device))
        self.assertIsNone(extract_project_manifest.plugin_info_for_device(empty_plugin))
        self.assertEqual(
            extract_project_manifest.device_record_from_element(
                plugin_device,
                track,
                1,
                {},
            ).manufacturer,
            "Unknown",
        )
        self.assertEqual(
            extract_project_manifest.device_record_from_element(
                native_device,
                track,
                2,
                {},
            ).manufacturer,
            "Ableton",
        )
        self.assertEqual(
            extract_project_manifest.clip_area(
                freeze_parent,
                {freeze_parent: freeze_clip},
            ),
            "freeze",
        )
        self.assertEqual(
            extract_project_manifest.clip_area(main_parent, {main_parent: main_clip}),
            "main",
        )
        self.assertEqual(extract_project_manifest.clip_area(main_parent, {}), "")

        # The frozen audio clip is disabled and has only CRC identity; the main
        # clip is MIDI. That combination distinguishes general clip counts from
        # sample-manifest updates, which only audio source references can contribute.
        parsed_track = ET.fromstring(
            """
            <AudioTrack Id="1">
              <Name><UserName Value="Parsed Track" /></Name>
              <FreezeSequencer>
                <AudioClip Id="3" Name="Frozen" Time="0">
                  <CurrentEnd Value="1" />
                  <Disabled Value="true" />
                  <SampleRef><FileRef><OriginalCrc Value="abc" /></FileRef></SampleRef>
                </AudioClip>
              </FreezeSequencer>
              <MainSequencer>
                <MidiClip Id="4" Name="Midi" Time="2"><CurrentEnd Value="3" /></MidiClip>
              </MainSequencer>
            </AudioTrack>
            """
        )
        track, clips, _devices, sample_updates, _asset_updates = (
            extract_project_manifest.parse_track_element(
                parsed_track,
                1,
                Path("song.als"),
            )
        )
        self.assertEqual(track.disabled_clip_count, 1)
        self.assertEqual(track.midi_clip_count, 1)
        self.assertEqual(len(clips), 2)
        self.assertEqual(len(sample_updates), 1)

    def test_manifest_streaming_and_read_error_branches(self):
        """
        Retain PreHear file references outside ordinary parsed track subtrees.

        The tiny set contains only a PreHearTrack SampleRef, so discovering its
        asset cannot accidentally succeed through the top-level track parser.
        The same test covers the manifest reader's filesystem, gzip, and XML
        error wrappers with isolated failures and real malformed bytes.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            als_path = temp_path / "prehear.als"
            als_path.write_text(
                """
                <Ableton Creator="Ableton Live Test">
                  <LiveSet>
                    <PreHearTrack>
                      <DeviceChain>
                        <SampleRef>
                          <FileRef><RelativePath Value="prehear.wav" /></FileRef>
                        </SampleRef>
                      </DeviceChain>
                    </PreHearTrack>
                  </LiveSet>
                </Ableton>
                """,
                encoding="utf-8",
            )
            manifest = extract_project_manifest.parse_project_manifest(als_path)
            self.assertIn("PreHear Track", next(iter(manifest.assets.values())).tracks)

            corrupt_gzip = temp_path / "corrupt.als"
            bad_xml = temp_path / "bad.als"
            corrupt_gzip.write_bytes(b"\x1f\x8bnot really gzip")
            bad_xml.write_text("<Ableton>", encoding="utf-8")

            for error in (PermissionError("no"), OSError("io")):
                with self.subTest(error=type(error).__name__):
                    with patch.object(Path, "open", side_effect=error):
                        with self.assertRaises(
                            extract_project_manifest.ProjectManifestError
                        ):
                            extract_project_manifest.parse_project_manifest(
                                temp_path / "x.als"
                            )

            with self.assertRaises(extract_project_manifest.ProjectManifestError):
                extract_project_manifest.parse_project_manifest(corrupt_gzip)
            with self.assertRaises(extract_project_manifest.ProjectManifestError):
                extract_project_manifest.parse_project_manifest(bad_xml)

    def test_health_helpers_cover_every_finding_category(self):
        """
        Protect health findings and their independent failure thresholds.

        The composite manifest supplies each warning/critical input deliberately.
        Category checks guard against accidentally dropping rules. Status/color
        checks verify aggregation, while none/critical/warning/any assertions
        keep process gating distinct from the report's factual severities.
        Smaller fixtures below exercise label-only long paths, no samples,
        relative resolution, and an empty human-readable report.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            manifest = self.sample_manifest(temp_path)
            findings = check_project_health.build_health_findings(
                manifest,
                temp_path / "song.als",
            )
            categories = {finding.category for finding in findings}

            self.assertIn("placeholder_plugins", categories)
            self.assertIn("outside_project_samples", categories)
            self.assertIn("long_sample_paths", categories)
            self.assertIn("mixed_sample_rates", categories)
            self.assertIn("disabled_clips", categories)
            self.assertIn("disabled_devices", categories)
            self.assertIn("unknown_plugin_authors", categories)
            self.assertIn("unnamed_tracks", categories)
            self.assertIn("frozen_clips", categories)
            self.assertEqual(check_project_health.health_status([]), "healthy")
            self.assertEqual(
                check_project_health.health_status(
                    [check_project_health.HealthFinding("warning", "warn", "warn")]
                ),
                "warning",
            )
            self.assertEqual(check_project_health.status_color("warning"), check_project_health.FG_YELLOW)
            self.assertEqual(check_project_health.status_color("healthy"), check_project_health.FG_GREEN)
            self.assertEqual(check_project_health.exit_code_for(findings, "none"), 0)
            self.assertEqual(check_project_health.exit_code_for(findings, "critical"), 1)
            self.assertEqual(check_project_health.exit_code_for(findings, "warning"), 1)
            self.assertEqual(check_project_health.exit_code_for(findings, "any"), 1)

            # A long CRC becomes the fallback label when no path is available.
            # This reaches the label-length warning branch without requiring a filesystem
            # path longer than the host can safely create.
            empty_findings = check_project_health.build_health_findings(
                extract_project_manifest.ProjectManifest(
                    str(temp_path / "empty.als"),
                    samples={
                        "label-only": extract_project_manifest.SampleRecord(
                            key="label-only",
                            original_crc="x" * (
                                check_project_health.LONG_PATH_WARNING_LENGTH + 1
                            ),
                            exists=True,
                        )
                    },
                ),
                temp_path / "empty.als",
            )
            self.assertEqual(empty_findings[0].category, "long_sample_paths")

            no_sample_findings = check_project_health.build_health_findings(
                extract_project_manifest.ProjectManifest(str(temp_path / "empty.als")),
                temp_path / "empty.als",
            )
            self.assertEqual(no_sample_findings[0].category, "no_sample_references")

            relative_sample = extract_project_manifest.SampleRecord(
                key="relative",
                relative_path="Samples/kick.wav",
            )
            self.assertEqual(
                check_project_health.sample_candidate_path(
                    relative_sample,
                    temp_path / "song.als",
                ),
                temp_path / "Samples" / "kick.wav",
            )

            with tempfile.TemporaryDirectory() as report_dir:
                report_path = Path(report_dir) / "health.md"
                check_project_health.write_markdown_report(
                    manifest,
                    [],
                    report_path,
                    temp_path / "song.als",
                    "none",
                )
                self.assertIn(
                    "No project-health findings",
                    report_path.read_text(encoding="utf-8"),
                )


class SemanticDiffAndAuditCoverageTests(unittest.TestCase):
    """
    Cover semantic diff and audit helper branches.

    Small snapshots model the diff's string signatures independently of
    XML parsing. Audit tests then verify how semantic differences and health
    severity combine into display status and process exit decisions. Those
    are separate contracts: a useful report can describe review-worthy data
    while returning success unless a configured gate requires failure.
    """

    def test_semantic_diff_helpers_cover_summary_and_markdown_branches(self):
        """
        Report count changes separately from signature additions/removals.

        The minimal snapshots change one summary metric and replace track A
        with B. Assertions require both removed and added signatures, not just
        a different status. Pipe escaping keeps Markdown tables well formed;
        JSON and Markdown writers must carry the same semantic result.
        """
        before = {
            "summary": {"track_count": 1},
            "tracks": ["A"],
            "clips": [],
            "samples": [],
            "devices_and_plugins": [],
            "locators": [],
            "tempo_events": [],
            "time_signature_events": [],
        }
        after = {
            "summary": {"track_count": 2},
            "tracks": ["B"],
            "clips": [],
            "samples": [],
            "devices_and_plugins": [],
            "locators": [],
            "tempo_events": [],
            "time_signature_events": [],
        }
        summary_changes, sections = diff_als_semantic.build_semantic_diff(before, after)
        payload = diff_als_semantic.diff_payload(
            Path("before.als"),
            Path("after.als"),
            summary_changes,
            sections,
        )

        self.assertEqual(payload["status"], "different")
        self.assertEqual(diff_als_semantic.rounded("bad"), "bad")
        self.assertEqual(sections[0].added, ["B"])
        self.assertEqual(sections[0].removed, ["A"])
        self.assertIn("\\|", diff_als_semantic.markdown_table(("A|B",), [("C|D",)]))
        self.assertEqual(
            diff_als_semantic.status_color(payload["status"])
            if hasattr(diff_als_semantic, "status_color")
            else diff_als_semantic.FG_YELLOW,
            diff_als_semantic.FG_YELLOW,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            markdown_path = temp_path / "diff.md"
            json_path = temp_path / "diff.json"

            diff_als_semantic.write_markdown_report(
                Path("before.als"),
                Path("after.als"),
                summary_changes,
                sections,
                markdown_path,
            )
            diff_als_semantic.write_json_report(
                Path("before.als"),
                Path("after.als"),
                summary_changes,
                sections,
                json_path,
                "compact",
            )

            self.assertIn("Summary Changes", markdown_path.read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(json_path.read_text(encoding="utf-8"))["status"],
                "different",
            )

    def test_audit_helpers_cover_status_summary_and_markdown_branches(self):
        """
        Preserve audit severity precedence and compact diff arithmetic.

        A critical health status wins; otherwise semantic differences request
        review ahead of ordinary warnings. Compact summaries count signature
        changes separately from summary metrics. A real payload then passes
        through both report writers, whose review status must agree with the
        status helper rather than being recomputed differently at serialization.
        """
        health_report = {
            "status": "warning",
            "finding_counts": {"critical": 0, "warning": 1, "info": 0},
            "findings": [
                {
                    "severity": "warning",
                    "category": "outside_project_samples",
                    "count": 1,
                    "message": "Outside sample",
                    "items": [],
                }
            ],
        }
        semantic_diff = {
            "status": "different",
            "change_count": 2,
            "summary_changes": [{"metric": "track_count"}],
            "sections": [{"added_count": 1, "removed_count": 0}],
        }

        self.assertEqual(audit_project.audit_status({"status": "critical"}, None), "critical")
        self.assertEqual(audit_project.audit_status({"status": "healthy"}, semantic_diff), "review")
        self.assertEqual(audit_project.audit_status(health_report, None), "warning")
        self.assertEqual(audit_project.audit_status({"status": "healthy"}, None), "healthy")
        self.assertEqual(audit_project.status_color("critical"), audit_project.FG_RED)
        self.assertEqual(audit_project.status_color("review"), audit_project.FG_YELLOW)
        self.assertEqual(audit_project.status_color("healthy"), audit_project.FG_GREEN)
        self.assertEqual(
            audit_project.diff_summary(semantic_diff),
            {
                "status": "different",
                "change_count": 2,
                "summary_change_count": 1,
                "added_count": 1,
                "removed_count": 0,
            },
        )
        self.assertIsNone(audit_project.diff_summary(None))
        self.assertEqual(
            audit_project.top_findings({"findings": []}),
            [],
        )

        manifest = extract_project_manifest.ProjectManifest("song.als")
        payload = audit_project.audit_payload(
            manifest,
            health_report,
            semantic_diff,
            {"project_audit_json": "audit.json"},
            Path("song.als"),
            Path("before.als"),
            "none",
            False,
            1,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            markdown_path = temp_path / "audit.md"
            json_path = temp_path / "audit.json"
            audit_project.write_audit_markdown(payload, markdown_path)
            audit_project.write_audit_json(payload, json_path, "compact")

            self.assertIn("Semantic Diff", markdown_path.read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(json_path.read_text(encoding="utf-8"))["status"],
                "review",
            )

    def test_audit_run_fail_on_diff_overrides_healthy_status(self):
        """
        Gate an otherwise healthy audit when the baseline meaning changed.

        The patches isolate run's orchestration: no XML parsing, health scan,
        or real bundle output is required. Before/after snapshots differ only
        in track count/signature. A healthy finding set alone would succeed;
        exit code 1 therefore proves fail_on_diff applies an independent gate.
        """
        args = argparse.Namespace(
            als_path="after.als",
            before="before.als",
            output_dir="audit",
            json_format="pretty",
            fail_on="critical",
            fail_on_diff=True,
            no_tsv=False,
        )
        manifest = extract_project_manifest.ProjectManifest("after.als")
        before = {
            "summary": {"track_count": 1},
            "tracks": ["A"],
            "clips": [],
            "samples": [],
            "devices_and_plugins": [],
            "locators": [],
            "tempo_events": [],
            "time_signature_events": [],
        }
        after = {
            **before,
            "summary": {"track_count": 2},
            "tracks": ["B"],
        }

        # Patch downstream work, not the gate under test. Empty findings make
        # health succeed, while the supplied snapshots still produce a semantic diff.
        # If the result is failure, it must come from fail_on_diff's explicit override.
        with patch.object(audit_project, "parse_project_manifest", return_value=manifest), patch.object(
            audit_project,
            "build_health_findings",
            return_value=[],
        ), patch.object(
            audit_project,
            "health_payload",
            return_value={
                "status": "healthy",
                "finding_counts": {"critical": 0, "warning": 0, "info": 0},
                "findings": [],
            },
        ), patch.object(
            audit_project,
            "semantic_snapshot",
            return_value=before,
        ), patch.object(
            audit_project,
            "diff_snapshot_from_manifest",
            return_value=after,
        ), patch.object(
            audit_project,
            "write_bundle_outputs",
            return_value=({}, {"status": "review"}),
        ):
            result = audit_project.run(args)

        self.assertEqual(result["exit_code"], 1)

    def test_write_error_branches_raise_user_facing_errors(self):
        """
        Keep every export writer inside its documented I/O error boundary.

        Small valid records let writers reach filesystem calls without needing
        a full project. Each matrix entry supplies the function's real required
        arguments and expected tool exception. Permission and generic I/O
        errors are injected separately. Markdown uses write_text while other
        writers use open, so both families need their own patch matrix; directory
        creation/preflight errors are tested separately at the end.
        """
        event = extract_timeline.TimelineEvent(
            event_type="tempo",
            beat=0.0,
            seconds=0.0,
            sample_index=None,
            song_position="1.1.1",
            bar_number=1,
            displayed_beat=1,
            sixteenth=1,
            tempo_bpm=120.0,
            time_signature="4/4",
            details={},
        )
        metadata = extract_timeline.TimelineMetadata(
            sample_rate=None,
            sample_rate_source="not_detected",
            detected_sample_rates=(),
            detected_bit_depths=(),
            bit_depth_source="not_detected",
            end_beat=0.0,
            end_seconds=0.0,
            grid="none",
            event_types=("tempo",),
            ableton_creator="",
            ableton_major_version="",
            ableton_minor_version="",
        )
        row = extract_locators.LocatorExportRow(
            output_seconds=0.0,
            name="Marker",
            locator_id="1",
            absolute_beats=0.0,
            absolute_seconds=0.0,
            normalized_seconds=0.0,
            tempo_bpm=120.0,
            song_position="1.1.1",
            time_signature="4/4",
            bar_number=1,
            time_signature_section_start="1.1.1",
            track_number=1,
        )
        manifest = extract_project_manifest.ProjectManifest("song.als")
        health_finding = check_project_health.HealthFinding("warning", "cat", "msg")
        diff_section = diff_als_semantic.DiffSection("tracks", ["A"], ["B"])
        audit_payload = {
            "metadata": {
                "source_file": "song.als",
                "ableton": {"creator": "", "major_version": "", "minor_version": ""},
            },
            "status": "healthy",
            "exit_code": 0,
            "summary": extract_project_manifest.summary_payload(manifest),
            "health": {"finding_counts": {}, "findings": []},
            "semantic_diff": None,
            "handoff": {
                "health_status": "healthy",
                "semantic_diff_status": "not_run",
                "has_missing_samples": False,
                "has_placeholder_plugins": False,
                "has_outside_project_samples": False,
                "has_disabled_material": False,
            },
            "outputs": {},
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            # The records above satisfy each writer's formatting contract so an
            # injected open error is reached. Keep tool-specific exception expectations:
            # manifest/health/diff/audit share ProjectManifestError, while locator and
            # timeline CLIs own their separate error types.
            open_error_cases = (
                (
                    extract_locators.write_tsv,
                    ([row], temp_path / "out.tsv"),
                    {"columns": ("time",), "precision": 0},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_csv_export,
                    ([row], temp_path / "out.csv"),
                    {"columns": ("time",), "precision": 0},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_mixcloud_tracklist,
                    ([row], temp_path / "mixcloud.txt"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_audition_markers,
                    ([row], temp_path / "audition.csv"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_reaper_markers,
                    ([row], temp_path / "reaper.csv"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_webvtt_chapters,
                    ([row], temp_path / "chapters.vtt"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_cue_sheet,
                    ([row], temp_path / "tracks.cue", "audio.wav"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_markdown_report,
                    ([row], temp_path / "locators.md", ("time",), Path("song.als")),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_midi_markers,
                    ([row], temp_path / "markers.mid"),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_locators.write_json_export,
                    ([row], temp_path / "locators.json", ("time",), Path("song.als")),
                    {},
                    extract_locators.LocatorToolError,
                ),
                (
                    extract_timeline.write_tsv,
                    ([event], temp_path / "timeline.tsv", ("event_type",), 0),
                    {},
                    extract_timeline.TimelineToolError,
                ),
                (
                    extract_timeline.write_json_export,
                    (
                        [event],
                        metadata,
                        temp_path / "timeline.json",
                        Path("song.als"),
                        ("event_type",),
                        0,
                    ),
                    {},
                    extract_timeline.TimelineToolError,
                ),
                (
                    extract_project_manifest.write_tsv,
                    (temp_path / "manifest.tsv", ("A",), [("B",)]),
                    {},
                    extract_project_manifest.ProjectManifestError,
                ),
                (
                    extract_project_manifest.write_json_report,
                    (manifest, temp_path / "manifest.json", "pretty"),
                    {},
                    extract_project_manifest.ProjectManifestError,
                ),
                (
                    check_project_health.write_json_report,
                    (
                        manifest,
                        [health_finding],
                        temp_path / "health.json",
                        Path("song.als"),
                        "none",
                        "pretty",
                    ),
                    {},
                    extract_project_manifest.ProjectManifestError,
                ),
                (
                    diff_als_semantic.write_json_report,
                    (
                        Path("before.als"),
                        Path("after.als"),
                        [],
                        [diff_section],
                        temp_path / "diff.json",
                        "pretty",
                    ),
                    {},
                    extract_project_manifest.ProjectManifestError,
                ),
                (
                    audit_project.write_audit_json,
                    (audit_payload, temp_path / "audit.json", "pretty"),
                    {},
                    extract_project_manifest.ProjectManifestError,
                ),
            )

            for func, args, kwargs, error_type in open_error_cases:
                with self.subTest(func=func.__module__ + "." + func.__name__):
                    with patch.object(Path, "open", side_effect=PermissionError("no")):
                        with self.assertRaises(error_type):
                            func(*args, **kwargs)
                    with patch.object(Path, "open", side_effect=OSError("io")):
                        with self.assertRaises(error_type):
                            func(*args, **kwargs)

            # These Markdown paths call Path.write_text rather than opening a stream
            # explicitly. Patching only Path.open in the preceding matrix would miss the
            # intended boundary and could produce false confidence in error coverage.
            write_text_error_cases = (
                (
                    extract_project_manifest.write_markdown_report,
                    (manifest, temp_path / "manifest.md"),
                ),
                (
                    check_project_health.write_markdown_report,
                    (
                        manifest,
                        [health_finding],
                        temp_path / "health.md",
                        Path("song.als"),
                        "none",
                    ),
                ),
                (
                    diff_als_semantic.write_markdown_report,
                    (Path("before.als"), Path("after.als"), [], [diff_section], temp_path / "diff.md"),
                ),
                (
                    audit_project.write_audit_markdown,
                    (audit_payload, temp_path / "audit.md"),
                ),
            )

            for func, args in write_text_error_cases:
                with self.subTest(func=func.__module__ + "." + func.__name__):
                    with patch.object(Path, "write_text", side_effect=PermissionError("no")):
                        with self.assertRaises(extract_project_manifest.ProjectManifestError):
                            func(*args)
                    with patch.object(Path, "write_text", side_effect=OSError("io")):
                        with self.assertRaises(extract_project_manifest.ProjectManifestError):
                            func(*args)

            with patch.object(Path, "mkdir", side_effect=PermissionError("no")):
                with self.assertRaises(extract_project_manifest.ProjectManifestError):
                    extract_project_manifest.ensure_output_dir(temp_path / "manifest")
            with patch.object(Path, "mkdir", side_effect=OSError("io")):
                with self.assertRaises(extract_project_manifest.ProjectManifestError):
                    extract_project_manifest.ensure_output_dir(temp_path / "manifest")
            with self.assertRaises(extract_locators.LocatorToolError):
                extract_locators.ensure_parent_directory(temp_path / "missing" / "out.tsv")
            with self.assertRaises(extract_timeline.TimelineToolError):
                extract_timeline.ensure_parent_directory(temp_path / "missing" / "out.tsv")
            for module in (check_project_health, diff_als_semantic):
                for error in (PermissionError("no"), OSError("io")):
                    with self.subTest(module=module.SCRIPT_NAME, error=type(error).__name__):
                        with patch.object(Path, "mkdir", side_effect=error):
                            with self.assertRaises(
                                extract_project_manifest.ProjectManifestError
                            ):
                                module.ensure_parent_directory(
                                    temp_path / "missing" / "out.md"
                                )


if __name__ == "__main__":
    unittest.main()
