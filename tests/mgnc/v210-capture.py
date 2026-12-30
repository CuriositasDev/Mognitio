#!/usr/bin/env python3
"""Force saved-input races at the filesystem and worker boundaries."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost import mcp_query as queries
from tools.selfhost.client import Reply
from tools.selfhost.mcp_server import SCHEMAS


class Capture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        (self.root / "mognitio.toml").write_bytes(b"[project]\n")
        (self.root / "src").mkdir()
        self.source = self.root / "src/main.mgn"
        self.source.write_bytes(b"namespace Main;\n")
        self.snapshot = self.capture()

    def capture(self):
        return queries.capture(self.fd, "build")

    def check_error(self, expected, function, *args):
        with self.assertRaises(queries.ToolError) as raised:
            function(*args)
        self.assertEqual(raised.exception.code, expected)

    def replace(self):
        other = self.root / "other"
        other.write_bytes(self.source.read_bytes())
        other.replace(self.source)

    def test_all_operations_detect_first_capture_changes(self):
        for name in SCHEMAS:
            for step in ("stat", "open", "fdopen"):
                for mutation in ("rename", "unlink", "replace"):
                    with self.subTest(name=name, step=step, mutation=mutation):
                        old = getattr(os, step)
                        moved = self.root / "moved"
                        altered = False

                        def change(leaf, *args, **kwargs):
                            nonlocal altered
                            target = (os.path.samestat(os.fstat(leaf), self.source.stat())
                                      if step == "fdopen" else leaf == "main.mgn")
                            if target and not altered:
                                altered = True
                                if mutation == "replace":
                                    self.replace()
                                elif mutation == "rename":
                                    self.source.rename(moved)
                                else:
                                    self.source.unlink()
                            return old(leaf, *args, **kwargs)

                        with patch.object(os, step, change), patch.object(queries, "analyze") as analyze:
                            self.check_error("snapshot_changed", queries.query, self.fd, "compiler", "build", name, {})
                            analyze.assert_not_called()
                        self.assertTrue(altered)
                        if mutation == "rename":
                            moved.rename(self.source)
                        elif mutation == "unlink":
                            self.source.write_bytes(self.snapshot.files["src/main.mgn"])
                        self.assertEqual(self.capture().digest, self.snapshot.digest)

    def test_stable_failures_and_limit_do_not_imply_change(self):
        original = os.open

        def deny(leaf, *args, **kwargs):
            if leaf == "main.mgn":
                raise PermissionError()
            return original(leaf, *args, **kwargs)

        with patch.object(os, "open", deny):
            self.check_error("project_invalid", self.capture)
        self.check_error("limit_exceeded", lambda: queries.capture(self.fd, "build", deadline=0))
        with patch.object(queries, "capture", side_effect=[self.snapshot, queries.ToolError("limit_exceeded")]):
            with patch.object(queries, "analyze", return_value=({}, True, False)):
                self.check_error("limit_exceeded", queries.query, self.fd, "compiler", "build", "project.inspect", {})
        (self.root / "mognitio.toml").unlink()
        self.check_error("project_invalid", self.capture)

    def test_inventory_before_opening_sources(self):
        os.link(self.source, self.source.with_name("other.mgn"))
        with patch.object(os, "fdopen", side_effect=AssertionError("read before duplicate check")):
            self.check_error("project_invalid", self.capture)

    def test_final_check_discards_results_and_errors(self):
        for name in SCHEMAS:
            for error in (None, queries.WorkerError()):
                def analyze(*args, **kwargs):
                    self.replace()
                    if error is not None:
                        raise error
                    return {}, True, False

                with self.subTest(name=name, error=error), patch.object(queries, "analyze", analyze):
                    self.check_error("snapshot_changed", queries.query, self.fd, "compiler", "build", name, {})
                    self.assertEqual(self.capture().digest, self.snapshot.digest)

    def test_directory_substitution_and_invalid_names_between_captures(self):
        original = self.root / "src"
        moved = self.root / "moved"
        for action in ("move", "link", "invalid"):
            def analyze(*args, **kwargs):
                if action == "invalid":
                    (original / os.fsdecode(b"bad\xff.txt")).touch()
                else:
                    original.rename(moved)
                    if action == "link":
                        original.symlink_to(moved)
                    else:
                        original.mkdir()
                        (moved / "main.mgn").rename(self.source)
                return {}, True, False

            with self.subTest(action=action), patch.object(queries, "analyze", analyze):
                self.check_error("snapshot_changed", queries.query, self.fd, "compiler", "build", "project.inspect", {})
            if action == "move":
                moved.rmdir()
                self.assertEqual(self.capture().digest, self.snapshot.digest)
            else:
                self.check_error("project_invalid", self.capture)
                if action == "link":
                    original.unlink()
                    moved.rename(original)

    def test_inspection_and_index_share_copy_and_deadline(self):
        calls = []
        now = 100

        def request(compiler, build, profile, **kwargs):
            nonlocal now
            calls.append((profile, kwargs["path"], kwargs["timeout"]))
            now += 2
            if profile == "inspect":
                return Reply("analysis", ("checked", "P", "main", "Main"))
            return Reply("analysis", ("partial",))

        point = {"path": "src/main.mgn", "position": {"line": 0, "character": 0}}
        with patch.object(queries, "request", request), patch.object(queries.time, "monotonic", lambda: now):
            self.check_error("analysis_incomplete", queries.query, self.fd, "compiler", "build", "type.describe", point)
        self.assertEqual([c[0] for c in calls], ["inspect", "index"])
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertNotEqual(calls[0][1].parent, self.root)
        self.assertEqual(calls[0][2] - calls[1][2], 2)


if __name__ == "__main__":
    unittest.main()
