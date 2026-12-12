#!/usr/bin/env python3
"""Exercise capture limits and save races independently of compiler speed."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost import mcp_query as queries
from tools.selfhost.client import Reply, WorkerLimit


class Snapshots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.manifest = self.root / "mognitio.toml"
        self.manifest.write_bytes(b'[project]\nname="app"\nroot_namespace="App"\n')
        (self.root / "src").mkdir()
        self.entry = self.root / "src/app.mgn"
        self.entry.write_bytes(b"namespace App;\r\n")
        self.build = "a" * 64

    def error(self, code, function, *args):
        with self.assertRaises(queries.ToolError) as raised:
            function(*args)
        self.assertEqual(raised.exception.code, code)

    def inspect(self):
        return queries.query(self.fd, "compiler", self.build, "project.inspect", {})

    def test_generation_does_not_depend_on_location_or_time(self):
        first = queries.capture(self.fd, self.build)
        self.entry.write_bytes(self.entry.read_bytes())
        (self.root / "src/readme").write_bytes(b"other")
        self.assertEqual(queries.capture(self.fd, self.build).digest, first.digest)
        self.assertNotEqual(queries.capture(self.fd, "b" * 64).digest, first.digest)
        self.manifest.write_bytes(self.manifest.read_bytes() + b"# comment\n")
        self.assertNotEqual(queries.capture(self.fd, self.build).digest, first.digest)

    def test_compiler_gets_only_frozen_inputs(self):
        def query(compiler, build, profile, **kwargs):
            root = kwargs["path"].parent
            self.assertNotEqual(root, self.root)
            self.assertEqual(profile, "inspect")
            self.assertEqual({p.name for p in root.rglob("*")}, {"src", "app.mgn", "mognitio.toml"})
            copy = root / "src/app.mgn"
            original = self.entry.read_bytes()
            self.entry.write_bytes(b"namespace Other;\n")
            self.assertEqual(copy.read_bytes(), original)
            return Reply("analysis", ("checked", "P", "app", "App"))
        (self.root / "src/secret").write_text("ignored")
        with patch.object(queries, "request", query):
            self.error("snapshot_changed", self.inspect)

    def test_addition_deletion_replacement_and_aba(self):
        def change_source():
            source = self.entry.read_bytes()
            self.entry.write_text("changed")
            self.entry.write_bytes(source)
        def replace():
            other = self.root / "other"
            other.write_bytes(self.entry.read_bytes())
            other.replace(self.entry)
        extra = self.root / "src/more.mgn"
        for action in (change_source, replace, lambda: extra.write_text(""), extra.unlink, self.manifest.unlink):
            def query(*args, **kwargs):
                action()
                return Reply("analysis", ("checked", "P", "app", "App"))
            with patch.object(queries, "request", query):
                self.error("snapshot_changed", self.inspect)

    def test_no_fallback_on_incomplete_or_invalid_response(self):
        for failure, code in ((WorkerLimit(), "limit_exceeded"), (TimeoutError(), "limit_exceeded"),
                              (queries.WorkerError(), "analysis_failed")):
            with patch.object(queries, "request", side_effect=failure):
                self.error(code, self.inspect)
        with patch.object(queries, "request", return_value=Reply("analysis", ("partial",))):
            self.error("analysis_failed", queries.query, self.fd, "compiler", self.build, "diagnostic.list", {})
        point = {"path": "src/app.mgn", "position": {"line": 0, "character": 0}}
        with patch.object(queries, "request", return_value=Reply("analysis", ("partial",))):
            self.error("analysis_incomplete", queries.query, self.fd, "compiler", self.build, "type.describe", point)

    def test_limits_and_non_source_links(self):
        link = self.root / "src/not-a-source"
        link.symlink_to(self.root)
        self.error("project_invalid", queries.capture, self.fd, self.build)
        link.unlink()
        self.entry.write_bytes(b"a" * queries.SOURCE_BYTES)
        queries.capture(self.fd, self.build)
        with self.entry.open("ab") as stream:
            stream.write(b"b")
        self.error("limit_exceeded", queries.capture, self.fd, self.build)
        self.entry.write_bytes(b"")
        with patch.object(queries, "SOURCE_COUNT", 1):
            queries.capture(self.fd, self.build)
            (self.root / "src/more.mgn").write_bytes(b"")
            self.error("limit_exceeded", queries.capture, self.fd, self.build)

    def test_utf16_round_trip(self):
        raw = "🍎x\r\né\nz\r".encode()
        for line, column, byte in [(0, 0, 0), (0, 2, 4), (0, 3, 5), (1, 0, 7), (1, 1, 9), (2, 0, 10), (3, 0, 12)]:
            position = {"line": line, "character": column}
            self.assertEqual(queries.byte_position(raw, position), byte)
            span = ("file", byte, byte)
            self.assertEqual(queries.locations({"file": raw}, [span])[span]["range"]["start"], position)
        for line, column in [(0, 1), (0, 4), (1, 2), (4, 0)]:
            self.error("invalid_argument", queries.byte_position, raw, {"line": line, "character": column})


if __name__ == "__main__":
    unittest.main()
