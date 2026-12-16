#!/usr/bin/env python3
"""Export external plug-ins from Live's scan cache and browser index.

This is a catalog reader, independent of the six tools that inspect an ALS
(Ableton Live Set) session file. It reports external devices Live has indexed;
it neither starts Live nor loads a plug-in executable. Project-specific device
usage belongs to extract_project_manifest.py instead.

The execution order is main -> select_database -> build_inventory ->
filter_inventory -> save_report. Scanner rows provide device/module identity
and recorded versions. Browser rows add names, indexed paths, and tag trees.
macOS Audio Unit bundle metadata can fill an unambiguous missing path/version.
JSON retains individual records; text grouping is a separate presentation.

Live's SQLite schemas and numeric flags are private, observed structures.
Required columns are checked before querying; optional information remains
explicitly unknown. Read docs/Plugin Inventory.md for schema evidence and
platform qualification, then tests/test_plugin_inventory.py for synthetic
examples, including WAL recovery and identity-preserving joins.

The first paragraph is also the argparse description. Keep its wording stable
when adding maintainer notes so a documentation pass does not alter CLI help.
"""

import argparse
from collections import defaultdict
from contextlib import ExitStack, closing
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import sqlite3
import sys
import tempfile


# This version labels exported data; it does not identify an installed Live
# version. Keep format aliases and category labels separate from device identity:
# only the opaque dev_identifier is suitable for scanner/browser joins.
SCRIPT_VERSION = "2026.12.16"
PLUGIN_FILE_TYPE = int.from_bytes(b"plug", "big")
FORMATS = {
    "au": "AU", "auv2": "AU", "au3": "AUv3", "auv3": "AUv3",
    "vst": "VST", "vst2": "VST", "vst3": "VST3",
}
CATEGORIES = {
    "instr": "Instruments", "instrument": "Instruments",
    "audiofx": "Audio Effects", "midifx": "MIDI Effects",
}
# Delimited exports intentionally choose a stable subset/order of record fields.
# Nested fields remain JSON cells, preserving tag trees and arbitrary separators;
# JSON reports retain the wider report/record mappings.
CSV_FIELDS = (
    "name", "vendor", "format", "version", "version_source", "path",
    "path_source", "path_exists", "dev_identifier", "live_category",
    "live_tags", "live_browser_paths", "scan_subcategories", "enabled",
    "scanstate", "module_scanstate", "architecture", "processor",
    "domains", "path_candidates", "browser_entries",
)


class InventoryError(Exception):
    """Represent an input, schema, or output problem suitable for a CLI message.

    main catches this together with expected operating-system and SQLite errors,
    prints one message on stderr, and returns 1. It is separate from argparse's
    usage errors, which terminate with status 2 before the inventory is built.
    """


class LiveDatabase:
    """Own one query-only SQLite read transaction and its schema inventory.

    Constructing this object opens the source immediately and reads table/column
    names. It normally keeps a mode=ro source connection. A narrowly recognized
    SQLite open failure triggers a stable temporary copy, opened mode=rw only so
    SQLite may recover that disposable copy; query_only still rejects SQL writes.
    A direct source read can use/create SQLite shared-memory sidecars.

    The object owns both connection and optional TemporaryDirectory. Call close,
    or use contextlib.closing as build_inventory does, before discarding it.
    Transactions make each connection internally consistent, but scanner/browser
    connections are separate snapshots. Quitting Live first remains useful.
    """

    def __init__(self, path):
        """Open a database, recover a disposable copy if needed, and inspect its schema.

        path must name an existing file. self.path always identifies the original
        source, even when self.connection reads a temporary copy. self.read_mode
        records that distinction for report provenance. Required schemas are checked
        later by individual readers; opening an unfamiliar schema alone is allowed.

        Only the two recognized read-only open errors enable snapshot recovery.
        Other SQLite errors propagate. If connection setup or schema inspection fails,
        close releases every resource acquired so far before the exception escapes.
        """
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise InventoryError(f"Database does not exist: {self.path}")
        self.connection = None
        self._snapshot = None
        self.read_mode = "source_read_only"
        try:
            # Try the original database first. Recovery is a fallback for known SQLite
            # sidecar/open failures, not permission to retry every broken catalog as writable.
            try:
                self.connect(self.path, "ro")
            except sqlite3.OperationalError as error:
                if str(error) not in ("unable to open database file", "attempt to write a readonly database"):
                    raise
                if self.connection is not None:
                    self.connection.close()
                    self.connection = None
                self._snapshot = snapshot_database(self.path)
                self.connect(Path(self._snapshot.name) / self.path.name, "rw")
                self.read_mode = "temporary_snapshot"
            # Schema inspection follows successful connection/recovery. Named columns let
            # readers tolerate optional fields while explicitly requiring identity columns.
            self.connection.row_factory = sqlite3.Row
            names = self.connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            self.schema = {}
            self.uninspected_tables = {}
            for name, definition in names:
                # Live's FTS tables require its private tokenizer; inventory tables do not.
                if definition and definition.lstrip().upper().startswith("CREATE VIRTUAL TABLE"):
                    self.schema[name] = set()
                    self.uninspected_tables[name] = "Virtual table; private tokenizer not loaded"
                    continue
                self.schema[name] = {
                    column[1] for column in self.connection.execute(
                        f"PRAGMA table_info({quote_identifier(name)})"
                    )
                }
        # Construction has acquired external resources before all checks finish.
        # Release both the handle and any disposable copy even if initialization fails.
        except Exception:
            self.close()
            raise

    def connect(self, path, mode):
        """Start a five-second-timeout, query-only read transaction on path.

        mode is ro for the original file or rw for an already disposable snapshot.
        The explicit BEGIN keeps subsequent SELECTs on a read transaction. The first
        schema SELECT forces SQLite to discover missing WAL helpers now, while the
        constructor can still choose recovery, rather than midway through a query.
        SQLite may need shared-memory sidecars even for mode=ro; no SQL writes to
        source data are authorized by this helper.
        """
        self.connection = sqlite3.connect(
            path.as_uri() + f"?mode={mode}", uri=True, timeout=5,
        )
        self.connection.execute("PRAGMA query_only = ON")
        self.connection.execute("BEGIN")
        # Opening a connection can succeed before SQLite discovers missing WAL helpers.
        self.connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()

    def close(self):
        """Close the SQLite handle before removing any temporary database directory.

        Both resources are optional because construction can fail halfway through.
        Resetting references makes repeat calls safe. Connection lifetime must end
        before cleanup, particularly on platforms that cannot remove open files.
        """
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self._snapshot is not None:
            self._snapshot.cleanup()
            self._snapshot = None

    def supports(self, table, *columns):
        """Return whether an observed table includes every requested column.

        This checks cached schema names only and performs no table query. Readers use
        it to distinguish optional data they can omit from mandatory identity fields
        whose absence must stop extraction.
        """
        return table in self.schema and set(columns) <= self.schema[table]

    def require(self, table, *columns):
        """Raise InventoryError when a required table or column is unavailable.

        Call this before composing queries against private Live schemas. A missing
        required structure must not become a successful, apparently empty inventory.
        The exception points the operator to schema-only diagnostics.
        """
        if not self.supports(table, *columns):
            raise InventoryError(
                f"Unsupported schema in {self.path}: need {table}"
                f"({', '.join(columns)}). Use --inspect-schema for diagnostics."
            )

    def describe(self):
        """Return original source path, read mode, and table/column diagnostics.

        No table contents are exported. Virtual search tables remain listed but have
        no probed columns, because loading their private tokenizer is unnecessary for
        inventory queries. This is the payload used by --inspect-schema.
        """
        return {
            "path": str(self.path),
            "read_mode": self.read_mode,
            "tables": {name: sorted(columns) for name, columns in sorted(self.schema.items())},
            "uninspected_tables": self.uninspected_tables,
        }


def database_signature(path):
    """Record stat identities for the database, WAL, and rollback journal.

    The signature stores inode, byte length, and nanosecond modification/change
    times. A missing sidecar is represented by None, so creation or removal during
    copying also changes the signature. It is a race-detection heuristic, not a
    content hash or a transaction spanning both Live databases. The -shm sidecar
    is intentionally not part of the copied set; SQLite can recreate helpers.
    """
    signature = {}
    for suffix in ("", "-wal", "-journal"):
        candidate = Path(str(path) + suffix)
        try:
            stat = candidate.stat()
        except FileNotFoundError:
            signature[suffix] = None
        else:
            signature[suffix] = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return signature


def snapshot_database(path):
    """Copy a stat-stable database and its journals to writable temporary storage.

    The source is sampled before and after copying its existing .db, -wal, and
    -journal files. A missing file during a race or changed signature discards the
    whole attempt. At most three attempts are made, after which InventoryError
    asks the operator to stop Live's concurrent activity.

    The returned TemporaryDirectory is still live: ownership transfers to the
    caller, which must clean it after closing SQLite. Only copied files receive
    an owner-write bit. Other failures remove the attempted copy and propagate.
    """
    for _ in range(3):
        temporary = tempfile.TemporaryDirectory(prefix="live-plugin-inventory-")
        try:
            before = database_signature(path)
            for suffix, signature in before.items():
                if signature is not None:
                    destination = Path(temporary.name) / (path.name + suffix)
                    shutil.copy2(Path(str(path) + suffix), destination)
                    destination.chmod(destination.stat().st_mode | 0o200)
            # Only hand ownership to the caller if all source/journal identities still
            # match. An unchanged database file alone would miss a concurrently updated WAL.
            if before == database_signature(path):
                return temporary
        except FileNotFoundError:
            pass
        except Exception:
            temporary.cleanup()
            raise
        temporary.cleanup()
    raise InventoryError(f"Database changed while copying {path}; quit Live and try again.")


def quote_identifier(value):
    """Escape a schema-derived table name as one SQLite identifier.

    SQL value placeholders cannot stand in for table names in PRAGMA table_info.
    Doubling embedded double quotes keeps a discovered name inside its identifier
    boundary. This helper is not for quoting query values; those use parameters.
    """
    return '"' + value.replace('"', '""') + '"'


def default_database_dir():
    """Return the conventional Live database folder for the host platform.

    Windows honors LOCALAPPDATA, with the user's AppData/Local as a fallback.
    Other platforms use the macOS Library path; this is a default location rule,
    not a claim that non-Windows/non-macOS Live installations are supported.
    The directory is only selected here, never created.
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        return base / "Ableton/Live Database"
    return Path.home() / "Library/Application Support/Ableton/Live Database"


def activity_time(path):
    """Return the newest modification time, in nanoseconds, of a DB and its WAL.

    Committed changes can remain in a write-ahead log (WAL) before reaching the
    main database file. Considering both prevents an active catalog from looking
    older merely because it has not been checkpointed. Filesystem errors other
    than the existence check propagate to the CLI error boundary.
    """
    return max(
        candidate.stat().st_mtime_ns
        for candidate in (path, Path(str(path) + "-wal"))
        if candidate.exists()
    )


def select_database(directory, pattern, explicit, warnings):
    """Choose one explicit source or the most recently active catalog generation.

    An explicit path must exist and overrides directory scanning. Otherwise the
    pattern is evaluated within directory; database/WAL activity sorts first and
    filename breaks ties. No match returns None for the caller's optional-source
    policy. Several matches append a warning to the caller-owned warnings list.
    Old generations are never merged, which avoids counting stale catalogs twice.
    """
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise InventoryError(f"Database does not exist: {path}")
        return path
    candidates = sorted(directory.glob(pattern), key=lambda p: (activity_time(p), p.name))
    if len(candidates) > 1:
        warnings.append(
            f"Several {pattern} files found; selected the most recently written: "
            f"{candidates[-1]}. Use --plugins-db / --files-db to select explicitly."
        )
    return candidates[-1].resolve() if candidates else None


def parse_device_identifier(identifier):
    """Parse only a recognized external-device identity prefix.

    The expected shape is device:format:category:format-specific-remainder.
    Splitting only three times preserves colons inside AU component triples.
    Return canonical format label, raw category token, and opaque remainder, or
    None for native devices, unsupported formats, or malformed prefixes. This
    recognizes the envelope, not every vendor-specific identifier's validity.
    """
    if not isinstance(identifier, str):
        return None
    parts = identifier.split(":", 3)
    if len(parts) != 4 or parts[0] != "device" or parts[1].lower() not in FORMATS:
        return None
    return FORMATS[parts[1].lower()], parts[2], parts[3]


def empty_plugin(identifier, name, vendor=None):
    """Create a mutable inventory record for an already recognized device ID.

    Call parse_device_identifier first; this helper assumes that parsing succeeds.
    None means an unavailable scalar, while empty lists mean no collected entries.
    path_exists is three-valued: True, False, or None when it cannot be checked.
    The exact dev_identifier remains the join key throughout the pipeline.

    Versions and paths each carry a source field when known. Enabled/scan/arch
    values stay as recorded rather than being converted into loadability claims.
    The returned lists are new per record and are populated by later readers.
    """
    plugin_format, category_token, _ = parse_device_identifier(identifier)
    return {
        "name": name, "vendor": vendor, "format": plugin_format,
        "dev_identifier": identifier, "category_token": category_token,
        "live_category": CATEGORIES.get(category_token),
        "version": None, "version_source": None, "path": None,
        "path_source": None, "path_exists": None, "path_candidates": [],
        "scan_subcategories": None, "enabled": None, "scanstate": None,
        "module_scanstate": None, "architecture": None, "processor": None,
        "plugin_id": None, "module_id": None, "domains": [],
        "live_tags": [], "live_browser_paths": [], "browser_entries": [],
    }


def read_scan_plugins(database):
    """Read one record per external scanner row, preserving module relationships.

    The plugins table and its identity/name columns are required. Optional module
    and scan-domain tables enrich records when present, but a present table must
    have the columns needed to join it safely. Missing optional fields remain None.
    The same device ID can appear in several modules or architectures; every row
    survives, including disabled rows and shell products sharing one binary.

    The database handle remains owned by the caller. This function reads only;
    it does not rescan the catalog or verify that a recorded version is current.
    """
    database.require("plugins", "dev_identifier", "name")
    modules = {}
    if "plugin_modules" in database.schema:
        database.require("plugin_modules", "module_id", "path")
        modules = {
            row["module_id"]: dict(row)
            for row in database.connection.execute("SELECT * FROM plugin_modules")
        }
    domains = defaultdict(list)
    if "plugin_domains" in database.schema:
        database.require("plugin_domains", "module_id")
        for row in database.connection.execute("SELECT * FROM plugin_domains"):
            domains[row["module_id"]].append(dict(row))
    plugins = []
    for result in database.connection.execute("SELECT * FROM plugins"):
        row = dict(result)
        identifier = row["dev_identifier"]
        if not parse_device_identifier(identifier):
            continue
        plugin = empty_plugin(identifier, row["name"], row.get("vendor"))
        module = modules.get(row.get("module_id"), {})
        plugin.update({
            "plugin_id": row.get("plugin_id"), "module_id": row.get("module_id"),
            "version": row.get("version"),
            "version_source": "live_scan" if row.get("version") not in (None, "") else None,
            "path": module.get("path") or row.get("path"),
            "scan_subcategories": row.get("subcategories"),
            "enabled": row.get("enabled"), "scanstate": row.get("scanstate"),
            "module_scanstate": module.get("scanstate"),
            "architecture": module.get("arch"), "processor": module.get("processor"),
            "domains": domains.get(row.get("module_id"), []),
        })
        if plugin["path"]:
            plugin["path_source"] = "live_scan"
        plugins.append(plugin)
    return plugins


def chunks(values, size=400):
    """Yield consecutive slices of values, using 400 items by default.

    Browser readers turn each slice into SQL value placeholders. Bounded queries
    avoid relying on a SQLite build's maximum bound-variable count. Callers supply
    a sliceable sequence and a positive size; this small internal helper does not
    validate size independently.
    """
    for start in range(0, len(values), size):
        yield values[start:start + size]


def collect_ancestors(database, nodes):
    """Expand nodes in place with parents needed for complete browser/tag paths.

    nodes starts with selected plug-ins and assigned keywords. Each round queries
    only previously unattempted parent IDs, in bounded SQL groups. Tracking attempted
    IDs also stops repeated requests for a parent missing from the database.
    At most 128 rounds are allowed; deeper ancestry raises InventoryError.
    node_path subsequently diagnoses missing ancestors or cycles rather than
    silently emitting a truncated hierarchy.
    """
    # Separate attempted IDs from successfully loaded nodes. A dangling parent
    # should be queried once and later reported as incomplete by node_path.
    attempted = set(nodes)
    for _ in range(128):
        missing = sorted({
            row["parent_id"] for row in nodes.values()
            if row["parent_id"] not in (None, 0) and row["parent_id"] not in attempted
        })
        if not missing:
            return
        attempted.update(missing)
        for group in chunks(missing):
            placeholders = ",".join("?" for _ in group)
            for row in database.connection.execute(
                f"SELECT file_id, parent_id, name FROM files WHERE file_id IN ({placeholders})",
                group,
            ):
                nodes[row["file_id"]] = dict(row)
    raise InventoryError("Browser ancestry exceeds 128 levels; cannot preserve its hierarchy.")


def node_path(file_id, nodes):
    """Return root-to-leaf indexed names for one file/keyword node.

    nodes must include every referenced ancestor, normally through collect_ancestors.
    Zero or None is the root terminator. A repeated ID or absent node raises
    InventoryError, preventing an incomplete or cyclic path from being mistaken
    for an exact Live browser hierarchy. Names remain separate array components.
    """
    names = []
    visited = set()
    while file_id not in (None, 0):
        if file_id in visited or file_id not in nodes:
            raise InventoryError(f"Incomplete or cyclic browser ancestry at file_id {file_id}.")
        visited.add(file_id)
        row = nodes[file_id]
        names.append(row["name"])
        file_id = row["parent_id"]
    return list(reversed(names))


def fourcc(value):
    """Decode a 32-bit integer metadata key as a big-endian four-character code.

    Live stores some metadata keys as integers encoding four ASCII bytes. Other
    values are converted to text unchanged; undecodable ASCII bytes become
    replacement characters so diagnostics can retain an unknown key.
    """
    if isinstance(value, int) and 0 <= value <= 0xFFFFFFFF:
        return value.to_bytes(4, "big").decode("ascii", errors="replace")
    return str(value)


def read_browser_plugins(database, warnings):
    """Read external plug-in browser entries, assigned tags, and raw metadata.

    The files identity/tree columns are mandatory. Only plug-type rows with external
    device IDs are selected, so a preset that references a plug-in is not itself
    counted as another plug-in. Keyword and metadata joins are optional and produce
    warnings when their schemas are unavailable.

    The result retains full indexed paths, hierarchical tag arrays, automatic-tag
    state, and opaque flags/colors. An empty tag list with tags_available=False
    means unknown data; with True it means no assignments were found. These
    records are joined to scanner rows later by merge_browser_entries.
    """
    database.require("files", "file_id", "parent_id", "name", "file_type", "device_id")
    rows = [dict(row) for row in database.connection.execute(
        "SELECT * FROM files WHERE file_type IN (?, ?)", (PLUGIN_FILE_TYPE, "plug"),
    ) if parse_device_identifier(row["device_id"])]
    nodes = {row["file_id"]: row for row in rows}
    assignments = defaultdict(list)
    metadata = defaultdict(lambda: defaultdict(list))
    has_keywords = database.supports("keywords", "file_id", "keyw_id", "is_auto")
    has_metadata = (
        database.supports("metadata", "file_id", "key", "value_id")
        and database.supports("metadata_values", "id", "value")
    )
    if not has_keywords:
        warnings.append("Browser keyword schema unavailable; live_tags are unknown, not inferred.")
    if not has_metadata:
        warnings.append("Browser metadata schema unavailable; raw metadata cannot be exported.")
    # Freeze the plug-in IDs before adding keyword nodes to the same mapping.
    # Only plug-in owners receive keyword/metadata queries; ancestors are fetched next.
    for group in chunks(list(nodes)):
        placeholders = ",".join("?" for _ in group)
        if has_keywords:
            for row in database.connection.execute(
                "SELECT k.file_id AS owner_id, k.is_auto, kw.file_id, kw.parent_id, kw.name "
                "FROM keywords k JOIN files kw ON kw.file_id = k.keyw_id "
                f"WHERE k.file_id IN ({placeholders})", group,
            ):
                nodes[row["file_id"]] = dict(row)
                assignments[row["owner_id"]].append((row["file_id"], row["is_auto"]))
        if has_metadata:
            for row in database.connection.execute(
                "SELECT m.file_id, m.key, mv.value FROM metadata m "
                "JOIN metadata_values mv ON mv.id = m.value_id "
                f"WHERE m.file_id IN ({placeholders})", group,
            ):
                metadata[row["file_id"]][fourcc(row["key"])].append(row["value"])
    # Resolve the parent closure after both plug-ins and keyword leaves are known.
    # This reconstructs exact trees without scanning every file in Live's library.
    collect_ancestors(database, nodes)
    entries = []
    for row in rows:
        tags = []
        for keyword_id, is_auto in assignments[row["file_id"]]:
            path = node_path(keyword_id, nodes)
            if path and path[0] == "<keywords>":
                path = path[1:]
            tags.append({
                "path": path, "name": nodes[keyword_id]["name"],
                "is_auto": None if is_auto is None else bool(is_auto),
            })
        entries.append({
            "file_id": row["file_id"], "name": row["name"],
            "dev_identifier": row["device_id"],
            "browser_path": node_path(row["file_id"], nodes),
            "tags": sorted(tags, key=lambda tag: (tag["path"], str(tag["is_auto"]))),
            "tags_available": has_keywords,
            "metadata": dict(metadata[row["file_id"]]),
            "device_type": row.get("device_type"), "device_arch": row.get("device_arch"),
            "flags": row.get("flags"), "colors": row.get("colors"),
        })
    return entries


def merge_browser_entries(plugins, entries):
    """Attach browser evidence to every scanner row with the exact device ID.

    Both inputs are lists of record dictionaries. plugins and its nested lists
    are mutated in place; entries is read as source evidence. A browser-only device
    gets a new record, with a vendor fallback from the observed DvVP metadata value.
    No similar-name matching or vendor inference from folder spelling occurs.

    Every module/architecture row for an ID receives the browser information.
    Repeated paths/tags are consolidated within each record, while raw browser
    entries remain present for provenance and later inspection.
    """
    by_identity = defaultdict(list)
    for plugin in plugins:
        by_identity[plugin["dev_identifier"]].append(plugin)
    for entry in entries:
        identifier = entry["dev_identifier"]
        if identifier not in by_identity:
            # A browser-only entry is still evidence of a Live-known device. Keep its
            # unavailable scan facts unknown, using only the observed vendor metadata fallback.
            vendor_values = entry["metadata"].get("DvVP", [])
            vendor = vendor_values[0].split("::", 1)[-1] if vendor_values else None
            plugin = empty_plugin(identifier, entry["name"], vendor)
            plugins.append(plugin)
            by_identity[identifier].append(plugin)
        for plugin in by_identity[identifier]:
            plugin["browser_entries"].append(entry)
            if entry["browser_path"] not in plugin["live_browser_paths"]:
                plugin["live_browser_paths"].append(entry["browser_path"])
            for tag in entry["tags"]:
                if tag not in plugin["live_tags"]:
                    plugin["live_tags"].append(tag)


def au_identity(identifier):
    """Return an AU device's manufacturer/subtype/type as unsigned 32-bit values.

    Live's format-specific remainder contains three decimal components. Masking
    normalizes signed representations to the same bits used by bundle FourCCs.
    Non-AU identities or invalid triples return None, allowing lookup to remain
    unresolved rather than guessing from the display name.
    """
    parsed = parse_device_identifier(identifier)
    if not parsed or parsed[0] not in ("AU", "AUv3"):
        return None
    parts = parsed[2].split(":")
    if len(parts) != 3:
        return None
    try:
        return tuple(int(part) & 0xFFFFFFFF for part in parts)
    except ValueError:
        return None


def component_code(value):
    """Convert one bundle AudioComponents code to its unsigned 32-bit value.

    Integer codes are masked to 32 bits. Four-character strings are encoded with
    mac_roman and interpreted big-endian, matching au_identity's numeric tuples.
    Invalid shapes raise ValueError; unencodable strings can raise UnicodeEncodeError.
    index_au_bundles handles these as unusable component metadata.
    """
    if isinstance(value, int):
        return value & 0xFFFFFFFF
    if isinstance(value, str) and len(value) == 4:
        return int.from_bytes(value.encode("mac_roman"), "big")
    raise ValueError("Invalid AudioComponents four-character code")


def load_plist(path):
    """Read a bundle plist dictionary without executing any bundle code.

    Missing/unreadable/malformed plists and non-dictionary roots become an empty
    dictionary. Bundle metadata is optional enrichment; one bad installed bundle
    should not stop the catalog report. No error here proves a plug-in is absent.
    """
    try:
        with path.open("rb") as stream:
            value = plistlib.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def default_au_roots():
    """Return user, system-wide, and built-in macOS AU component folders.

    Non-macOS hosts get no default roots. This does not search /Applications for
    AUv3 extensions; main can add explicitly supplied roots or extension bundles.
    The folders are inspected only when unresolved AU catalog entries need them.
    """
    if sys.platform != "darwin":
        return []
    return [
        Path.home() / "Library/Audio/Plug-Ins/Components",
        Path("/Library/Audio/Plug-Ins/Components"), Path("/System/Library/Components"),
    ]


def iter_au_bundles(root):
    """Yield component/extension bundles while pruning each bundle's contents.

    A supplied .component or .appex is yielded directly. Directory roots are walked
    recursively; once a bundle directory is yielded it is removed from os.walk's
    mutable descent list. This avoids treating resources or nested executable
    contents as additional installations. Yield order within each directory is
    sorted for repeatability.
    """
    if root.suffix in (".component", ".appex"):
        yield root
        return
    for directory, names, _ in os.walk(root):
        for name in sorted(names):
            if Path(name).suffix in (".component", ".appex"):
                yield Path(directory) / name
                names.remove(name)


def index_au_bundles(roots, warnings):
    """Build an identity-to-candidates index from optional installed AU metadata.

    Roots can overlap; resolved bundle paths are visited only once. AudioComponents
    can be at the top level or inside AUv3 extension attributes. Invalid component
    entries are skipped, while a non-list component container adds a warning.
    One bundle can advertise several component identities, as shell plug-ins do.

    Candidates retain path, AU/AUv3 format, short/build versions, raw component
    version, and component name. This index does not add devices to the inventory:
    only existing Live identities can consume it during enrichment. Multiple
    candidates remain visible for ambiguity handling.
    """
    candidates = defaultdict(list)
    seen = set()
    for root in roots:
        root = Path(root).expanduser()
        if not root.exists():
            continue
        for bundle in iter_au_bundles(root):
            path = str(bundle.resolve())
            if path in seen:
                continue
            seen.add(path)
            info = load_plist(bundle / "Contents/Info.plist")
            extension = info.get("NSExtension", {})
            attributes = extension.get("NSExtensionAttributes", {}) if isinstance(extension, dict) else {}
            components = info.get("AudioComponents", attributes.get("AudioComponents", [])
                                  if isinstance(attributes, dict) else [])
            if not isinstance(components, list):
                warnings.append(f"Invalid AudioComponents metadata in {bundle}")
                continue
            for component in components:
                if not isinstance(component, dict):
                    continue
                try:
                    identity = tuple(component_code(component[key]) for key in ("manufacturer", "subtype", "type"))
                except (KeyError, ValueError, UnicodeEncodeError):
                    continue
                candidate = {
                    "path": path, "format": "AUv3" if bundle.suffix == ".appex" else "AU",
                    "bundle_version": info.get("CFBundleShortVersionString"),
                    "bundle_build": info.get("CFBundleVersion"),
                    "component_version": component.get("version"),
                    "component_name": component.get("name"),
                }
                if candidate not in candidates[identity]:
                    candidates[identity].append(candidate)
    return candidates


def local_path(path):
    """Return a host-compatible absolute path, or None when checks are unsafe.

    Drive-letter and UNC syntax identify Windows paths. A path for the other host
    family, a relative path, or a missing scalar remains unknown rather than being
    reported as a missing local file. No filename conversion between platforms is
    attempted. Returned paths have the user's home shorthand expanded.
    """
    if not isinstance(path, str) or not path:
        return None
    windows_path = bool(re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"))
    if windows_path != (sys.platform == "win32"):
        return None
    candidate = Path(path).expanduser()
    return candidate if candidate.is_absolute() else None


def enrich_paths_and_versions(plugins, au_bundles):
    """Fill missing path/version facts in place while preserving scanner evidence.

    For pathless AU records, only candidates with an exact component identity and
    matching AU versus AUv3 format are considered. Exactly one candidate supplies
    the path; zero or several candidates leave it unknown, with ambiguity retained.
    A recorded scanner path is never replaced by a guessed bundle path.

    Host-compatible paths receive an existence check. For any directory-backed
    record whose version is missing, CFBundleShortVersionString can provide a
    bundle-version fallback. A scanner version, even an older cached one, wins.
    These filesystem facts do not instantiate or establish loadability.
    """
    for plugin in plugins:
        if plugin["format"] in ("AU", "AUv3") and not plugin["path"]:
            candidates = [
                candidate for candidate in au_bundles.get(au_identity(plugin["dev_identifier"]), [])
                if candidate["format"] == plugin["format"]
            ]
            plugin["path_candidates"] = candidates
            # Exact identity can still be ambiguous across installed bundles. Picking a
            # newer version or similar name here would turn an observation into a guess.
            if len(candidates) == 1:
                plugin["path"] = candidates[0]["path"]
                plugin["path_source"] = "au_component_identity"
        path = local_path(plugin["path"])
        plugin["path_exists"] = path.exists() if path else None
        # Apply the bundle-version fallback only after respecting a recorded scanner
        # version. A bundle's short version can differ from the vendor-facing version.
        if plugin["version"] in (None, "") and path and path.is_dir():
            info = load_plist(path / "Contents/Info.plist")
            if info.get("CFBundleShortVersionString"):
                plugin["version"] = info["CFBundleShortVersionString"]
                plugin["version_source"] = "bundle_short_version"


def is_system_au(plugin):
    """Return whether an AU identity uses Apple's registered appl manufacturer.

    The component identity determines exclusion, not the displayed vendor/name.
    This can classify both AU and AUv3 records; malformed/non-AU IDs return False.
    """
    identity = au_identity(plugin["dev_identifier"])
    return identity is not None and identity[0] == int.from_bytes(b"appl", "big")


def creator_key(vendor):
    """Normalize a creator label for display grouping and ordering only.

    Known trailing company suffixes and case are folded so label variations can
    share a heading. Unknown vendors use a fixed display fallback. Device identity,
    raw vendor strings, and inventory filtering are not changed by this key.
    """
    return re.sub(
        r"(?:[,\s]+(?:inc\.?|llc|ltd\.?|gmbh|corp\.?))+$", "",
        (vendor or "Unknown creator").casefold(),
    ).strip()


def product_name(plugin):
    """Return a conservative display-group name without changing the raw record.

    Only records grouped under Waves lose recognized channel-layout suffixes such
    as (m), Mono, Stereo, or numeric layouts. Other release/name text remains, so
    this is a presentation convenience rather than a product or license identity.
    """
    name = plugin["name"] or "Unnamed plug-in"
    if creator_key(plugin["vendor"]) == "waves":
        name = re.sub(r"\s+\((?:m|s|m->s|\d+->\d+)\)$", "", name)
        name = re.sub(
            r"\s+(?:Mono|Stereo|Quad|\d+\.\d+(?:\.\d+)?)"
            r"(?:/(?:Mono|Stereo|Quad|\d+\.\d+(?:\.\d+)?))*$", "", name,
        )
    return name.strip()


def group_products(plugins):
    """Build manufacturer/name display groups and distinct text-report variants.

    Input records are read, not rewritten. Groups use creator_key plus a folded
    product_name; separate creators with the same title remain separate. Categories
    come from assigned Devices tag paths, with an explicit fallback when absent.

    Variants consolidate only identical device-ID/path/version combinations for
    text presentation, merging their tag/path lists. Underlying records, including
    architectures and duplicate scanner rows, stay available in each group and in
    JSON. Nested metadata outside copied tag/path lists is shared; consumers should
    treat these presentation objects as read-only.
    """
    groups = {}
    for plugin in plugins:
        name = product_name(plugin)
        key = (creator_key(plugin["vendor"]), name.casefold())
        group = groups.setdefault(key, {
            "name": name, "creators": set(), "records": [], "categories": set(),
        })
        group["creators"].add(plugin["vendor"] or "Unknown creator")
        group["records"].append(plugin)
        for tag in plugin["live_tags"]:
            if tag["path"] and tag["path"][0] == "Devices" and len(tag["path"]) > 1:
                group["categories"].add(tuple(tag["path"]))
    for group in groups.values():
        group["creators"] = sorted(group["creators"], key=str.casefold)
        if not group["categories"]:
            group["categories"] = {
                (record["live_category"] or "Uncategorized", "No Live Devices tag")
                for record in group["records"]
            }
        group["categories"] = sorted(group["categories"])
        # Create a presentation-only consolidation. Do not deduplicate the inventory
        # itself: several architecture rows or shell devices can legitimately share data.
        variants = {}
        for record in group["records"]:
            key = (record["dev_identifier"], record["path"], str(record["version"]))
            if key not in variants:
                variants[key] = dict(record)
                variants[key]["live_tags"] = list(record["live_tags"])
                variants[key]["live_browser_paths"] = list(record["live_browser_paths"])
            else:
                for field in ("live_tags", "live_browser_paths"):
                    for value in record[field]:
                        if value not in variants[key][field]:
                            variants[key][field].append(value)
        group["variants"] = sorted(variants.values(), key=lambda p: (
            p["format"], p["name"], p["path"] or "", str(p["version"]),
        ))
    return sorted(groups.values(), key=lambda group: (
        creator_key(group["creators"][0]), group["name"].casefold(),
    ))


def inventory_summary(plugins, excluded_system_au=0):
    """Count presentation groups, exact identities, installations, and raw rows.

    These totals answer different questions and are not license/package counts.
    Missing version/path fields count unknown scalars, not every nonexistent path.
    excluded_system_au is supplied by the caller for source-wide exclusion context;
    filtered summaries use the default zero and retain the original separately.
    """
    return {
        "named_plugin_groups": len(group_products(plugins)),
        "format_identities": len({p["dev_identifier"] for p in plugins}),
        "module_installations": len({(p["dev_identifier"], p["path"], str(p["version"])) for p in plugins}),
        "records": len(plugins), "excluded_system_au": excluded_system_au,
        "without_version": sum(p["version"] in (None, "") for p in plugins),
        "without_path": sum(not p["path"] for p in plugins),
        "without_browser_entry": sum(not p["browser_entries"] for p in plugins),
        "ambiguous_au_paths": sum(len(p["path_candidates"]) > 1 for p in plugins),
    }


def normalize_plugin_format(value):
    """Normalize a CLI format spelling or raise argparse.ArgumentTypeError.

    Accepted aliases map to the labels stored on inventory records, including
    AUv2 -> AU and VST2 -> VST. This function does not change the export-format
    option, which separately chooses JSON, text, CSV, or TSV.
    """
    formats = {"au": "AU", "auv2": "AU", "auv3": "AUv3",
               "vst": "VST", "vst2": "VST", "vst3": "VST3"}
    try:
        return formats[value.casefold()]
    except KeyError as error:
        raise argparse.ArgumentTypeError("choose AU, AUv3, VST (VST2), or VST3") from error


def filter_inventory(report, plugin_formats=(), manufacturers=(), path_statuses=()):
    """Return a filtered view with counts for matching complete records.

    Empty filter sequences return the original report object. Repeated values in
    one filter are alternatives; format, manufacturer, and path-status filters
    combine as requirements. Formats must already be canonical; manufacturer
    matching uses the raw vendor string as a case-insensitive substring.

    Filtered reports shallow-copy the outer mapping and reuse matching record
    objects, leaving the original list intact. Do not mutate shared nested records
    through the view. The original summary is retained as unfiltered_summary;
    the new summary is recomputed even for an empty successful match.
    """
    if not (plugin_formats or manufacturers or path_statuses):
        return report
    # The source inventory has already been enriched. Filtering complete records
    # keeps raw flags, tags, and provenance intact and avoids a second DB/filesystem pass.
    selected = []
    for plugin in report["plugins"]:
        if plugin_formats and plugin["format"] not in plugin_formats:
            continue
        if manufacturers and not any(
            name.casefold() in (plugin["vendor"] or "").casefold()
            for name in manufacturers
        ):
            continue
        # Keep uncheckable paths separate from checked failures. For example, a Windows
        # module path on macOS cannot be established as missing by this machine.
        if plugin["path_exists"] is None:
            path_status = "unknown"
        else:
            path_status = "existing" if plugin["path_exists"] else "missing"
        if path_statuses and path_status not in path_statuses:
            continue
        selected.append(plugin)
    return {
        **report,
        "filters": {"plugin_formats": list(plugin_formats),
                    "manufacturers": list(manufacturers),
                    "path_statuses": list(path_statuses)},
        "unfiltered_summary": report["summary"],
        "summary": inventory_summary(selected),
        "plugins": selected,
    }


def build_inventory(plugins_db, files_db, au_roots, warnings, include_system_au=False):
    """Assemble scanner, browser, and bundle evidence into a complete report.

    Source paths may be None; each absent optional source produces explicit
    warnings/unknown fields. An older browser database containing plugins can
    serve both roles. warnings is caller-owned and accumulates diagnostics.
    All opened databases and any temporary copies are closed before filesystem
    bundle enrichment begins.

    The sequence is identity-preserving joins, default Apple-AU exclusion,
    optional bundle enrichment, stable sorting, then summary/provenance creation.
    This does not apply user filters; main applies them to the completed inventory.
    Filesystem and unsupported-schema failures propagate to main's error boundary.
    """
    # Open each distinct source path once, including the older combined-DB case.
    # ExitStack closes all handles on success or on any mid-query exception.
    with ExitStack() as stack:
        databases = {}
        for path in (plugins_db, files_db):
            if path and path not in databases:
                databases[path] = stack.enter_context(closing(LiveDatabase(path)))
        browser = databases.get(files_db)
        scanner = databases.get(plugins_db)
        if scanner is None and browser and "plugins" in browser.schema:
            scanner = browser
        plugins = read_scan_plugins(scanner) if scanner else []
        if scanner is None:
            warnings.append("Scan cache unavailable; scanner versions and module paths are unknown.")
        if browser:
            merge_browser_entries(plugins, read_browser_plugins(browser, warnings))
        else:
            warnings.append("Browser database unavailable; Live tags and browser paths are unknown.")
        sources = {"plugins_db": str(scanner.path) if scanner else None,
                   "files_db": str(browser.path) if browser else None,
                   "read_modes": {"plugins_db": scanner.read_mode if scanner else None,
                                  "files_db": browser.read_mode if browser else None}}
    # Source transactions have ended. Filesystem enrichment below cannot extend a
    # Live database read transaction while walking installed component directories.
    excluded_system_au = 0
    if not include_system_au:
        excluded_system_au = sum(is_system_au(plugin) for plugin in plugins)
        plugins = [plugin for plugin in plugins if not is_system_au(plugin)]
    # Bundle discovery is demand-driven: VST-only inventories or fully resolved
    # AU catalogs avoid a directory walk. Discovery can enrich only indexed devices.
    au_bundles = index_au_bundles(au_roots, warnings) if any(
        p["format"] in ("AU", "AUv3") and not p["path"] for p in plugins
    ) else {}
    enrich_paths_and_versions(plugins, au_bundles)
    for plugin in plugins:
        plugin["live_tags"].sort(key=lambda tag: (tag["path"], str(tag["is_auto"])))
        plugin["live_browser_paths"].sort()
        plugin["path_candidates"].sort(key=lambda candidate: candidate["path"])
    # Deterministic ordering keeps equivalent catalogs readable across exports.
    # Sort after enrichment because path/vendor facts may now be more complete.
    plugins.sort(key=lambda p: (
        (p["vendor"] or "").casefold(), (p["name"] or "").casefold(),
        p["format"], p["path"] or "", str(p["plugin_id"]),
    ))
    return {
        "tool_version": SCRIPT_VERSION,
        "computer": platform.node(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sources": sources,
        "scope": "AU/VST/VST3 devices indexed by Live; includes cached and disabled entries; "
                 + ("includes system Apple AUs" if include_system_au else "excludes system Apple AUs"),
        "summary": inventory_summary(plugins, excluded_system_au),
        "warnings": warnings, "plugins": plugins,
    }


def write_text_report(report, stream, summary_only=False):
    """Write a manufacturer-oriented view, or only its summary, to a text stream.

    The report normally comes from build_inventory/filter_inventory. Grouping is
    recomputed for presentation and never replaces the report's raw records.
    Counts, warnings, and active filters precede optional manufacturer sections.
    summary_only returns before detailed variants, while retaining source context.
    The caller owns and closes the stream.
    """
    title = "ABLETON LIVE - PLUG-IN INVENTORY BY MANUFACTURER"
    stream.write(title + "\n" + "=" * len(title) + "\n\n")
    stream.write(f"Computer: {report.get('computer', 'Unknown')}\n")
    if report.get("live_version"):
        stream.write(f"Live version: {report['live_version']}\n")
    if report.get("scan_completed_at"):
        stream.write(f"Live scan completed: {report['scan_completed_at']}\n")
    stream.write(f"Exported (UTC): {report['generated_at']}\n")
    summary = report["summary"]
    products = group_products(report["plugins"])
    if "filters" in report:
        stream.write("Filters: " + "; ".join(
            f"{name}: {', '.join(values)}"
            for name, values in report["filters"].items() if values
        ) + "\n")
        stream.write(f"Matched {summary['records']} of {report['unfiltered_summary']['records']} records.\n")
    stream.write(f"Named plug-in groups: {len(products)}\n")
    if not summary_only:
        stream.write("Formats, duplicate scan paths, and Waves channel variants are grouped underneath each name.\n")
        stream.write("Groups use creator and display name; separate release names remain separate.\n")
    formats = defaultdict(set)
    for plugin in report["plugins"]:
        formats[plugin["format"]].add(plugin["dev_identifier"])
    stream.write("Format identities (including channel variants): " + ", ".join(
        f"{name}: {len(identities)}" for name, identities in sorted(formats.items())
    ) + "\n")
    stream.write(f"Underlying database records: {summary['records']} (includes overlapping scan entries)\n")
    if summary.get("excluded_system_au"):
        stream.write(f"Built-in Apple Audio Units excluded: {summary['excluded_system_au']}\n")
    stream.write(f"Unknown versions: {summary['without_version']} | Unknown paths: {summary['without_path']}\n")
    if not summary_only:
        stream.write("\nOrder: manufacturer, then plug-in name, like All Plug-ins.\n")
        stream.write("Live's original categories and tag hierarchies are listed with each variant.\n")
    stream.write("Cached and disabled entries are retained; this inventory does not test loadability.\n")
    for warning in report["warnings"]:
        stream.write(f"Note: {warning}\n")
    for note in report.get("catalog_notes", []):
        stream.write(f"Note: {note}\n")
    # Summary-only changes the written view, not how the inventory was collected.
    # Returning here suppresses detailed manufacturer sections without losing counts.
    if summary_only:
        return
    manufacturers = defaultdict(list)
    for product in products:
        manufacturers[creator_key(product["creators"][0])].append(product)
    stream.write("\nMANUFACTURERS\n-------------\n")
    for products in manufacturers.values():
        noun = "group" if len(products) == 1 else "groups"
        stream.write(f"  {products[0]['creators'][0]}: {len(products)} named {noun}\n")
    for products in manufacturers.values():
        noun = "group" if len(products) == 1 else "groups"
        heading = f"{products[0]['creators'][0]} ({len(products)} named {noun})"
        stream.write("\n\n" + heading + "\n" + "=" * len(heading) + "\n")
        for product in products:
            stream.write(f"\n  {product['name']}\n")
            if len(product["creators"]) > 1:
                stream.write("    Creator labels: " + ", ".join(product["creators"]) + "\n")
            for plugin in product["variants"]:
                write_text_variant(plugin, stream)
    stream.write("\n")


def write_text_variant(plugin, stream):
    """Describe one grouped device/path/version variant without guessing state.

    Version provenance is labeled when it comes from bundle metadata. A checked
    missing path and an explicit disabled record/domain are shown as observations;
    unknown path status does not imply missing. Empty tags are labeled None assigned
    only when browser tag data was available, otherwise Unknown. Ambiguous AU
    candidates remain listed rather than choosing a preferred installation.
    """
    stream.write(f"\n    {plugin['name']} [{plugin['format']}]\n")
    version = plugin["version"] if plugin["version"] not in (None, "") else "Unknown"
    if plugin["version_source"] == "bundle_short_version":
        version = f"{version} (bundle metadata)"
    stream.write(f"      Version: {version}\n")
    stream.write(f"      Path:    {plugin['path'] or 'Unknown'}\n")
    stream.write(f"      Live type: {plugin['live_category'] or 'Unknown'}\n")
    if plugin["path_exists"] is False:
        stream.write("      Status:  Recorded module path was not found on disk\n")
    if plugin["enabled"] == 0 or (plugin["domains"] and all(
        domain.get("enabled") == 0 for domain in plugin["domains"]
    )):
        stream.write("      Status:  Plug-in or scan source disabled in Live\n")
    for path in plugin["live_browser_paths"]:
        stream.write("      Browser: " + " > ".join(path) + "\n")
    if plugin["live_tags"]:
        stream.write("      Live tags:\n")
        for tag in plugin["live_tags"]:
            suffix = " (auto)" if tag["is_auto"] else ""
            stream.write("        " + " > ".join(tag["path"]) + suffix + "\n")
    else:
        known = plugin["browser_entries"] and all(
            entry["tags_available"] for entry in plugin["browser_entries"]
        )
        stream.write("      Live tags: " + ("None assigned" if known else "Unknown") + "\n")
    if plugin["scan_subcategories"]:
        stream.write(f"      Scan categories: {plugin['scan_subcategories']}\n")
    if len(plugin["path_candidates"]) > 1:
        stream.write("      Multiple installed bundles share this AU identity:\n")
        for candidate in plugin["path_candidates"]:
            stream.write(f"        {candidate['path']} (bundle version: {candidate['bundle_version'] or 'Unknown'})\n")


def write_report(report, stream, output_format, summary_only=False):
    """Serialize one report to an already-open text stream.

    output_format is a validated JSON/text/CSV/TSV label. JSON preserves nested
    metadata; summary_only omits its plugins key. Text delegates to the grouped
    formatter. Delimited formats keep one row per selected record, encode nested
    lists/dictionaries as JSON cells, and let csv quote names/separators safely.
    CSV/TSV null scalar values become blank cells. The CLI disallows summary-only
    for those row-oriented formats; this helper expects that validation upstream.
    """
    if output_format == "txt":
        write_text_report(report, stream, summary_only=summary_only)
        return
    if output_format == "json":
        payload = (
            {key: value for key, value in report.items() if key != "plugins"}
            if summary_only else report
        )
        json.dump(payload, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        return
    writer = csv.DictWriter(stream, CSV_FIELDS, delimiter="\t" if output_format == "tsv" else ",")
    writer.writeheader()
    for plugin in report.get("plugins", []):
        writer.writerow({
            key: json.dumps(plugin[key], ensure_ascii=False)
            if isinstance(plugin[key], (list, dict)) else plugin[key]
            for key in CSV_FIELDS
        })


def save_report(report, output, output_format, source_paths, summary_only=False):
    """Write stdout or atomically replace a destination outside source DB folders.

    The '-' sentinel writes directly to stdout, which is not atomic. File output
    resolves paths before rejecting every location within either source database's
    parent directory, including paths aliased through symlinks. The destination
    parent must already exist; this function does not create directories.

    A same-directory temporary file receives the complete serialization before
    replace publishes it. finally removes an unfinished temporary file on errors.
    This protects readers from partial replacement but does not add fsync-based
    crash durability. Source database contents are never export destinations.
    """
    # The CLI keeps progress on stderr so piping stdout to a JSON consumer is safe.
    # A stream cannot use the file-replacement transaction below.
    if output == "-":
        write_report(report, sys.stdout, output_format, summary_only=summary_only)
        return
    destination = Path(output).expanduser().resolve()
    if any(destination.is_relative_to(path.parent) for path in source_paths if path):
        raise InventoryError("Choose an output outside Live's database directory.")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=destination.parent,
            prefix=".plugin-inventory-", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            write_report(report, stream, output_format, summary_only=summary_only)
        # Publish only after the writer has closed successfully. The same-directory
        # rename keeps an existing export intact if serialization fails first.
        temporary.replace(destination)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def main(argv=None):
    """Run argument validation, catalog extraction, filtering, and report output.

    argv=None uses process arguments; a supplied sequence supports direct callers.
    argparse handles help/usage and raises SystemExit with status 0 or 2. On a
    normal run this returns 0 after writing the export, or 1 after an expected
    input/schema/filesystem/serialization error is printed on stderr.

    Validate filter combinations before touching databases. Select sources, then
    choose schema inspection or full extraction; apply filters only to inventory
    reports. save_report publishes the result before progress/warnings are printed.
    When output is '-', stdout therefore contains only the requested report.
    The module guard converts this return value into the process exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--database-dir", type=Path, default=default_database_dir(),
                        help="Live Database folder; defaults to this user's macOS/Windows location")
    parser.add_argument("--plugins-db", type=Path, help="Explicit scan cache (or older combined DB)")
    parser.add_argument("--files-db", type=Path, help="Explicit browser database for Live categories/tags")
    parser.add_argument("--au-root", type=Path, action="append", default=[],
                        help="Additional AU folder, .component, or .appex bundle; repeatable")
    parser.add_argument("--output", default="plugins.json", help="Export path, or - for stdout")
    parser.add_argument("--format", choices=("json", "csv", "tsv", "txt"),
                        help="Defaults to the output extension, otherwise JSON")
    parser.add_argument("--plugin-format", action="append", type=normalize_plugin_format,
                        choices=("AU", "AUv3", "VST", "VST3"), default=[],
                        help="Keep this plug-in format; repeatable; also accepts AUv2/VST2")
    parser.add_argument("--manufacturer", action="append", default=[],
                        help="Keep a case-insensitive manufacturer substring; repeatable")
    parser.add_argument("--path-status", action="append", default=[],
                        choices=("existing", "missing", "unknown"),
                        help="Keep this path status; repeatable; unknown includes foreign paths")
    parser.add_argument("--summary-only", action="store_true",
                        help="Write counts and source metadata without plug-in rows (JSON/text)")
    parser.add_argument("--require-browser", action="store_true",
                        help="Fail if the browser database or keyword schema is unavailable")
    parser.add_argument("--include-system-au", action="store_true",
                        help="Include built-in Apple Audio Units in addition to third-party plug-ins")
    parser.add_argument("--inspect-schema", action="store_true",
                        help="Export table/column diagnostics as JSON instead of plug-ins")
    # Argument/combination failures are usage errors (2), separate from runtime
    # catalog errors (1). Reject incompatible output shapes before reading sources.
    args = parser.parse_args(argv)
    if any(not name.strip() for name in args.manufacturer):
        parser.error("--manufacturer must contain a non-blank name")
    if args.inspect_schema and (args.plugin_format or args.manufacturer or args.path_status or args.summary_only):
        parser.error("inventory filters and --summary-only cannot be combined with --inspect-schema")
    output_format = args.format or Path(args.output).suffix.lstrip(".").lower()
    if output_format not in ("json", "csv", "tsv", "txt"):
        output_format = "json"
    if args.summary_only and output_format not in ("json", "txt"):
        parser.error("--summary-only requires JSON or text output")
    warnings = []
    try:
        directory = args.database_dir.expanduser().resolve()
        plugins_db = select_database(directory, "Live-plugins-*.db", args.plugins_db, warnings)
        files_db = select_database(directory, "Live-files-*.db", args.files_db, warnings)
        if not plugins_db and not files_db:
            raise InventoryError(
                f"No Live databases found in {directory}. Run on the Live computer after a "
                "plug-in scan, or supply --database-dir / --plugins-db / --files-db."
            )
        # Schema diagnostics are a separate payload and intentionally do not require
        # recognized plug-in tables. Unknown future schemas must remain inspectable.
        if args.inspect_schema:
            report = {"databases": []}
            for path in dict.fromkeys(p for p in (plugins_db, files_db) if p):
                with closing(LiveDatabase(path)) as database:
                    report["databases"].append(database.describe())
            output_format = "json"
        else:
            if args.require_browser:
                if not files_db:
                    raise InventoryError("--require-browser needs a Live-files database.")
                with closing(LiveDatabase(files_db)) as database:
                    database.require("keywords", "file_id", "keyw_id", "is_auto")
            report = build_inventory(
                plugins_db, files_db, default_au_roots() + args.au_root, warnings,
                include_system_au=args.include_system_au,
            )
            report = filter_inventory(report, args.plugin_format, args.manufacturer, args.path_status)
        # Writing succeeds before a completion is announced. An empty filtered match
        # is still a valid completed report; unavailable metadata remains explicit.
        save_report(report, args.output, output_format, (plugins_db, files_db), args.summary_only)
        for warning in warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        if not args.inspect_schema:
            print(f"Exported {report['summary']['records']} plug-in records to {args.output}.", file=sys.stderr)
            print(
                f"Unknown versions: {report['summary']['without_version']}; "
                f"unknown paths: {report['summary']['without_path']}; "
                f"without browser entries: {report['summary']['without_browser_entry']}.",
                file=sys.stderr,
            )
        return 0
    except (InventoryError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
