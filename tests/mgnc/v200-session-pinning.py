#!/usr/bin/env python3
"""Exercise shared server pinning and replacement with deterministic payloads."""
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.lsp import budget
from tools.selfhost import entry, mcp_server
from tools.selfhost.mcp_query import capture

IDENTITY = {"version": "2.0.0", "build": "session-test"}
QUERY = '''from pathlib import Path
import os
import subprocess
import sys
import time
class ToolError(Exception): pass
def query(root_fd, compiler, build, name, arguments):
    if arguments.get("name") == "wait":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        Path(os.environ["MGN_SESSION_TEST_PID_FILE"]).write_text(str(child.pid))
        time.sleep(60)
    root = Path(__file__).resolve().parents[2]
    assert Path.cwd().parent == root.parent and Path.cwd() != root
    assert compiler == root / "runtime/compiler"
    assert compiler.read_text() == "original compiler"
    assert (root / "catalog/catalog.mgn").read_text() == "original catalog"
    return {"snapshot": build, "complete": True, "truncated": False,
            "data": {"diagnostics": []}}
'''


class LauncherTests(unittest.TestCase):
    def test_only_clean_isolated_stdio_exit_can_skip_interpreter_teardown(self):
        for tool, argv, status, isolated, threads in (
                ("mgn", ["mcp", "app"], 0, True, 1),
                ("mognitio-lsp", ["--version"], 0, True, 1),
                ("mognitio-lsp", ["--stdio"], 3, True, 1),
                ("mognitio-lsp", ["--stdio"], 0, False, 1),
                ("mognitio-lsp", ["--stdio"], 0, True, 2)):
            with self.subTest(tool=tool, argv=argv, status=status, isolated=isolated, threads=threads):
                with (patch.object(entry, "main", return_value=status),
                      patch.object(entry, "sys") as runtime,
                      patch("threading.active_count", return_value=threads),
                      patch.object(entry.os, "_exit") as stop):
                    runtime.flags.isolated = isolated
                    self.assertEqual(entry._run_cli(tool, argv), status)
                    stop.assert_not_called()

    def test_flush_both_streams_before_clean_exit(self):
        events = []
        with (patch.object(entry, "main", return_value=0),
              patch.object(entry, "sys") as runtime,
              patch("threading.active_count", return_value=1),
              patch.object(entry.os, "_exit") as stop):
            runtime.flags.isolated = True
            runtime.stdout.flush.side_effect = lambda: events.append("stdout")
            runtime.stderr.flush.side_effect = lambda: events.append("stderr")
            stop.side_effect = lambda status: events.append(status)
            entry._run_cli("mognitio-lsp", ["--stdio"])
            self.assertEqual(events, ["stdout", "stderr", 0])
            stop.reset_mock()
            runtime.stdout.flush.side_effect = BrokenPipeError
            with self.assertRaises(BrokenPipeError):
                entry._run_cli("mognitio-lsp", ["--stdio"])
            stop.assert_not_called()


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="mgn-session-test-")
        self.base = Path(self.scratch.name)
        self.install = self.base / "installed"
        for group in ("selfhost", "lsp", "runner"):
            shutil.copytree(ROOT / "tools" / group, self.install / "tools" / group,
                            ignore=shutil.ignore_patterns("__pycache__"))
        (self.install / "runtime").mkdir()
        (self.install / "runtime/compiler").write_text("original compiler")
        (self.install / "catalog").mkdir()
        (self.install / "catalog/catalog.mgn").write_text("original catalog")
        (self.install / "tools/selfhost/mcp_query.py").write_text(QUERY)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "mognitio.toml").write_text('[project]\nname="app"\nroot_namespace="App"\n')

    def tearDown(self):
        self.scratch.cleanup()

    def test_imports_and_workers_use_copy_after_install_removal(self):
        previous = sys.modules["tools.selfhost.client"]
        with patch.object(entry, "payload_identity", return_value=IDENTITY):
            with entry.pinned_session(self.install, IDENTITY) as session:
                from tools.selfhost import mcp_server, language_server, client
                from tools.lsp import server
                for module in (mcp_server, language_server, client, server):
                    self.assertTrue(Path(module.__file__).is_relative_to(session))
                self.assertIsNot(client, previous)
                shutil.rmtree(self.install)
                self.assertTrue((session / "runtime/compiler").is_file())
                self.assertEqual((session / "catalog/catalog.mgn").read_text(), "original catalog")
            self.assertFalse(session.exists())
        self.assertIs(sys.modules["tools.selfhost.client"], previous)

    def test_changed_copy_is_rejected_and_removed(self):
        copied = []
        def identity(root, *, expected_build):
            self.assertEqual(expected_build, IDENTITY["build"])
            copied.append(root)
            return {**IDENTITY, "build": "changed"}
        with patch.object(entry, "payload_identity", side_effect=identity):
            with self.assertRaisesRegex(ValueError, "generation changed"):
                with entry.pinned_session(self.install, IDENTITY):
                    self.fail("accepted a changed copy")
        self.assertFalse(copied[0].parent.exists())

    def test_copy_failure_removes_partial_directory(self):
        copied = []
        def partial(source, destination, **kwargs):
            destination.mkdir()
            (destination / "partial").touch()
            copied.append(destination)
            raise OSError("installation changed")
        with patch.object(entry.shutil, "copytree", side_effect=partial):
            with self.assertRaises(OSError):
                with entry.pinned_session(self.install, IDENTITY):
                    self.fail("accepted a partial copy")
        self.assertFalse(copied[0].parent.exists())

    def test_server_failure_removes_copy_and_restores_imports(self):
        previous = sys.modules["tools.selfhost.client"]
        with patch.object(entry, "payload_identity", return_value=IDENTITY):
            with self.assertRaisesRegex(RuntimeError, "server initialization failed"):
                with entry.pinned_session(self.install, IDENTITY) as session:
                    raise RuntimeError("server initialization failed")
        self.assertFalse(session.parent.exists())
        self.assertIs(sys.modules["tools.selfhost.client"], previous)

    def start_recorded(self, tool, *, temp_env=None):
        runner = self.base / "runner.py"
        runner.write_text('import atexit, sys\nfrom pathlib import Path\n'
                          f'atexit.register(Path({str(self.base / "finalized")!r}).touch)\n'
                          f'sys.path.insert(0, {str(ROOT)!r})\n'
                          'from tools.selfhost import entry\n'
                          f'entry.ROOT=Path({str(self.install)!r})\n'
                          'def record(root, *, expected_build=None):\n'
                          f'    Path({str(self.base / "session-path")!r}).write_text(str(root))\n'
                          f'    return {IDENTITY!r}\n'
                          'entry.payload_identity=record\n'
                          'raise SystemExit(entry._run_cli(sys.argv[1],sys.argv[2:]))\n')
        arguments = (["mcp", str(self.project / "mognitio.toml")] if tool == "mgn" else ["--stdio"])
        env = dict(os.environ, MGN_SESSION_TEST_PID_FILE=str(self.base / "child.pid"))
        for key in ("TMPDIR", "TEMP", "TMP"):
            env.pop(key, None)
        env.update(temp_env if temp_env is not None else {"TMPDIR": str(self.base)})
        process = subprocess.Popen([sys.executable, "-I", "-B", runner, tool, *arguments],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=env)
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()

    def replace_install(self):
        shutil.rmtree(self.install)
        self.install.mkdir()
        (self.install / "replacement").write_text("new installation")

    def session_path(self):
        # The snapshot path is recorded by the test-only validator before serving.
        return Path((self.base / "session-path").read_text())

    def start_mcp(self, **kwargs):
        process = self.start_recorded("mgn", **kwargs)
        def request(value):
            process.stdin.write(json.dumps(value).encode() + b"\n")
            process.stdin.flush()
            self.assertTrue(select.select([process.stdout], [], [], 10)[0])
            return json.loads(process.stdout.readline())
        self.assertIn("result", request({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                           "params": {"protocolVersion": "2025-11-25"}}))
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        process.stdin.flush()
        return process, request

    def test_mcp_selects_scratch_before_copying(self):
        inside = self.project / "scratch"
        inside.mkdir()
        alias = self.base / "alias"
        alias.symlink_to(inside)
        with patch.object(budget, "SCRATCH_ROOTS", (alias, self.base)):
            self.assertEqual(budget.scratch_root(self.project.stat()), self.base)
        with (patch.object(entry, "payload_identity", return_value=IDENTITY),
              patch.object(budget, "SCRATCH_ROOTS", (self.project, alias)),
              patch.object(entry.tempfile, "TemporaryDirectory") as allocate,
              patch.object(mcp_server.sys, "stderr")):
            self.assertEqual(entry.main("mgn", ["mcp", str(self.project / "mognitio.toml")]), 3)
            allocate.assert_not_called()

    def test_mcp_keeps_project_unchanged_while_serving_at_source_limit(self):
        src = self.project / "src"
        user = src / "mognitio-session-user"
        user.mkdir(parents=True)
        (user / "app.mgn").write_text("namespace App;")
        for i in range(4095):
            (src / f"part{i}.mgn").touch()
        alias = self.base / "alias"
        alias.symlink_to(src)
        descriptor = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)

        def snapshot():
            # Even a short-lived tempfile probe changes the directory timestamp.
            return ([p.stat().st_mtime_ns for p in (self.project, src, user)],
                    capture(descriptor, IDENTITY["build"]))

        before = snapshot()
        self.assertEqual(len(before[1].files), 4097)  # Manifest and 4096 sources.
        self.assertIn("src/mognitio-session-user/app.mgn", before[1].files)
        for key, path in (("TMPDIR", self.project), ("TMPDIR", src), ("TEMP", user), ("TMP", alias)):
            with self.subTest(key=key, path=path):
                process, request = self.start_mcp(temp_env={key: str(path)})
                session = self.session_path()
                try:
                    self.assertFalse(session.resolve().is_relative_to(self.project))
                    self.assertEqual(snapshot(), before)
                    reply = request({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                     "params": {"name": "diagnostic.list"}})
                    self.assertFalse(reply["result"]["isError"], reply)
                    self.assertEqual(snapshot(), before)
                finally:
                    process.stdin.close()
                    self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
                self.assertFalse(session.parent.exists())
                self.assertEqual(snapshot(), before)

    def test_mcp_queries_after_replacement_and_eof_cleanup(self):
        # Record the verified copy without adding hooks to the production server.
        process, request = self.start_mcp()
        session = self.session_path()
        self.replace_install()
        for rid in (2, 3):
            reply = request({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                             "params": {"name": "diagnostic.list"}})
            self.assertFalse(reply["result"]["isError"], reply)
        process.stdin.close()
        self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
        self.assertTrue((self.base / "finalized").exists())
        self.assertFalse(session.parent.exists())

    def test_mcp_eof_reaps_active_worker_before_removing_copy(self):
        process = self.start_recorded("mgn")
        process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n')
        process.stdin.flush()
        self.assertTrue(select.select([process.stdout], [], [], 10)[0])
        self.assertIn("result", json.loads(process.stdout.readline()))
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                            b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"symbol.find","arguments":{"name":"wait"}}}\n')
        process.stdin.flush()
        marker = self.base / "child.pid"
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists(), "query did not start")
        descendant = int(marker.read_text())
        session = self.session_path()
        self.assertTrue(session.exists())
        process.stdin.close()
        self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
        self.assertFalse(Path(f"/proc/{descendant}").exists())
        self.assertFalse(session.parent.exists())

    def start_lsp(self, *, process=None, root=None, temp_env=None):
        if process is None:
            process = self.start_recorded("mognitio-lsp", temp_env=temp_env)

        def request(value):
            wire = json.dumps({"jsonrpc": "2.0", **value}).encode()
            process.stdin.write(f"Content-Length: {len(wire)}\r\n\r\n".encode() + wire)
            process.stdin.flush()
            if "id" not in value:
                return
            self.assertTrue(select.select([process.stdout], [], [], 10)[0])
            length = int(process.stdout.readline().split(b":")[1])
            self.assertEqual(process.stdout.readline(), b"\r\n")
            return json.loads(process.stdout.read(length))

        params = {"rootUri": root.as_uri()} if root is not None else {}
        reply = request({"id": 1, "method": "initialize", "params": params})
        self.assertEqual(reply["result"]["serverInfo"]["version"], "2.0.0")
        return process, request

    def test_lsp_pins_before_initialize_but_allocates_outside_the_negotiated_root(self):
        src = self.project / "src"
        src.mkdir()
        alias = self.base / "temp-alias"
        alias.symlink_to(src)
        stamp = src.stat().st_mtime_ns
        process = self.start_recorded("mognitio-lsp", temp_env={"TMP": str(alias)})
        self.assertTrue(select.select([process.stderr], [], [], 10)[0])
        self.assertIn(b"Memory enforcement", process.stderr.readline())
        self.replace_install()
        process, request = self.start_lsp(process=process, root=self.project)
        session = self.session_path()
        try:
            self.assertEqual((session / "runtime/compiler").read_text(), "original compiler")
            self.assertFalse(session.resolve().is_relative_to(self.project))
            self.assertEqual(src.stat().st_mtime_ns, stamp)
        finally:
            process.stdin.close()
            self.assertEqual(process.wait(timeout=10), 1)
        self.assertFalse(session.parent.exists())

    def test_lsp_and_mcp_share_a_project_at_the_source_limit(self):
        src = self.project / "src"
        src.mkdir()
        for i in range(4096):
            (src / f"part{i}.mgn").touch()
        marker = self.base / "child.pid"
        (self.install / "tools/selfhost/analysis.py").write_text(
            "import os, time\nfrom pathlib import Path\n"
            "assert all(os.environ[k] == os.getcwd() for k in ('TMPDIR', 'TEMP', 'TMP'))\n"
            "Path(os.environ['MGN_SESSION_TEST_PID_FILE']).write_text(os.getcwd())\n"
            "time.sleep(60)\n")
        descriptor = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        before = capture(descriptor, IDENTITY["build"])
        times = [p.stat().st_mtime_ns for p in (self.project, src)]
        mcp, call = self.start_mcp()
        try:
            lsp, request = self.start_lsp(root=self.project, temp_env={"TMPDIR": str(src)})
            session = self.session_path()
            try:
                self.assertEqual(capture(descriptor, IDENTITY["build"]), before)
                request({"method": "initialized"})
                for _ in range(500):
                    if marker.exists() and marker.stat().st_size:
                        break
                    time.sleep(0.01)
                job = Path(marker.read_text())
                self.assertTrue(job.is_dir())
                self.assertFalse(job.resolve().is_relative_to(self.project))
                self.assertFalse(session.resolve().is_relative_to(self.project))
                reply = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "diagnostic.list"}})
                self.assertFalse(reply["result"]["isError"], reply)
                self.assertEqual(capture(descriptor, IDENTITY["build"]), before)
                self.assertEqual([p.stat().st_mtime_ns for p in (self.project, src)], times)
                self.assertIsNone(request({"id": 2, "method": "shutdown"})["result"])
                self.assertFalse(job.exists())
                self.assertFalse(session.parent.exists())
                request({"method": "exit"})
                self.assertEqual(lsp.wait(timeout=10), 0)
            finally:
                lsp.stdin.close()
                lsp.wait(timeout=10)
            self.assertEqual(capture(descriptor, IDENTITY["build"]), before)
        finally:
            mcp.stdin.close()
            self.assertEqual(mcp.wait(timeout=10), 0)

    def test_lsp_initializes_after_replacement_and_eof_cleanup(self):
        process, request = self.start_lsp()
        session = self.session_path()
        self.replace_install()
        self.assertTrue(session.is_dir())
        process.stdin.close()
        self.assertEqual(process.wait(timeout=10), 1)
        self.assertTrue((self.base / "finalized").exists())
        self.assertFalse(session.parent.exists())

    def test_lsp_releases_copy_and_worker_before_shutdown_reply(self):
        # Some clients kill the process group immediately after sending exit.
        (self.install / "tools/selfhost/analysis.py").write_text(
            "import os, time\nfrom pathlib import Path\n"
            "Path(os.environ['MGN_SESSION_TEST_PID_FILE']).write_text(str(os.getpid()))\n"
            "time.sleep(60)\n")
        process, request = self.start_lsp()
        session = self.session_path()
        self.replace_install()
        request({"method": "initialized"})
        # A rootless session only needs a worker once there is text to parse.
        source = self.project / "open.mgn"
        source.write_text("namespace App;")
        request({"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": source.as_uri(), "version": 1, "languageId": "mognitio", "text": source.read_text()}}})
        marker = self.base / "child.pid"
        for _ in range(500):
            if marker.exists() and marker.stat().st_size:
                break
            time.sleep(.01)
        worker = Path("/proc") / str(int(marker.read_text()))
        self.assertTrue(worker.is_dir())
        self.assertTrue(session.is_dir())
        self.assertTrue(list(session.parent.glob("mgn-lsp-jobs-*")))
        self.assertIsNone(request({"id": 2, "method": "shutdown"})["result"])
        self.assertIsNone(process.poll())
        self.assertFalse(worker.exists())
        self.assertFalse(session.parent.exists())
        self.assertEqual(request({"id": 3, "method": "initialize"})["error"]["code"], -32600)
        request({"method": "exit"})
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertFalse((self.base / "finalized").exists())
        self.assertEqual(process.stdout.read(), b"")
        self.assertTrue((self.install / "replacement").exists())


if __name__ == "__main__":
    unittest.main()
