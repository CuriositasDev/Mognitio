#!/usr/bin/env python3
"""Measure native long-path tables and queries beyond public list truncation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost import analysis, client, mcp_query
from tools.selfhost.mcp_server import bounded_result, encode, response, success, RESPONSE_LIMIT


def unicode_queries(compiler, build, root):
    """Include input verification and the full index path in each deadline."""
    dependency = root / "src/Deps/lib/value.mgn"
    dependency.parent.mkdir(parents=True)
    (root / "src/app.mgn").write_text(
        "namespace App;\nuse Lib\\{revision};\nlet copy:Int=revision;\n")
    position = {"path": "src/app.mgn", "position": {"line": 2, "character": 15}}
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for text in ("x" * 4096, "😀" * 1024, "".join(map(chr, range(0x10fc00, 0x110000)))):
            assert len(text.encode()) == 4096
            raw = ("namespace Lib; //" + text + "\npublic let revision:Int=1;\n").encode()
            dependency.write_bytes(raw)
            (root / "mognitio.toml").write_text(
                '[project]\nname="app"\nroot_namespace="App"\n[dependencies.lib]\n'
                'version="1.0.0"\nroot_namespace="Lib"\n[dependencies.lib.files]\n'
                f'"value.mgn"="{hashlib.sha256(raw).hexdigest()}"\n')
            started = time.monotonic()
            reply = mcp_query.query(fd, compiler, build, "symbol.definition", position)
            location = reply["data"]["symbol"]["location"]
            assert reply["complete"] and location["path"] == "src/Deps/lib/value.mgn"
            assert location["range"]["start"] == {"line": 1, "character": 11}
            print("PASS 4096-byte comment", len(set(text)), time.monotonic() - started, flush=True)
    finally:
        os.close(fd)


def exercise(compiler, build, directory, count, report_path):
    directory.mkdir(parents=True, exist_ok=False)
    unicode_queries(compiler, build, directory / "unicode")
    root = directory / "project"
    (root / "src").mkdir(parents=True)
    components = ["A" * 50] * 15 + ["A" * 49] * 15
    relative = "/".join(components)
    namespace = "Root\\" + "\\".join(components)
    dependency_root = root / "src/Deps/levi" / relative
    dependency_root.mkdir(parents=True)
    base = "namespace " + namespace + ";\n"
    sources = {"src/app.mgn": "namespace App;\n"}
    for i in range(count):
        sources["src/Deps/levi/" + relative + "/" + f"{i:03x}.mgn"] = base
    paths = sorted(sources)
    tail = paths[-2] if paths[-1] == "src/app.mgn" else paths[-1]
    manifest_path = root / "mognitio.toml"

    def save():
        lines = ['[project]', 'name="app"', 'root_namespace="App"', '[dependencies.levi]',
                 'version="1.0.0"', 'root_namespace="Root"', '[dependencies.levi.files]']
        for path, text in sources.items():
            dest = root / path
            dest.write_bytes(text.encode())
            if path.startswith("src/Deps/levi/"):
                name = path[len("src/Deps/levi/"):]
                lines.append(json.dumps(name) + '="' + hashlib.sha256(text.encode()).hexdigest() + '"')
        text = "\n".join(lines) + "\n"
        manifest_path.write_text(text)
        return text

    manifest = save()
    metrics = []
    original_request = client.request
    original_inspect = client.inspect_reply
    request_bytes = []

    def inspect(wire, expected):
        request_bytes.append(len(wire))
        return original_inspect(wire, expected)

    def request(*args, **kwargs):
        started = time.monotonic()
        begin = len(request_bytes)
        try:
            return original_request(*args, **kwargs)
        finally:
            metrics.append({"operation": kwargs.get("profile", args[2] if len(args) > 2 else ""),
                            "seconds": time.monotonic() - started,
                            "internal_bytes": request_bytes[begin:],
                            "child_maximum_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss})

    client.inspect_reply = inspect
    analysis.request = mcp_query.request = request
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    report = {"build": build, "compiler": str(compiler), "source_count": len(sources),
              "dependency_path_utf8_bytes": len(tail.encode()), "metrics": metrics}
    try:
        started = time.monotonic()
        snapshot = mcp_query.capture(fd, build)
        report["initial_capture_seconds"] = time.monotonic() - started
        (directory / "lsp-base").mkdir()
        started = time.monotonic()
        result = analysis.analyze(compiler, build, 1, directory / "lsp-base", {
            "root": str(root), "manifest": manifest, "sources": sources})
        report["lsp_seconds"] = time.monotonic() - started
        token_count = sum(len(result["tokens"][path]) for path in sources if path.startswith("src/Deps/"))
        report["dependency_tokens"] = token_count
        assert result["complete"] and not result["diagnostics"] and token_count == 32 * count, report
        assert result["tokens"][tail][-1][1] <= len(sources[tail].encode())
        # An unsaved tail edit invalidates the pin. The manifest diagnostic
        # must reach the editor even with many more closed files than open ones.
        edited = dict(sources)
        edited[tail] += "public let broken:Int=;\n"
        begin = len(metrics)
        started = time.monotonic()
        dirty = analysis.analyze(compiler, build, 2, directory / "lsp-dirty", {
            "root": str(root), "manifest": manifest, "sources": edited, "open": [tail, "src/app.mgn"]})
        report["lsp_dirty_seconds"] = time.monotonic() - started
        report["lsp_dirty_requests"] = len(metrics) - begin
        assert not dirty["complete"] and dirty["diagnostics"][0]["path"] == "mognitio.toml"
        assert "SHA-256 mismatch" in dirty["diagnostics"][0]["message"]
        assert any(row["path"] == tail for row in dirty["diagnostics"])
        assert dirty["tokens"][tail] and dirty["tokens"]["src/app.mgn"]
        assert report["lsp_dirty_requests"] <= 2 + (count - 1 + analysis.SYNTAX_BATCH - 1) // analysis.SYNTAX_BATCH
        assert report["lsp_dirty_seconds"] < 10
        diagnostics = mcp_query.query(fd, compiler, build, "diagnostic.list", {})
        assert diagnostics["complete"] and not diagnostics["truncated"] and diagnostics["data"]["diagnostics"] == []
        # A successful diagnostics request has no T records or file table.
        assert metrics[-1]["internal_bytes"][0] < 1024

        sources[tail] = base + "public let tailValue:Int=1;\n"
        sources["src/app.mgn"] = "namespace App;\nuse " + namespace + "\\{tailValue};\nlet result:Int=tailValue;\n"
        manifest = save()
        # Query a tail declaration before obtaining any list for this snapshot.
        position = {"path": tail, "position": {"line": 1, "character": 11}}
        direct = mcp_query.query(fd, compiler, build, "symbol.definition", position)
        assert direct["data"]["symbol"]["location"]["path"] == tail
        inspected = mcp_query.query(fd, compiler, build, "project.inspect", {})
        assert len(inspected["data"]["files"]) == len(sources)
        for request_id in (1, "r" * 1000):
            bounded = bounded_result(request_id, "project.inspect", inspected)
            wire = encode(bounded)
            selected = bounded["result"]["structuredContent"]
            report.setdefault("public_lists", []).append({"id_utf8_bytes": len(encode(request_id)),
                "response_bytes": len(wire), "files": len(selected["data"]["files"])})
            assert len(wire) <= RESPONSE_LIMIT and selected["truncated"] and not selected["complete"]
            assert tail not in selected["data"]["files"]
            # The next actual item cannot fit with the real ID and both encodings.
            selected["data"]["files"].append(inspected["data"]["files"][len(selected["data"]["files"])])
            assert len(encode(response(request_id, success(selected)))) > RESPONSE_LIMIT
        position["snapshot"] = inspected["snapshot"]
        assert direct["snapshot"] == inspected["snapshot"]
        assert mcp_query.query(fd, compiler, build, "type.describe", position)["data"]["type"] == "Int"
        assert mcp_query.query(fd, compiler, build, "symbol.references", position)["data"]["references"]
        assert mcp_query.query(fd, compiler, build, "symbol.find", {"name": "tailValue"})["data"]["symbols"]
        report["status"] = "passed"
    except BaseException as fault:
        report.update(status="failed", failure_type=type(fault).__name__, failure=str(fault))
        raise
    finally:
        os.close(fd)
        report["maximum_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        report_path.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")
        print(json.dumps(report, sort_keys=True), flush=True)
        client.inspect_reply = original_inspect
        analysis.request = mcp_query.request = original_request


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--files", type=int, default=1500)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    exercise(args.compiler.resolve(), args.build, args.directory, args.files, args.report)
