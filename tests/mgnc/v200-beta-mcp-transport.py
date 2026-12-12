#!/usr/bin/env python3
"""MCP transport contract tests with an isolated, deterministic query backend.

Semantic compiler integration is tested separately: these fixtures exercise the
supervisor without invoking or trusting a project program.
"""
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("mcp_transport", ROOT / "tools/selfhost/mcp_server.py")
MCP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MCP)

STUB = r'''
import os
from pathlib import Path
import subprocess
import sys
import time
class ToolError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message

def query(root_fd, compiler, build, name, arguments):
    mode = arguments.get("name", "")
    if mode == "wait":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        Path(os.environ["MGN_TEST_PID_FILE"]).write_text(str(child.pid))
        time.sleep(60)
    if mode == "isolation":
        expected = str(Path(os.environ["MGN_TEST_PID_FILE"]).parent / "user-fd")
        for entry in Path("/proc/self/fd").iterdir():
            try:
                if os.readlink(entry) == expected:
                    raise RuntimeError("Inherited a client descriptor")
            except OSError:
                pass
        if Path.cwd().parent != Path("/tmp") or os.environ.get("TMPDIR") != str(Path.cwd()):
            raise RuntimeError("Worker lacks an owned temporary directory")
    if mode == "crash":
        raise RuntimeError("secret absolute /outside/private/path")
    if mode == "error":
        raise ToolError("project_invalid", "secret /outside/private/path")
    value = {"snapshot": "build-" + build, "complete": True, "truncated": False, "data": {}}
    if name == "project.inspect":
        fd = os.open("mognitio.toml", os.O_RDONLY, dir_fd=root_fd)
        with os.fdopen(fd) as stream:
            project = stream.read()
        value["data"] = {"name": project, "rootNamespace": "App", "files": ["src/app.mgn"]}
    elif name == "diagnostic.list":
        value["data"] = {"diagnostics": []}
    elif name == "symbol.find":
        count = 2100 if mode == "many" else 1
        text = "x" * (12000 if mode == "large" else 4)
        count = 1000 if mode == "large" else count
        value["data"] = {"symbols": [{"name": text + str(i), "kind": "value", "location": {"path": "src/app.mgn", "range": {"start": {"line": i, "character": 0}, "end": {"line": i, "character": 1}}}} for i in range(count)]}
    elif name == "symbol.definition":
        value["data"] = {"symbol": {"name": "value", "kind": "value", "location": {"path": "src/app.mgn", "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}}}
    elif name == "symbol.references":
        value["data"] = {"references": []}
    else:
        value["data"] = {"type": "Int"}
    return value
'''


class Client:
    def __init__(self, runner, manifest, record, timeout=2, inherited=()):
        self.process = subprocess.Popen([sys.executable, "-B", str(runner), str(manifest), str(timeout)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=dict(os.environ, MGN_TEST_PID_FILE=str(record)), pass_fds=inherited)
        self.sequence = 0
        self.pending = bytearray()

    def send(self, value):
        self.raw(json.dumps(value, ensure_ascii=False).encode() + b"\n")

    def raw(self, value):
        self.process.stdin.write(value)
        self.process.stdin.flush()

    def read(self, timeout=5):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise AssertionError("MCP response timeout")
            block = os.read(self.process.stdout.fileno(), 65536)
            if not block:
                raise AssertionError("Unexpected MCP EOF: " + self.process.stderr.read().decode())
            self.pending.extend(block)
        line, _, tail = self.pending.partition(b"\n")
        self.pending = bytearray(tail)
        return json.loads(line)

    def request(self, method, params=None):
        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}})
        result = self.read()
        assert result["id"] == self.sequence, result
        return result

    def initialize(self):
        result = self.request("initialize", {"protocolVersion": "unknown", "clientInfo": {"name": "test", "version": "1"}, "capabilities": {}})
        assert result["result"]["protocolVersion"] == "2025-11-25"
        assert result["result"]["serverInfo"] == {"name": "mognitio", "version": "2.0.0-beta+test"}
        assert result["result"]["capabilities"] == {"tools": {"listChanged": False}}
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, name, arguments=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params)["result"]

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        status = self.process.wait(timeout=5)
        self.process.stdout.close()
        self.process.stderr.close()
        return status


def error_code(result):
    assert result["isError"] is True, result
    assert set(result) == {"isError", "content"}, result
    return json.loads(result["content"][0]["text"])["code"]


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="mgn-mcp-test-", dir="/tmp")
        self.base = Path(self.scratch.name)
        package = self.base / "payload"
        (package / "tools/selfhost").mkdir(parents=True)
        (package / "tools/lsp").mkdir(parents=True)
        shutil.copy(ROOT / "tools/selfhost/mcp_server.py", package / "tools/selfhost")
        shutil.copy(ROOT / "tools/lsp/budget.py", package / "tools/lsp")
        (package / "tools/selfhost/mcp_query.py").write_text(STUB)
        self.runner = package / "runner.py"
        self.runner.write_text('import sys\nfrom pathlib import Path\nfrom tools.selfhost import mcp_server as m\nm.QUERY_SECONDS=float(sys.argv[2])\nraise SystemExit(m.main([sys.argv[1]],Path("/unused/compiler"),{"version":"2.0.0-beta+test","build":"test"}))\n')
        self.project = self.base / "project"
        self.project.mkdir()
        self.manifest = self.project / "mognitio.toml"
        self.manifest.write_text("selected project")
        self.record = self.base / "child.pid"
        self.client = Client(self.runner, self.manifest, self.record)

    def tearDown(self):
        self.client.close()
        self.scratch.cleanup()

    def ready(self):
        self.client.initialize()

    def test_mcp01_lifecycle(self):
        self.assertEqual(self.client.request("tools/list")["error"]["code"], -32002)
        self.assertEqual(self.client.request("ping")["result"], {})
        initialized = self.client.request("initialize", {"protocolVersion": MCP.PROTOCOL})
        self.assertEqual(initialized["result"]["protocolVersion"], MCP.PROTOCOL)
        self.assertEqual(self.client.request("tools/list")["error"]["code"], -32002)
        self.client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(len(self.client.request("tools/list")["result"]["tools"]), 6)
        self.assertEqual(self.client.close(), 0)

    def test_mcp02_protocol_errors_and_schemas(self):
        self.ready()
        tools = self.client.request("tools/list")["result"]["tools"]
        self.assertEqual({tool["name"]: tool["inputSchema"] for tool in tools}, MCP.SCHEMAS)
        self.client.raw(b"{broken\n")
        self.assertEqual(self.client.read()["error"]["code"], -32700)
        self.client.raw(b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n')
        self.assertEqual(self.client.read()["error"]["code"], -32600)
        self.client.send([])
        self.assertEqual(self.client.read()["error"]["code"], -32600)
        self.assertEqual(self.client.request("unknown")["error"]["code"], -32601)
        self.assertEqual(self.client.request("tools/call", {"name": "unknown"})["error"]["code"], -32602)
        self.assertEqual(self.client.request("tools/call", {"name": "symbol.find", "arguments": []})["error"]["code"], -32602)
        for args in ({}, {"name": ""}, {"name": "a b"}, {"name": "valid", "extra": 1}):
            self.assertEqual(error_code(self.client.call("symbol.find", args)), "invalid_argument")
        result = self.client.call("project.inspect")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_mcp03_pinned_project_and_mcp06_saved_updates(self):
        self.ready()
        first = self.client.call("project.inspect")["structuredContent"]
        self.assertEqual(first["data"]["name"], "selected project")
        self.assertEqual(first["data"]["files"], ["src/app.mgn"])
        renamed = self.base / "renamed"
        self.project.rename(renamed)
        self.project.mkdir()
        self.manifest.write_text("replacement path")
        (renamed / "mognitio.toml").write_text("saved change in original root")
        result = self.client.call("project.inspect")["structuredContent"]
        self.assertEqual(result["data"]["name"], "saved change in original root")

    def test_mcp07_input_scope(self):
        self.ready()
        for path in ("/outside/secret", "../secret", "src/../secret", "src//file.mgn", "src/./file.mgn", "src\\file.mgn"):
            result = self.client.call("symbol.definition", {"path": path, "position": {"line": 0, "character": 0}})
            self.assertEqual(error_code(result), "out_of_scope")
            self.assertNotIn(path, str(result))
        for position in ({"line": True, "character": 0}, {"line": -1, "character": 0}, {"line": 0}, {"line": 0.0, "character": 0}):
            self.assertEqual(error_code(self.client.call("type.describe", {"path": "src/app.mgn", "position": position})), "invalid_argument")

    def test_mcp08_worker_descriptor_and_temporary_isolation(self):
        self.client.close()
        sentinel = self.base / "user-fd"
        sentinel.write_text("PRIVATE USER DESCRIPTOR")
        with sentinel.open("rb") as descriptor:
            self.client = Client(self.runner, self.manifest, self.record, inherited=(descriptor.fileno(),))
            self.ready()
            self.assertFalse(self.client.call("symbol.find", {"name": "isolation"})["isError"])

    def test_mcp09_request_and_output_limits(self):
        self.ready()
        self.client.raw(b"x" * (MCP.REQUEST_LIMIT + 10) + b"\n")
        self.assertEqual(self.client.read()["error"]["code"], -32600)
        self.assertEqual(self.client.request("ping")["result"], {})
        for mode in ("many", "large"):
            result = self.client.call("symbol.find", {"name": mode})
            data = result["structuredContent"]
            self.assertTrue(data["truncated"])
            self.assertFalse(data["complete"])
            self.assertLessEqual(len(data["data"]["symbols"]), MCP.ITEM_LIMIT)
            self.assertLessEqual(len(MCP.encode(result)), MCP.RESPONSE_LIMIT)

    def start_wait(self):
        self.client.send({"jsonrpc": "2.0", "id": "waiting", "method": "tools/call", "params": {"name": "symbol.find", "arguments": {"name": "wait"}}})
        deadline = time.monotonic() + 3
        while not self.record.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return int(self.record.read_text())

    def assert_child_stopped(self, pid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except FileNotFoundError:
                return
            time.sleep(0.01)
        self.fail("Query descendant remained alive")

    def test_mcp09_busy_cancel_and_ping(self):
        self.ready()
        pid = self.start_wait()
        worker_directory = Path(f"/proc/{pid}/cwd").resolve()
        self.client.send({"jsonrpc": "2.0", "id": "waiting", "method": "ping"})
        invalid = self.client.read()
        self.assertIsNone(invalid["id"])
        self.assertEqual(invalid["error"]["code"], -32600)
        self.assertEqual(error_code(self.client.call("project.inspect")), "busy")
        self.assertEqual(self.client.request("ping")["result"], {})
        self.client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "waiting"}})
        self.assertFalse(self.client.call("project.inspect")["isError"])
        self.assert_child_stopped(pid)
        self.assertFalse(worker_directory.exists())
        self.assertEqual(list(self.project.iterdir()), [self.manifest])

    def test_mcp09_eof_cleanup(self):
        self.ready()
        pid = self.start_wait()
        self.assertEqual(self.client.close(), 0)
        self.assert_child_stopped(pid)

    def test_mcp09_timeout_recovery(self):
        self.ready()
        pid = self.start_wait()
        result = self.client.read()
        self.assertEqual(result["id"], "waiting")
        self.assertEqual(error_code(result["result"]), "limit_exceeded")
        self.assert_child_stopped(pid)
        self.assertFalse(self.client.call("diagnostic.list")["isError"])

    def test_mcp10_error_sanitization_and_recovery(self):
        self.ready()
        for mode, expected in (("error", "project_invalid"), ("crash", "analysis_failed")):
            result = self.client.call("symbol.find", {"name": mode})
            self.assertEqual(error_code(result), expected)
            self.assertNotIn("secret", str(result))
            self.assertNotIn("/outside", str(result))
        self.assertFalse(self.client.call("project.inspect")["isError"])

    def test_startup_preflight(self):
        for target in (self.base / "missing/mognitio.toml", self.project / "wrong.toml"):
            test = Client(self.runner, target, self.record)
            self.assertEqual(test.close(), 2)
        linked = self.project / "link"
        linked.symlink_to(self.project, target_is_directory=True)
        test = Client(self.runner, linked / "mognitio.toml", self.record)
        self.assertEqual(test.close(), 2)
        self.assertEqual(MCP.main([], Path("/unused"), {}), 2)
        self.assertEqual(MCP.main([str(self.manifest), "extra"], Path("/unused"), {}), 2)


if __name__ == "__main__":
    unittest.main()
