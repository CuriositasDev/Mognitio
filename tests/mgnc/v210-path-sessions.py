#!/usr/bin/env python3
"""Check exact path spelling, input precedence, and recovery over stdio."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile


def load_peer(relative):
    path = Path(__file__).resolve().parents[1] / relative
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mcp = load_peer("mgnc/v200-beta-mcp.py")
lsp = load_peer("v015-toolchain.py")


def exercise(cli, root, manifest, peer, editor):
    inspected = mcp.data(peer.call("project.inspect"))
    assert inspected["data"]["files"] == sorted(SOURCES)
    assert mcp.data(peer.call("diagnostic.list"))["data"]["diagnostics"] == []
    for name in SOURCES:
        point = dict(mcp.point(1, 4, inspected["snapshot"]), path=name)
        symbol = mcp.data(peer.call("symbol.definition", point))["data"]["symbol"]
        assert symbol["location"]["path"] == name, symbol
        assert mcp.data(peer.call("type.describe", point))["data"]["type"] == "Int"
        assert mcp.data(peer.call("symbol.references", point))["data"]["references"] == []
    print("PASS distinct literal, nested and extension-only file names", flush=True)

    old = root / "src/a\\b.mgn"
    new = root / "src/new.mgn"
    old.rename(new)
    manifest.write_text("invalid [")
    for operation in ("symbol.definition", "symbol.references", "type.describe"):
        for snap in (inspected["snapshot"], None):
            point = dict(mcp.point(1, 4, snap), path="src/a\\b.mgn")
            assert mcp.error(peer.call(operation, point)) == "project_invalid"
            assert mcp.error(peer.call(operation, dict(point, path="src/../other"))) == "out_of_scope"
    manifest.write_text(mcp.MANIFEST)
    point = dict(mcp.point(1, 4), path="src/a\\b.mgn")
    assert mcp.error(peer.call("symbol.definition", dict(point, snapshot=inspected["snapshot"]))) == "snapshot_changed"
    assert mcp.error(peer.call("symbol.definition", point)) == "out_of_scope"
    mcp.data(peer.call("symbol.definition", dict(point, path="src/new.mgn")))
    new.rename(old)
    print("PASS invalid manifest before stale snapshot before membership", flush=True)

    # The unsaved buffer has a semantic error but is syntactically correct.
    # Its diagnostic must go away during syntax-only fallback, then return.
    uri = old.as_uri()
    editor.open(uri, SOURCES["src/a\\b.mgn"].replace("Int", "Bool"))

    def diagnostics():
        message = editor.wait(lambda event: event.get("method") == "textDocument/publishDiagnostics"
                              and event["params"]["uri"] == uri and event["params"].get("version") == 1)
        return message["params"]["diagnostics"]

    def refresh():
        editor.send({"method": "workspace/didChangeWatchedFiles",
                     "params": {"changes": [{"uri": uri, "type": 2}]}})

    assert diagnostics()
    for i, leaf in enumerate((b"bad\xff", b"bad\xff.txt", b"bad\xff.mgn")):
        path = os.fsencode(root / "src") + b"/" + leaf
        if i == 0:
            os.mkdir(path)
        else:
            with open(path, "xb"):
                pass
        bad = subprocess.run([cli, "run", manifest], capture_output=True, timeout=20)
        assert bad.returncode == 2 and b"io" in bad.stderr and not bad.stdout, bad
        assert mcp.error(peer.call("project.inspect")) == "project_invalid"
        refresh()
        editor.wait(lambda event: event.get("method") == "window/showMessage"
                    and "UTF-8" in event["params"]["message"])
        assert diagnostics() == []
        assert editor.tokens(uri, 20 + i)["result"]["data"]
        os.rename(path, root / "src" / f"fixed-{i}.txt")
        refresh()
        assert diagnostics()
        assert mcp.data(peer.call("project.inspect"))["snapshot"] == inspected["snapshot"]
    editor.change(uri, SOURCES["src/a\\b.mgn"], 2)
    editor.wait(lambda event: event.get("method") == "textDocument/publishDiagnostics"
                and event["params"].get("version") == 2 and not event["params"]["diagnostics"])
    print("PASS invalid names and same-session recovery", flush=True)


SOURCES = {
    "src/.mgn": "namespace App;\nlet dot:Int=1;\n",
    "src/a\\b.mgn": "namespace App;\nlet literal:Int=2;\n",
    "src/a/b.mgn": "namespace App\\a;\nlet nested:Int=3;\n",
    "src/app.mgn": "namespace App;\nlet entry:Int=4;\n"
                   "let main:Function(List<String>):Int=function(args:List<String>):Int{0};\n",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    lsp.PAYLOAD = parser.parse_args().payload.resolve()
    cli = lsp.PAYLOAD / "bin/mgn"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manifest = root / "mognitio.toml"
        manifest.write_text(mcp.MANIFEST)
        for name, text in SOURCES.items():
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(text)
        subprocess.run([cli, "run", manifest], check=True, timeout=20)
        peer = mcp.Peer(cli, manifest, root)
        try:
            peer.initialize()
            editor = lsp.Peer(root)
            try:
                exercise(cli, root, manifest, peer, editor)
            finally:
                editor.close()
        finally:
            peer.close()


if __name__ == "__main__":
    main()
