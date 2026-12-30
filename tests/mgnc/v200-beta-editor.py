#!/usr/bin/env python3
"""Check the installed editor profile and compare saved CLI, LSP and MCP diagnostics."""
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("alpha_commands", HERE / "v200-alpha-commands.py")
commands = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(commands)
protocol = commands.protocol
CAPS = {"textDocument": {"semanticTokens": {
    "requests": {"full": True}, "formats": ["relative"], "dynamicRegistration": False,
    "tokenTypes": ["variable", "type", "function", "keyword"], "tokenModifiers": ["declaration"]}}}


def profile(value, version):
    assert value["serverInfo"] == {"name": "mognitio-lsp", "version": version}
    caps = value["capabilities"]
    assert caps.get("experimental", {}).get("mognitio", {}).get("editorProfiles") == [1]
    assert caps["positionEncoding"] == "utf-16"
    assert caps["textDocumentSync"] == {"openClose": True, "change": 1, "save": {"includeText": False}}
    provider = caps["semanticTokensProvider"]
    assert provider.get("full") is True and provider.get("range") is False
    legend = provider["legend"]
    for key in ("tokenTypes", "tokenModifiers"):
        assert set(legend[key]) <= set(CAPS["textDocument"]["semanticTokens"][key])
        assert len(legend[key]) == len(set(legend[key]))
    return legend


def tokens(peer, uri, legend, request):
    data = peer.tokens(uri, request)["result"]["data"]
    assert data and len(data) % 5 == 0, data
    for i in range(0, len(data), 5):
        line, column, length, role, modifiers = data[i:i+5]
        assert min(line, column, role, modifiers) >= 0 and length > 0
        assert role < len(legend["tokenTypes"])
        assert modifiers < (1 << len(legend["tokenModifiers"]))
    return data


def observe(root, entry, text, version, check_profile):
    peer = protocol.Peer(root=root, capabilities=CAPS)
    try:
        result = peer.initialize["result"]
        legend = result["capabilities"]["semanticTokensProvider"]["legend"]
        if check_profile:
            assert profile(result, version) == legend
            for missing in ("experimental", "full"):
                broken = copy.deepcopy(result)
                target = broken["capabilities"]
                if missing == "full":
                    target = target["semanticTokensProvider"]
                del target[missing]
                try:
                    profile(broken, version)
                except AssertionError:
                    continue
                raise AssertionError("Incomplete initialization accepted")
        uri = entry.as_uri()
        peer.open(uri, text)
        first = tokens(peer, uri, legend, 20)
        peer.change(uri, text + "let extra:Int=1;\r\n", 2)
        second = tokens(peer, uri, legend, 21)
        assert second != first
        peer.send({"method": "textDocument/didSave", "params": {"textDocument": {"uri": uri}}})
        peer.send({"method": "textDocument/didClose", "params": {"textDocument": {"uri": uri}}})
        return first, second
    finally:
        peer.close()


def mcp_call(process, method, params, rid=None):
    request = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        request["id"] = rid
    process.stdin.write(json.dumps(request).encode() + b"\n")
    process.stdin.flush()
    if rid is not None:
        assert select.select([process.stdout], [], [], 15)[0], method
        reply = json.loads(process.stdout.readline())
        assert reply.get("id") == rid and "result" in reply, reply
        return reply["result"]


def parity(payload, root, manifest, dependency, saved, version):
    cli = payload / "bin/mgn"
    command = [cli, "build", manifest, "-o", root / "program"]
    assert commands.invoke(command) == (0, b"", b"")
    # A client may point its temporary directory inside the source tree.
    # Check the live project while both services are running.
    src = root / "src"
    source_paths = set(src.rglob("*"))
    env = {"TMPDIR": str(src)} if version in ("2.0.0", "2.0.1", "2.1.0") else {}
    with patch.dict(os.environ, env):
        peer = protocol.Peer(root=root, capabilities=CAPS)
    mcp = subprocess.Popen([cli, "mcp", manifest], cwd="/", stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def findings(number):
        return peer.wait(lambda m: m.get("method") == "textDocument/publishDiagnostics"
                         and m["params"].get("uri") == dependency.as_uri()
                         and m["params"].get("version") == number)["params"]["diagnostics"]

    def diagnostics(rid):
        response = mcp_call(mcp, "tools/call", {"name": "diagnostic.list"}, rid)
        assert response["isError"] is False, response
        return response["structuredContent"]

    try:
        info = mcp_call(mcp, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"}}, 1)
        assert info["serverInfo"] == {"name": "mognitio", "version": version}
        mcp_call(mcp, "notifications/initialized", {})
        peer.open(dependency.as_uri(), saved)
        assert findings(1) == []
        assert set(src.rglob("*")) == source_paths
        before = diagnostics(2)
        assert before["complete"] and not before["data"]["diagnostics"]
        bad = saved.replace("18446744073709551616", "false")
        peer.change(dependency.as_uri(), bad, 2)
        errors = findings(2)
        assert len(errors) == 1, errors
        assert diagnostics(3) == before and commands.invoke(command) == (0, b"", b"")
        dependency.write_bytes(bad.encode())
        peer.send({"method": "textDocument/didSave", "params": {"textDocument": {"uri": dependency.as_uri()}}})
        status, out, err = commands.invoke(command)
        assert status == 1 and not out and b"src/Lib/value.mgn" in err, err
        first, last = map(int, re.search(rb"\[bytes (\d+),(\d+)\)", err).groups())
        assert bad.encode()[first:last] == b"false"
        def position(offset):
            prefix = bad.encode()[:offset].decode()
            return {"line": prefix.count("\n"), "character": len(prefix.split("\n")[-1].encode("utf-16-le")) // 2}
        span = {"start": position(first), "end": position(last)}
        assert errors[0]["range"] == span
        after = diagnostics(4)
        assert after["snapshot"] != before["snapshot"]
        assert after["data"]["diagnostics"] == [{
            "phase": errors[0]["code"], "message": errors[0]["message"],
            "location": {"path": "src/Lib/value.mgn", "range": span}}], after
        assert errors[0]["message"].encode() in err
        dependency.write_bytes(saved.encode())
        peer.change(dependency.as_uri(), saved, 3)
        assert findings(3) == [] and diagnostics(5) == before
    finally:
        mcp.stdin.close()
        try:
            assert mcp.wait(timeout=5) == 0 and not mcp.stdout.read(), mcp.stderr.read()
        finally:
            if mcp.poll() is None:
                mcp.kill()
                mcp.wait()
            peer.close()


def replace_before_initialize(payload, root, entry, text, version):
    # Wait until the generation has been opened, then remove the installation
    # path before the client supplies its workspace. Use real identity probes.
    class ReplacingPeer(protocol.Peer):
        def send(self, message):
            if message.get("method") == "initialize":
                assert select.select([self.process.stderr], [], [], 10)[0]
                assert b"Memory enforcement" in self.process.stderr.readline()
                installed.rename(removed)
            return super().send(message)

    with tempfile.TemporaryDirectory() as folder:
        installed = Path(folder) / "installed"
        removed = Path(folder) / "removed"
        shutil.copytree(payload, installed)
        with patch.object(protocol, "PAYLOAD", installed):
            peer = ReplacingPeer(root=root, capabilities=CAPS)
        try:
            assert removed.is_dir() and not installed.exists()
            legend = profile(peer.initialize["result"], version)
            peer.open(entry.as_uri(), text)
            tokens(peer, entry.as_uri(), legend, 20)
        finally:
            peer.close()
    print("PASS live native LSP generation across replacement before initialize")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", required=True, type=Path)
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--rc", action="store_true")
    channel.add_argument("--release", action="store_true")
    args = parser.parse_args()
    payload = args.payload.resolve()
    protocol.PAYLOAD = payload
    version = json.loads((payload / "identity.json").read_bytes())["version"]
    if args.release:
        assert version == "2.1.0"
    elif args.rc:
        assert version == "2.0.0-rc.2"
    else:
        assert version == "2.0.0-beta" or version.startswith("2.0.0-dev.")
    for tool, title in (("mgn", "Mognitio"), ("mognitio-lsp", "mognitio-lsp")):
        assert commands.invoke([payload / "bin" / tool, "--version"]) == (0, f"{title} {version}\n".encode(), b"")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        manifest = root / "mognitio.toml"
        manifest.write_text('[project]\nname="app"\nroot_namespace="App"\n')
        (root / "src/Lib").mkdir(parents=True)
        entry = root / "src/app.mgn"
        dependency = root / "src/Lib/value.mgn"
        saved = 'namespace App\\Lib;\r\nlet label:String="🍎"; public let value:Int=18446744073709551616;\r\n'
        text = ('namespace App;\r\nuse App\\Lib\\{value};\r\n'
                'let main:Function(List<String>):Int=function(args:List<String>):Int{discard value;0};\r\n')
        entry.write_bytes(text.encode())
        dependency.write_bytes(saved.encode())
        assert observe(root, entry, text, version, True) == observe(root, entry, text, version, False)
        if args.release:
            replace_before_initialize(payload, root, entry, text, version)
        parity(payload, root, manifest, dependency, saved, version)
        dependency.unlink()
        commands.lsp(payload, root, manifest, entry)
    print("PASS editor profile, negotiation, restart, CRLF and UTF-16 diagnostics across CLI/LSP/MCP")


if __name__ == "__main__":
    main()
