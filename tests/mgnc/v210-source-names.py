#!/usr/bin/env python3
"""Regress source-name capture, protocol spelling, and discovery recovery."""
import json
import os
import queue
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/lsp"))
import snapshot
from server import Server
from projection import diagnostics_steps
from tools.selfhost import mcp_query, mcp_server
from tools.selfhost import analysis
from tools.selfhost.analysis import snapshot_file, source_offsets
from tools.selfhost.client import Reply
from tools.selfhost.language_server import NativeServer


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
        self.assertTrue(result["timed_out"])
        self.assertFalse(result.get("truncated"))
        self.assertFalse(result["complete"])
        self.assertEqual(result["diagnostics"][0]["path"], "mognitio.toml")
        self.assertEqual(result["tokens"], {"src/z.mgn": [[0, 6, 1, 0]], "src/main.mgn": []})

    @staticmethod
    def project_messages(current, result):
        steps = diagnostics_steps(current, result)
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def test_unavailable_document_clears_stale_results_without_an_empty_worker(self):
        uri = self.good.as_uri()
        for root in (str(self.root), None):
            with self.subTest(root=root):
                server = Server.__new__(Server)
                server.root, server.state, server.generation = root, "running", 2
                server.documents = {uri: {"version": 2, "text": None}}
                server.dirty, server.prepared, server.retiring = True, None, []
                server.published, server.refresh = {uri}, False
                server.token_cache = {uri: [1]}
                server.send = Mock()
                server.start_worker = Mock(side_effect=AssertionError("empty syntax worker"))
                server.run_analysis()
                server.run_analysis()
                server.advance_projection()
                server.start_worker.assert_not_called()
                self.assertFalse(server.dirty)
                self.assertEqual(server.token_cache, {})
                self.assertFalse(server.result["tokens"])
                messages = [c.args[0] for c in server.send.call_args_list]
                self.assertIn("window/showMessage", [m["method"] for m in messages])
                self.assertEqual(messages[-1]["params"], {"uri": uri, "version": 2, "diagnostics": []})

    def test_worker_startup_and_projection_share_deadline(self):
        # A slow launch must not give the supervisor a later deadline than
        # the native worker. Use a completed process and a deterministic clock.
        clock = [40.0]
        server = NativeServer.__new__(NativeServer)
        server.state, server.dirty, server.retiring = "running", True, []
        server.generation = 1
        # A project with no sources still needs a manifest check.
        server.prepared = {"root": str(self.root), "manifest": "invalid", "sources": {}}
        server.wake_fd = os.eventfd(0, os.EFD_CLOEXEC | os.EFD_NONBLOCK)
        self.addCleanup(os.close, server.wake_fd)
        server.scratch = self.directory
        server.payload, server.compiler = self.root, "compiler"
        server.identity = {"build": "build"}
        server.events = queue.Queue()
        worker = Mock(returncode=0)
        worker.communicate.return_value = (b'{"diagnostics":[],"tokens":{},"complete":true}', b'')

        def slow_launch(command, **kwargs):
            self.assertEqual(float(command[-1]), 50.0)
            clock[0] += 0.25
            return worker

        with patch("subprocess.Popen", slow_launch), patch("time.monotonic", lambda: clock[0]):
            server.run_analysis()
            server.readers[0].join(timeout=2)
            self.assertFalse(server.readers[0].is_alive())
            self.assertEqual(os.eventfd_read(server.wake_fd), 1)
            self.assertEqual(server.worker[2], 50.0)
            server.memory, server.pending, server.result = Mock(), {}, None
            server.advance_projection = Mock()
            server.supervise()
            self.assertEqual(server.projection[-1], 50.0)
            server.projection[0].close()

    def test_initial_timeout_and_next_generation(self):
        sources = {"src/main.mgn": "x"}
        project = {"root": str(self.root), "manifest": "valid", "sources": sources}
        standalone = {"root": None, "sources": {self.good.as_uri(): "x"}}
        for mode, current, fields in (
                ("analysis", project, ("checked", "F", "0", "src/main.mgn")),
                ("syntax", standalone, ("syntax",))):
            reply = Reply("analysis", fields + ("T", "0", "0", "1", "1", "0"))
            for i, failure in enumerate((TimeoutError(), subprocess.TimeoutExpired("compiler", 1))):
                with self.subTest(mode=mode, error=type(failure)), \
                        patch.object(analysis, "request", side_effect=[failure, reply]):
                    job = self.root / f"{mode}-{i}"
                    timed = analysis.analyze("compiler", "build", 1, job / "first", current)
                    self.assertFalse(timed["complete"])
                    self.assertFalse(any(timed["tokens"].values()))
                    self.assertEqual(timed["diagnostics"], [])
                    _, warnings = self.project_messages(current, timed)
                    self.assertEqual(len(warnings), 1)
                    self.assertIn("time budget", warnings[0])
                    next_result = analysis.analyze("compiler", "build", 2, job / "next", current)
                    self.assertTrue(next_result["complete"])
                    self.assertTrue(all(next_result["tokens"].values()))
                    self.assertFalse(self.project_messages(current, next_result)[1])

    def test_standalone_timeout_discards_only_the_unfinished_reply(self):
        first, second = self.good.as_uri(), self.good.with_name("other.mgn").as_uri()
        current = {"root": None, "sources": {first: "a", second: "ab"}}
        now = 0

        def offsets(texts, path, start, end):
            nonlocal now
            if path == second:
                now = 10
            return source_offsets(texts, path, start, end)

        fields = ("syntax", "T", "0", "0", "1", "1", "0")
        replies = [Reply("analysis", fields), Reply("analysis", fields + ("T", "0", "1", "2", "1", "0"))]
        with patch.object(analysis, "request", side_effect=replies), patch.object(analysis, "source_offsets", offsets), \
                patch.object(analysis.time, "monotonic", lambda: now):
            timed = analysis.analyze("compiler", "build", 1, self.root / "standalone", current)
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["unanalyzed"], 1)
        self.assertEqual(timed["tokens"], {first: [[0, 1, 1, 0]], second: []})

    def test_rootless_timeout_reaches_supervisor_with_completed_source(self):
        first, second = self.good.as_uri(), self.good.with_name("other.mgn").as_uri()
        current = {"root": None, "sources": {first: "a", second: "b"}}
        now, deadline = 0.0, 10.0

        def request(compiler, build, profile, *, path, timeout, **kwargs):
            nonlocal now
            if Path(path).read_text() == "a":
                now += 0.25
                return Reply("analysis", ("syntax", "T", "0", "0", "1", "1", "0",
                                          "D", "0", "parse", "first error", "1", "0", "1"))
            now += timeout
            raise TimeoutError()

        with patch("tools.lsp.server.selectors.DefaultSelector"), patch("tools.lsp.server.MemoryBudget"), \
                patch.object(NativeServer, "log"):
            server = NativeServer(self.root, {}, "compiler", None)
        server.state, server.snapshot = "running", current
        server.documents = {uri: {"version": 1} for uri in current["sources"]}
        sent = []
        server.send = sent.append
        worker = Mock(returncode=0)
        server.worker = (worker, server.generation, deadline)
        with patch("time.monotonic", lambda: now), patch.object(analysis, "request", request):
            result = analysis.analyze("compiler", "build", server.generation, self.root / "job", current,
                                      deadline=deadline)
            # The second request consumed its allowance. Delivery still takes time.
            now += 0.1
            server.events.put((worker, server.generation, json.dumps(result), ""))
            server.supervise()

        self.assertEqual(server.result["tokens"], {first: [[0, 1, 1, 0]], second: []})
        diagnostics = {m["params"]["uri"]: m["params"]["diagnostics"] for m in sent
                       if m["method"] == "textDocument/publishDiagnostics"}
        self.assertEqual([row["message"] for row in diagnostics[first]], ["first error"])
        self.assertEqual(diagnostics[second], [])
        warnings = [m["params"]["message"] for m in sent if m["method"] == "window/showMessage"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("time budget", warnings[0])
        self.assertIn("1 source.", warnings[0])

    def test_expired_deadline_skips_compiler(self):
        current = {"root": str(self.root), "manifest": "bad", "sources": {"src/main.mgn": "x"}}
        with patch.object(analysis, "request") as request:
            timed = analysis.analyze("compiler", "build", 1, self.root / "late", current, deadline=0)
        request.assert_not_called()
        self.assertTrue(timed["timed_out"])
        self.assertFalse(timed["complete"])

    def test_recovery_timeouts_keep_only_completed_batches(self):
        names = ["src/open.mgn", "src/closed.mgn", "src/last.mgn"]
        current = {"root": str(self.root), "manifest": "bad", "open": names[:1],
                   "sources": {path: "x" for path in names}}
        for mode in ("timeout", "wait", "conversion"):
            now = 0
            calls = 0

            def request(compiler, build, profile, **kwargs):
                nonlocal calls
                calls += 1
                if profile == "analysis":
                    return Reply("diagnostic", ("2", str(kwargs["path"]), "manifest", "hash mismatch",
                                                "1", "0", "1", "1", "1", "", "", ""))
                fields = ("syntax", "F", "0", "000.mgn", "T", "0", "0", "1", "1", "0")
                if calls == 2:
                    return Reply("analysis", fields)
                if mode == "timeout":
                    raise TimeoutError()
                if mode == "wait":
                    raise subprocess.TimeoutExpired("compiler", 1)
                return Reply("analysis", fields + ("D", "0", "parse", "partial", "1", "0", "1") * 512)

            def offsets(*args):
                nonlocal now
                if calls == 3:
                    now = 10
                return source_offsets(*args)

            with self.subTest(mode=mode), patch.object(analysis, "request", request), \
                    patch.object(analysis, "source_offsets", offsets), patch.object(analysis, "SYNTAX_BATCH", 1), \
                    patch.object(analysis.time, "monotonic", lambda: now):
                result = analysis.analyze("compiler", "build", 1, self.root / mode, current)
                self.assertTrue(result["timed_out"])
                self.assertEqual(result["unanalyzed"], 2)
                self.assertFalse(result.get("truncated"))
                self.assertEqual(calls, 3)
                self.assertEqual(result["tokens"], {names[0]: [[0, 1, 1, 0]], names[1]: [], names[2]: []})
                grouped, warnings = self.project_messages(current, result)
                self.assertEqual(list(grouped), [(self.root / "mognitio.toml").as_uri()])
                self.assertEqual(len(warnings), 1)
                self.assertIn("time budget", warnings[0])
                self.assertIn("2", warnings[0])

    def test_recovery_diagnostic_limits(self):
        # The original manifest error also consumes one project slot.
        for counts, emitted, truncated in (
                ([2] * 128, 257, False), ([200], 201, False), ([201, 201], 401, True),
                ([200] * 9 + [199], 2000, False), ([200] * 10, 2000, True), ([200] * 128, 2000, True)):
            sources = {f"src/{i:03d}.mgn": "x" * n for i, n in enumerate(counts)}
            current = {"root": str(self.root), "manifest": "bad", "sources": sources}
            fields = ["syntax"]
            for i in range(len(counts)):
                fields.extend(("F", str(i), f"{i:03d}.mgn"))
            for i, limit in enumerate(counts):
                fields.extend(("T", str(i), "0", "1", "1", "0"))
                for j in range(limit):
                    fields.extend(("D", str(i), "parse", "bad", "1", str(j), str(j + 1)))
                # A duplicate at the exact limit can carry new related information.
                fields.extend(("D", str(i), "parse", "bad", "1", "0", "1"))
                fields.extend(("N", str(i), "earlier", "0", "1") * 2)

            def request(compiler, build, profile, **kwargs):
                if profile == "analysis":
                    return Reply("diagnostic", ("2", str(kwargs["path"]), "manifest", "hash mismatch",
                                                "1", "0", "1", "1", "1", "", "", ""))
                return Reply("analysis", tuple(fields))

            with self.subTest(files=len(counts), last=counts[-1]), patch.object(analysis, "request", request):
                result = analysis.analyze("compiler", "build", 1, self.root / f"{len(counts)}-{counts[-1]}", current)
                grouped, warnings = self.project_messages(current, result)
                self.assertFalse(result.get("timed_out"))
                self.assertEqual(sum(map(len, grouped.values())), emitted)
                self.assertTrue(all(len(rows) <= 200 for rows in grouped.values()))
                self.assertEqual(len(result["diagnostics"][1]["related"]), 1)
                self.assertEqual(result["diagnostics"][0]["message"], "hash mismatch")
                self.assertTrue(all(result["tokens"].values()))
                self.assertEqual(len(warnings), int(truncated))
                if truncated:
                    self.assertIn("Diagnostic limit reached", warnings[0])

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
