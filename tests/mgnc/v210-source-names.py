#!/usr/bin/env python3
"""Regress source-name capture, protocol spelling, and discovery recovery."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/lsp"))
import snapshot
from server import Server
from tools.selfhost import mcp_query, mcp_server
from tools.selfhost import analysis
from tools.selfhost.analysis import snapshot_file
from tools.selfhost.client import Reply


class SourceNames(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="source-names-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "src").mkdir()
        (self.root / "mognitio.toml").write_text('[project]\nname="sample"\nroot_namespace="Sample"\n')
        self.good = self.root / "src/main.mgn"
        self.good.write_text("namespace Sample;\n")
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)

    def test_syntax_recovery_prioritizes_open_text_and_preserves_input_errors(self):
        opened = self.good.with_name("z.mgn")
        opened.write_text("namespace Sample;\n")
        current = snapshot.discover(str(self.root), {snapshot.uri_from_path(opened): {"text": "edited"}})
        calls = []

        def request(compiler, build, profile, **kwargs):
            calls.append((profile, kwargs["timeout"]))
            if profile == "analysis":
                return Reply("diagnostic", ("2", str(kwargs["path"]), "manifest", "hash mismatch",
                                            "1", "0", "1", "1", "1", "", "", ""))
            if len(calls) == 2:
                self.assertEqual((kwargs["path"] / "000.mgn").read_text(), "edited")
                return Reply("analysis", ("syntax", "F", "0", "000.mgn", "T", "0", "0", "6", "1", "0"))
            raise TimeoutError()

        with patch.object(analysis, "request", request):
            result = analysis.analyze("compiler", "build", 1, self.root / "job", current)
        self.assertEqual([name for name, _ in calls], ["analysis", "syntax-batch", "syntax-batch"])
        self.assertGreater(calls[0][1], calls[1][1])
        self.assertGreaterEqual(calls[1][1], calls[2][1])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["diagnostics"][0]["path"], "mognitio.toml")
        self.assertEqual(result["tokens"], {"src/z.mgn": [[0, 6, 1, 0]], "src/main.mgn": []})

    def test_extension_only_and_distinct_backslash_paths(self):
        values = {"src/.mgn": "namespace Dot;", "src/a\\b.mgn": "namespace Literal;",
                  "src/a/b.mgn": "namespace Nested;"}
        for name, text in values.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        lsp = snapshot.discover(str(self.root), {})["sources"]
        mcp = mcp_query.capture(self.fd, "build").files
        for name, text in values.items():
            self.assertEqual(lsp[name], text)
            self.assertEqual(mcp[name], text.encode())
            self.assertTrue(mcp_server.path_in_scope(name))
            uri = snapshot.uri_from_path(self.root / name)
            self.assertEqual(snapshot.path_from_uri(uri), str(self.root / name))
        destination = self.root / "copy"
        for name, text in values.items():
            path = snapshot_file(destination, name, text)
            self.assertEqual(Path(path).read_text(), text)
        for name in ("/src/a.mgn", "src/../a.mgn", "src//a.mgn", "src/./a.mgn", "src/", "src/a\0.mgn", "src/\udcff.mgn"):
            self.assertFalse(mcp_server.path_in_scope(name), repr(name))

    def test_protocol_path_spelling_is_exact(self):
        names = ["src/a\\b.mgn", "src/a/b.mgn"]
        for name in names:
            self.assertTrue(mcp_server.path_in_scope(name))
            location = {"path": name, "range": {
                "start": {"line": 0, "character": 0},
                "end": {"line": 0, "character": 1}}}
            self.assertEqual(mcp_server.location(location), location)
            self.assertEqual(json.loads(mcp_server.encode(location))["path"], name)
        for uri in ("file:///invalid%ff.mgn", "file:///invalid\udcff.mgn"):
            with self.assertRaises(snapshot.InputError):
                snapshot.path_from_uri(uri)

    def test_invalid_names_all_entry_kinds_and_recovery(self):
        for leaf, directory in ((b"bad\xff", True), (b"bad\xff.txt", False), (b"bad\xff.mgn", False)):
            with self.subTest(leaf=leaf):
                path = os.fsencode(self.root / "src") + b"/" + leaf
                if directory:
                    os.mkdir(path)
                else:
                    with open(path, "wb") as stream:
                        stream.write(b"namespace Bad;")
                with self.assertRaises(snapshot.InputError) as error:
                    snapshot.discover(str(self.root), {})
                self.assertNotIn("\udcff", str(error.exception))
                with self.assertRaises(mcp_query.ToolError) as error:
                    mcp_query.capture(self.fd, "build")
                self.assertEqual(error.exception.code, "project_invalid")
                os.rename(path, os.fsencode(self.root / "src") + b"/fixed" + (b"" if directory else b".txt"))
                self.assertIn("src/main.mgn", snapshot.discover(str(self.root), {})["sources"])
                self.assertIn("src/main.mgn", mcp_query.capture(self.fd, "build").files)
                # Reuse a different valid spelling on the next iteration.
                if directory:
                    os.rename(self.root / "src/fixed", self.root / "src/recovered-dir")
                else:
                    os.rename(self.root / "src/fixed.txt", self.root / ("recovered-" + leaf.hex()))

    def test_discovery_failure_uses_current_text_and_next_generation(self):
        bad = os.fsencode(self.root / "src") + b"/invalid\xff.txt"
        with open(bad, "wb") as stream:
            stream.write(b"")
        server = Server.__new__(Server)
        server.root, server.documents = str(self.root), {
            snapshot.uri_from_path(self.good): {"version": 7, "text": "namespace Edited;"}}
        server.state, server.dirty, server.retiring, server.prepared = "running", True, [], None
        server.log = lambda message: None
        notifications = []
        server.notify = lambda method, value: notifications.append((method, value))
        Server.run_analysis(server)
        self.assertIsNone(server.prepared["root"])
        self.assertEqual(list(server.prepared["sources"].values()), ["namespace Edited;"])
        self.assertTrue(notifications)
        os.rename(bad, self.root / "src/valid.txt")
        server.prepared = None
        Server.run_analysis(server)
        self.assertEqual(server.prepared["root"], str(self.root))
        self.assertEqual(server.prepared["sources"]["src/main.mgn"], "namespace Edited;")

    def test_duplicates_precede_source_decoding(self):
        self.good.write_bytes(b"\xff")
        os.link(self.good, self.root / "src/z.mgn")
        with self.assertRaisesRegex(snapshot.InputError, "Duplicate physical input"):
            snapshot.discover(str(self.root), {})
        with self.assertRaises(mcp_query.ToolError) as error:
            mcp_query.capture(self.fd, "build")
        self.assertEqual(error.exception.code, "project_invalid")

    def test_manifest_is_an_input_identity(self):
        os.link(self.root / "mognitio.toml", self.root / "src/manifest.mgn")
        with self.assertRaisesRegex(snapshot.InputError, "Duplicate physical input"):
            snapshot.discover(str(self.root), {})


if __name__ == "__main__":
    unittest.main()
