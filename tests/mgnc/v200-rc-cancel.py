#!/usr/bin/env python3
"""Exercise both orders of a token cancellation without a timing race."""
import argparse
import importlib.util
import inspect
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import time


def serve(payload, gate):
    # Import the installed coordinator, leaving its input loop and analysis
    # worker intact. The harness withholds the snapshot from the worker only.
    sys.path.insert(0, str(payload))
    from tools.selfhost.language_server import NativeServer
    from tools.selfhost.payload import COMPILER, payload_identity

    release = threading.Event()

    class Controlled(NativeServer):
        def start_worker(self, generation, *args):
            process, cleanup = super().start_worker(generation, *args)
            if self.documents:
                communicate = process.communicate

                def hold(body):
                    (gate / "waiting").touch()
                    if not release.wait(5):
                        process.kill()
                    return communicate(body)

                process.communicate = hold
            return process, cleanup

        def message(self, msg):
            if msg.get("method") == "$/cancelRequest" and msg["params"]["id"] == 20:
                assert 20 in self.pending and self.result is None
                assert self.worker and self.worker[0].poll() is None
                before = time.monotonic_ns()
                result = super().message(msg)
                # This request is detached, while shared diagnostics continue.
                assert 20 not in self.pending and self.token_job is None
                stopped = time.monotonic_ns()
                (gate / "stopped").write_text(str(stopped - before))
                release.set()
                return result
            result = super().message(msg)
            if msg.get("id") == 20:
                assert 20 in self.pending
                (gate / "pending").touch()
            return result

    if os.getpgrp() != os.getpid():
        os.setsid()
    # This fixture borrows the installed payload. Observe release without
    # deleting the caller's files, and keep supporting pre-release servers.
    args = (payload, payload_identity(payload), payload / COMPILER)
    if "release_session" not in inspect.signature(NativeServer).parameters:
        return Controlled(*args).run()
    released = threading.Event()
    status = Controlled(*args, release_session=released.set).run()
    assert released.is_set()
    return status


def run(payload):
    spec = importlib.util.spec_from_file_location("editor", Path(__file__).with_name("v200-beta-editor.py"))
    editor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(editor)
    with tempfile.TemporaryDirectory() as temp:
        gate = Path(temp)
        launcher = gate / "bin/mognitio-lsp"
        launcher.parent.mkdir()
        command = [sys.executable, "-IB", str(Path(__file__).resolve()), "--payload", str(payload), "--serve", temp]
        launcher.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n")
        launcher.chmod(0o700)
        root = gate / "project"
        (root / "src").mkdir(parents=True)
        (root / "mognitio.toml").write_text('[project]\nname="app"\nroot_namespace="App"\n')
        path = root / "src/app.mgn"
        source = "namespace App;\nlet main:Function(List<String>):Int=function(args:List<String>):Int{0};\n"
        path.write_text(source)
        uri = path.as_uri()
        editor.protocol.PAYLOAD = gate
        peer = editor.protocol.Peer(root=root, capabilities=editor.CAPS)
        try:
            legend = peer.initialize["result"]["capabilities"]["semanticTokensProvider"]["legend"]
            peer.open(uri, source)
            peer.send({"method": "textDocument/semanticTokens/full", "id": 20,
                       "params": {"textDocument": {"uri": uri}}})
            deadline = time.monotonic() + 4
            while not all((gate / marker).exists() for marker in ("waiting", "pending")):
                if time.monotonic() >= deadline or peer.process.poll() is not None:
                    raise AssertionError("In-flight request was not observed")
                time.sleep(0.005)
            sent = time.monotonic_ns()
            peer.send({"method": "$/cancelRequest", "params": {"id": 20}})
            reply = peer.wait(lambda message: message.get("id") == 20, timeout=3)
            elapsed = time.monotonic_ns() - sent
            assert elapsed <= 3_000_000_000 and reply["error"]["code"] == -32800
            data = editor.tokens(peer, uri, legend, 21)
            assert int((gate / "stopped").read_text()) <= 1_000_000_000
            peer.send({"method": "$/cancelRequest", "params": {"id": 21}})
            assert editor.tokens(peer, uri, legend, 22) == data
        finally:
            peer.close()
        ids = [message["id"] for message in peer.events if "id" in message and "method" not in message]
        assert ids == [1, 20, 21, 22, 999], ids
        assert any(m.get("method") == "textDocument/publishDiagnostics" and
                   m["params"]["uri"] == uri and m["params"]["version"] == 1 and
                   m["params"]["diagnostics"] == [] for m in peer.events)
        try:
            os.killpg(peer.process.pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("LSP process group still exists after shutdown")
        print("RC_CANCEL_OK pending=1 late=1 refetch=2 responses=5")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--serve", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        sys.exit(serve(args.payload.resolve(), args.serve))
    run(args.payload.resolve())
