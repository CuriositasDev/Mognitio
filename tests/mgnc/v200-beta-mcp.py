#!/usr/bin/env python3
"""Exercise MCP-01 through MCP-10 against a complete candidate native payload."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = '[project]\nname="app"\nroot_namespace="App"\n'
MATRIX_SOURCE = '''namespace App;
let positive: Function(Int): Bool = function(value: Int): Bool { value > 0 };
let answer: Bool = positive(1);
let other: Bool = positive((1 + 2)); // 🍎
let greater: Function(Int, Int): Bool = function(a: Int, b: Int): Bool { a > b };
let check: Bool = greater(2, 1);
let main: Function(List<String>): Int = function(args: List<String>): Int { 0 };
'''
MATRIX = [
    (1, [4], "Function(Int): Bool"), (1, [45, 65], "Int"), (1, [52], "not_found"), (1, [71], "Bool"),
    (2, [4], "Bool"), (2, [10, 12, 17], "not_found"), (2, [19, 26], "Function(Int): Bool"),
    (2, [27, 29], "Bool"), (2, [28], "Int"), (2, [30, 31], "not_found"), (2, [32], "invalid_argument"),
    (3, [26, 34], "Bool"), (3, [27, 30, 33], "Int"), (3, [29, 37, 40], "not_found"),
    (3, [41], "invalid_argument"), (5, [27], "Bool"),
]


class Peer:
    def __init__(self, cli, manifest, cwd):
        self.process = subprocess.Popen([str(cli), "mcp", str(manifest)], cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.sequence = 0
        self.pending = bytearray()

    def send(self, value):
        self.raw(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")

    def raw(self, wire):
        self.process.stdin.write(wire)
        self.process.stdin.flush()

    def read(self, timeout=20):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            assert remaining > 0 and select.select([self.process.stdout], [], [], remaining)[0], "MCP response deadline"
            block = os.read(self.process.stdout.fileno(), 65536)
            assert block, ("MCP unexpectedly exited", self.process.poll())
            self.pending.extend(block)
        line, _, tail = self.pending.partition(b"\n")
        self.pending = bytearray(tail)
        assert len(line) <= 4 * 1024 * 1024, len(line)
        return json.loads(line)

    def request(self, method, params=None):
        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}})
        response = self.read()
        assert response["id"] == self.sequence, response
        return response

    def initialize(self, version="2025-11-25"):
        response = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                               "clientInfo": {"name": "mognitio-test", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return response["result"]

    def call(self, name, arguments=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params)["result"]

    def close(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()
        status = self.process.wait(timeout=5)
        tail = self.process.stdout.read()
        stderr = self.process.stderr.read()
        self.process.stdout.close()
        self.process.stderr.close()
        assert status == 0 and not tail and not self.pending, (status, tail, stderr)


def error(result):
    assert result.get("isError") is True and set(result) == {"isError", "content"}, result
    value = json.loads(result["content"][0]["text"])
    assert set(value) == {"code", "message"}, value
    return value["code"]


def data(result, complete=True):
    assert result.get("isError") is False, result
    value = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == value
    assert set(value) == {"snapshot", "complete", "truncated", "data"}
    assert isinstance(value["snapshot"], str) and value["snapshot"]
    if complete:
        assert value["complete"] and not value["truncated"], value
    return value


def point(line, character, snapshot=None):
    value = {"path": "src/app.mgn", "position": {"line": line, "character": character}}
    if snapshot is not None:
        value["snapshot"] = snapshot
    return value


def tree_hash(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def suite(payload, rc=False, release=False):
    cli = payload / "bin/mgn"
    version = subprocess.run([cli, "--version"], capture_output=True, check=True).stdout.decode().strip().split(" ", 1)[1]
    assert version == ("2.0.1" if release else "2.0.0-rc.2" if rc else "2.0.0-beta"), version
    with tempfile.TemporaryDirectory(prefix="mgn-beta-mcp-", dir="/tmp") as tmp:
        base = Path(tmp)
        project = base / "project"
        (project / "src").mkdir(parents=True)
        manifest = project / "mognitio.toml"
        manifest.write_text(MANIFEST)
        source = project / "src/app.mgn"
        source.write_text(MATRIX_SOURCE)
        peer = Peer(cli, manifest, base)
        try:
            assert peer.request("tools/list")["error"]["code"] == -32002
            assert peer.request("ping")["result"] == {}
            initialized = peer.initialize("future-version")
            assert initialized == {"protocolVersion": "2025-11-25", "serverInfo": {"name": "mognitio", "version": version},
                                   "capabilities": {"tools": {"listChanged": False}}}, initialized
            print("PASS MCP-01 explicit startup, version negotiation, lifecycle and ping", flush=True)
            tools = peer.request("tools/list")["result"]["tools"]
            assert {t["name"] for t in tools} == {"project.inspect", "diagnostic.list", "symbol.find", "symbol.definition", "symbol.references", "type.describe"}
            for tool in tools:
                assert tool["inputSchema"]["type"] == "object" and tool["inputSchema"]["additionalProperties"] is False
            peer.raw(b"{broken\n")
            assert peer.read()["error"]["code"] == -32700
            assert peer.request("unknown")["error"]["code"] == -32601
            assert peer.request("tools/call", {"name": "unknown"})["error"]["code"] == -32602
            assert error(peer.call("symbol.find", {"name": ""})) == "invalid_argument"
            assert error(peer.call("symbol.find", {"name": "é"})) == "invalid_argument"
            assert error(peer.call("project.inspect", {"extra": True})) == "invalid_argument"
            print("PASS MCP-02 six schemas, protocol/tool error separation and recovery", flush=True)
            (project / "src/ignored.txt").write_text("not source")
            inspected = data(peer.call("project.inspect"))["data"]
            assert inspected == {"name": "app", "rootNamespace": "App", "files": ["src/app.mgn"]}, inspected
            print("PASS MCP-03 selected project and source-only enumeration", flush=True)

            for newline in ("\n", "\r\n"):
                source.write_bytes(MATRIX_SOURCE.replace("\n", newline).encode())
                snap = data(peer.call("project.inspect"))["snapshot"]
                for line, characters, expected in MATRIX:
                    for character in characters:
                        result = peer.call("type.describe", point(line, character, snap))
                        actual = error(result) if result["isError"] else data(result)["data"]["type"]
                        assert actual == expected, (repr(newline), line, character, expected, actual)
                parameter = data(peer.call("symbol.definition", point(1, 65)))["data"]["symbol"]
                assert parameter["name"] == "value" and parameter["location"]["range"]["start"] == {"line": 1, "character": 45}, parameter
                param_refs = data(peer.call("symbol.references", point(1, 45)))["data"]["references"]
                assert any(r["range"]["start"] == {"line": 1, "character": 65} for r in param_refs), param_refs
                source.write_bytes(MATRIX_SOURCE.replace("positive(1)", "positive(missing)").replace("\n", newline).encode())
                assert error(peer.call("type.describe", point(2, 28))) == "analysis_incomplete"
            # A direct field call folds its callee into the call node. The
            # callable expression still ends before the opening parenthesis.
            field_call = """namespace App;
type Holder = product { handler: Function(Int): Bool; };
let positive: Function(Int): Bool = function(value: Int): Bool { value > 0 };
let holder: Holder = Holder { handler: positive, };
let answer: Bool = holder->handler(1);
template identity<T> = function(value: T): T { value };
let same: Function(Int): Int = identity<Int>;
let main: Function(List<String>): Int = function(args: List<String>): Int { 0 };
"""
            source.write_text(field_call)
            for column, expected in ((19, "Holder"), (25, "Function(Int): Bool"), (26, "Function(Int): Bool"),
                                     (27, "Function(Int): Bool"), (33, "Function(Int): Bool"),
                                     (34, "Bool"), (35, "Int"), (36, "Bool")):
                value = data(peer.call("type.describe", point(4, column)))["data"]["type"]
                assert value == expected, (column, expected, value)
            field = data(peer.call("symbol.definition", point(4, 27)))["data"]["symbol"]
            assert field["name"] == "handler" and field["kind"] == "field"
            assert error(peer.call("type.describe", point(5, 9))) == "not_found"
            assert data(peer.call("type.describe", point(6, 31)))["data"]["type"] == "Function(Int): Int"
            template = data(peer.call("symbol.find", {"name": "identity"}))["data"]["symbols"]
            assert len(template) == 1 and template[0]["kind"] == "template"
            assert template[0]["location"]["range"]["start"] == point(5, 9)["position"]
            print("PASS MCP-04 callable field, template declaration and specialization", flush=True)
            shadow = ('namespace App;\n'
                      'let first: Function(): Int = function(): Int { let shared: Int = 1; shared };\n'
                      'let second: Function(): Int = function(): Int { let shared: Int = 2; shared };\n'
                      'let lonely: Int = 3;\n'
                      'let main: Function(List<String>): Int = function(args: List<String>): Int { 0 };\n')
            source.write_text(shadow)
            found = data(peer.call("symbol.find", {"name": "shared"}))
            assert len(found["data"]["symbols"]) == 2, found
            for line in (1, 2):
                text = shadow.splitlines()[line]
                use = point(line, text.rindex("shared"), found["snapshot"])
                declaration = data(peer.call("symbol.definition", use))["data"]["symbol"]
                assert declaration["location"]["range"]["start"] == {"line": line, "character": text.index("shared")}
                refs = data(peer.call("symbol.references", use))["data"]["references"]
                assert len(refs) == 1 and refs[0]["range"]["start"] == use["position"], refs
                assert data(peer.call("type.describe", use))["data"]["type"] == "Int"
            assert data(peer.call("symbol.references", point(3, 4)))["data"]["references"] == []
            print("PASS MCP-04 shadow identity and complete LF/CRLF type-position matrix", flush=True)

            helper = project / "src/Helper/helper.mgn"
            helper.parent.mkdir()
            helper.write_bytes(b'namespace App\\Helper;\r\npublic let huge: Int = 18446744073709551616;\r\n')
            diagnostic_source = ('namespace App;\r\nuse App\\Helper\\{huge as importedHuge};\r\n// 🍎\r\n'
                                 'let wrong: Bool = importedHuge;\r\n'
                                 'let main: Function(List<String>): Int = function(args: List<String>): Int { 0 };\r\n')
            source.write_bytes(diagnostic_source.encode())
            diagnosed = data(peer.call("diagnostic.list"), complete=False)
            assert diagnosed["data"]["diagnostics"], diagnosed
            assert any(d["location"] and d["location"]["path"] == "src/app.mgn" and d["location"]["range"]["start"]["line"] == 3 for d in diagnosed["data"]["diagnostics"]), diagnosed
            source.write_bytes(diagnostic_source.replace("wrong: Bool", "wrong: Int").encode())
            assert data(peer.call("diagnostic.list"))["data"]["diagnostics"] == []
            print("PASS MCP-05 imports, CRLF/non-BMP diagnostics and arbitrary precision", flush=True)
            imported = data(peer.call("symbol.definition", point(3, 19)))["data"]["symbol"]
            assert imported["name"] == "huge" and imported["location"]["path"] == "src/Helper/helper.mgn", imported
            cross_refs = data(peer.call("symbol.references", point(3, 19)))["data"]["references"]
            assert any(r["path"] == "src/app.mgn" and r["range"]["start"]["line"] == 3 for r in cross_refs), cross_refs
            snap = data(peer.call("project.inspect"))["snapshot"]
            unsaved_text = diagnostic_source.replace("huge", "missing")
            assert error(peer.call("diagnostic.list", {"text": unsaved_text})) == "invalid_argument"
            assert data(peer.call("project.inspect"))["snapshot"] == snap
            helper.write_text('namespace App\\Helper;\npublic let huge: Int = 18446744073709551617;\n')
            assert data(peer.call("project.inspect"))["snapshot"] != snap
            assert error(peer.call("type.describe", point(3, 4, snap))) == "snapshot_changed"
            print("PASS MCP-06 saved-input freshness and stale snapshot rejection", flush=True)

            for path in ("/etc/passwd", "../private.mgn", "src/../private.mgn", "src//app.mgn", "src/absent.mgn"):
                result = peer.call("symbol.definition", dict(point(0, 0), path=path))
                assert error(result) == "out_of_scope" and path not in json.dumps(result), result
            external = base / "external.mgn"
            external.write_text("SENSITIVE_EXTERNAL_MARKER")
            bad = project / "src/bad.mgn"
            for install in (lambda: bad.symlink_to(external), lambda: os.mkfifo(bad), lambda: os.link(source, bad)):
                install()
                result = peer.call("project.inspect")
                assert error(result) == "project_invalid", result
                assert "SENSITIVE_EXTERNAL_MARKER" not in json.dumps(result) and str(base) not in json.dumps(result)
                bad.unlink()
                data(peer.call("project.inspect"))
            print("PASS MCP-07 external paths, links, special files and duplicate input rejection", flush=True)

            helper.unlink()
            marker = base / "execution-marker"
            source.write_text('namespace App;\nuse Std\\Io\\{writeTextFile, IoError};\n'
                              'let initializer: Result<Unit, IoError> = writeTextFile("' + str(marker) + '", "initializer");\n'
                              '@test let testEffect: Function(): Unit = function(): Unit { discard writeTextFile("' + str(marker) + '", "test"); };\n'
                              'let main: Function(List<String>): Int = function(args: List<String>): Int { discard writeTextFile("' + str(marker) + '", "main"); 0 };\n')
            # Execute a separate copy first, proving that this source has real effects.
            control = base / "effect-control"
            shutil.copytree(project, control)
            executed = subprocess.run([cli, "run", control / "mognitio.toml"], cwd=control, capture_output=True, timeout=60)
            assert executed.returncode == 0 and marker.read_text() == "main", executed
            marker.unlink()
            tested = subprocess.run([cli, "test", control / "mognitio.toml"], cwd=control, capture_output=True, timeout=60)
            assert tested.returncode == 0 and marker.read_text() == "test", tested
            marker.unlink()
            before = tree_hash(project)
            for name, args in (("project.inspect", {}), ("diagnostic.list", {}), ("symbol.find", {"name": "main"}),
                               ("symbol.definition", point(4, 4)), ("symbol.references", point(4, 4)), ("type.describe", point(4, 4))):
                data(peer.call(name, args))
            assert not marker.exists() and tree_hash(project) == before
            print("PASS MCP-08 all six tools leave initializer/main/test effects unexecuted", flush=True)

            peer.raw(b"x" * (1024 * 1024 + 1) + b"\n")
            assert peer.read()["error"]["code"] == -32600
            assert peer.request("ping")["result"] == {}
            source.write_bytes(b" " * (4 * 1024 * 1024 + 1))
            assert error(peer.call("project.inspect")) == "limit_exceeded"
            for count in (199, 200, 201):
                source.write_text("namespace App;\n" + "".join(f"let bad{i}: Int = ;\n" for i in range(count)))
                capped_diagnostics = data(peer.call("diagnostic.list"), complete=False)
                assert capped_diagnostics["truncated"] == (count > 200) and not capped_diagnostics["complete"] and len(capped_diagnostics["data"]["diagnostics"]) == min(count, 200), (count, capped_diagnostics)
            source.write_text("namespace App;\nlet shared: Int = 0;\nlet numbers: List<Int> = List<Int>[" + ",".join(["shared"] * 2001) + "];\n" + MATRIX_SOURCE.splitlines()[-1] + "\n")
            capped_references = data(peer.call("symbol.references", point(1, 4)), complete=False)
            assert capped_references["truncated"] and not capped_references["complete"] and len(capped_references["data"]["references"]) == 2000, capped_references
            source.write_text(MATRIX_SOURCE)
            data(peer.call("project.inspect"))
            peer.send({"jsonrpc": "2.0", "id": "cancel-me", "method": "tools/call", "params": {"name": "diagnostic.list"}})
            peer.send({"jsonrpc": "2.0", "id": "busy-check", "method": "tools/call", "params": {"name": "project.inspect"}})
            peer.send({"jsonrpc": "2.0", "id": "ping-check", "method": "ping"})
            peer.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "cancel-me"}})
            busy, ping = peer.read(), peer.read()
            assert busy["id"] == "busy-check" and error(busy["result"]) == "busy", busy
            assert ping == {"jsonrpc": "2.0", "id": "ping-check", "result": {}}, ping
            data(peer.call("project.inspect"))
            print("PASS MCP-09 input/source limits, busy, ping, cancel and recovery", flush=True)

            manifest.write_text("invalid [ manifest")
            assert error(peer.call("project.inspect")) == "project_invalid"
            manifest.write_text(MANIFEST)
            data(peer.call("project.inspect"))
            source.write_text("namespace App;\nlet broken: Int = ;\n")
            assert data(peer.call("project.inspect"))["data"]["files"] == ["src/app.mgn"]
            diagnosed = data(peer.call("diagnostic.list"), complete=False)
            assert diagnosed["data"]["diagnostics"] and not diagnosed["complete"], diagnosed
            source.write_text(MATRIX_SOURCE)
            assert data(peer.call("diagnostic.list"))["data"]["diagnostics"] == []
            print("PASS MCP-10 broken manifest/source distinction and saved recovery", flush=True)
        finally:
            peer.close()
        for args in ([], [base / "missing/mognitio.toml"], [manifest, manifest], [source], ["--port", "1234"]):
            failed = subprocess.run([str(cli), "mcp", *map(str, args)], capture_output=True, timeout=15)
            assert failed.returncode == 2 and not failed.stdout and failed.stderr, (args, failed)
        print("PASS MCP-01/MCP-10 EOF and startup preflight", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", required=True, type=Path)
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--rc", action="store_true")
    channel.add_argument("--release", action="store_true")
    args = parser.parse_args()
    suite(args.payload.resolve(), rc=args.rc, release=args.release)
