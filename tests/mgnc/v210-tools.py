#!/usr/bin/env python3
"""Verify local dependency snapshots and byte-exact tool projections natively."""
import argparse
import hashlib
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost.analysis import analyze as lsp_analyze
from tools.selfhost.mcp_query import query, ToolError

DEPENDENCY = "namespace Stamp; public let revision:Int=1;\n"
APPLICATION = "namespace Docs; // 😀\r\nuse Stamp\\{revision};\r\nlet result:Int=revision;\r\n"


def manifest(text=DEPENDENCY, filename="value.mgn", version="1.0.0"):
    digest = hashlib.sha256(text.encode()).hexdigest()
    return ('[project]\nname="docs"\nroot_namespace="Docs"\n'
            '[dependencies.stamp]\nversion="' + version + '"\nroot_namespace="Stamp"\n'
            '[dependencies.stamp.files]\n"' + filename + '"="' + digest + '"\n')


def check(compiler, build):
    with tempfile.TemporaryDirectory(prefix="mgn-v210-tools-") as temporary:
        root = Path(temporary)
        source = root / "src/docs.mgn"
        dependency = root / "src/Deps/stamp/value.mgn"
        dependency.parent.mkdir(parents=True)
        source.write_bytes(APPLICATION.encode())
        dependency.write_bytes(DEPENDENCY.encode())
        config = root / "mognitio.toml"
        config.write_text(manifest())
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            def call(operation, **arguments):
                return query(fd, compiler, build, operation, arguments)

            def error(code, name, **arguments):
                try:
                    call(name, **arguments)
                except ToolError as fault:
                    assert fault.code == code, (fault.code, code, fault.message)
                    return fault
                raise AssertionError(("Expected failure", code, name))

            for key in (r'"a\u0000b"', '"' + 'x' * 8300 + '"', '"' + 'あ' * 3000 + '"'):
                config.write_text('[project]\nname="docs"\nroot_namespace="Docs"\n' + key + '="x"\n')
                fault = error("project_invalid", "project.inspect")
                assert fault.target == "mognitio.toml" and "line 4, column 1" in fault.message
                assert (r"a\u0000b" if len(key) < 100 else "...") in fault.message
                assert len(fault.message.encode()) <= 8192
            config.write_text(manifest())
            inspected = call("project.inspect")
            assert inspected["data"] == {"name": "docs", "rootNamespace": "Docs",
                                         "files": ["src/Deps/stamp/value.mgn", "src/docs.mgn"]}
            snap = inspected["snapshot"]
            point = {"path": "src/docs.mgn", "position": {"line": 2, "character": 15}, "snapshot": snap}
            definition = call("symbol.definition", **point)["data"]["symbol"]
            assert definition["name"] == "revision" and definition["location"]["path"] == "src/Deps/stamp/value.mgn", definition
            assert call("type.describe", **point)["data"]["type"] == "Int"
            references = call("symbol.references", **point)["data"]["references"]
            assert references and all(row["path"] == "src/docs.mgn" for row in references), references
            assert call("symbol.find", name="revision")["data"]["symbols"][0] == definition
            assert call("diagnostic.list")["data"]["diagnostics"] == []
            print("PASS local dependency definitions, references, types, application identity and diagnostics", flush=True)

            bad = APPLICATION.replace("revision};", "revision, absentName};")
            source.write_bytes(bad.encode())
            diagnostic = call("diagnostic.list")["data"]["diagnostics"][0]
            assert diagnostic["location"] == {"path": "src/docs.mgn", "range": {
                "start": {"line": 1, "character": 21}, "end": {"line": 1, "character": 31}}}, diagnostic
            error("analysis_incomplete", "symbol.definition", **dict(point, snapshot=call("project.inspect")["snapshot"]))
            source.write_bytes(APPLICATION.encode())
            print("PASS CRLF and supplementary Unicode retain exact diagnostic positions", flush=True)

            changed = DEPENDENCY.replace("=1", "=2")
            dependency.write_bytes(changed.encode())
            fault = error("project_invalid", "symbol.definition", **point)
            assert fault.target == "mognitio.toml" and "stamp" in fault.message, fault.message
            with tempfile.TemporaryDirectory(prefix="mgn-v210-lsp-") as directory:
                result = lsp_analyze(compiler, build, 9, Path(directory), {
                    "root": str(root), "manifest": manifest(),
                    "sources": {"src/docs.mgn": APPLICATION, "src/Deps/stamp/value.mgn": changed}})
            assert not result["complete"] and all(result["tokens"].values())
            assert result["diagnostics"][0]["path"] == "mognitio.toml", result
            config.write_text(manifest(version="9" * 9000 + ".0.1"))
            fault = error("project_invalid", "symbol.definition", **point)
            assert fault.target == "mognitio.toml" and "SHA-256 mismatch" in fault.message
            assert "src/Deps/stamp/value.mgn" in fault.message and "line 8" in fault.message
            assert fault.message.endswith("...") and len(fault.message.encode()) <= 8192
            config.write_text(manifest(changed, version="1.0.1"))
            error("snapshot_changed", "symbol.definition", **point)
            assert call("symbol.definition", **{key:value for key,value in point.items() if key != "snapshot"})["data"]["symbol"] == definition
            print("PASS hash rejection, unsaved dependency syntax fallback and updated snapshot", flush=True)

            dependency.write_bytes(b"\xff")
            fault = error("project_invalid", "diagnostic.list")
            assert fault.target == "src/Deps/stamp/value.mgn", fault.target
            dependency.write_bytes(changed.encode())
            moved = dependency.with_name("renamed.mgn")
            dependency.rename(moved)
            for snapshot in (snap, None):
                arguments = {"path": "src/Deps/stamp/value.mgn", "position": {"line": 0, "character": 28}}
                if snapshot:
                    arguments["snapshot"] = snapshot
                error("project_invalid", "symbol.definition", **arguments)
            config.write_text(manifest(changed, "renamed.mgn", "1.0.1"))
            error("snapshot_changed", "symbol.definition", path="src/Deps/stamp/value.mgn", position={"line": 0, "character": 28}, snapshot=snap)
            error("out_of_scope", "symbol.definition", path="src/Deps/stamp/value.mgn", position={"line": 0, "character": 28})
            assert call("project.inspect")["data"]["files"][0] == "src/Deps/stamp/renamed.mgn"
            print("PASS invalid UTF-8 and rename precedence with same-session recovery", flush=True)
        finally:
            os.close(fd)


def diagnostic_limits(compiler, build):
    with tempfile.TemporaryDirectory(prefix="mgn-v210-diagnostics-") as temporary:
        root = Path(temporary)
        (root / "src").mkdir()
        (root / "mognitio.toml").write_text('[project]\nname="app"\nroot_namespace="App"\n')
        paths = [f"src/{i:02d}.mgn" for i in range(10)]
        expected = [(path, line) for path in paths for line in range(1, 201)]
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for count in (200, 201):
                for path in paths:
                    (root / path).write_text("namespace App;\n" + "let x:Int=;\n" * count)
                reply = query(fd, compiler, build, "diagnostic.list", {})
                locations = [row["location"] for row in reply["data"]["diagnostics"]]
                assert [(loc["path"], loc["range"]["start"]["line"]) for loc in locations] == expected
                assert not reply["complete"] and reply["truncated"] == (count > 200)
        finally:
            os.close(fd)
    print("PASS MCP source ordering and exact file and project diagnostic limits", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--build", required=True)
    args = parser.parse_args()
    check(args.compiler.resolve(), args.build)
    diagnostic_limits(args.compiler.resolve(), args.build)
