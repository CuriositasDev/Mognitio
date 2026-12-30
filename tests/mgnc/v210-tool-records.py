#!/usr/bin/env python3
"""Reject malformed generation-local tables before projecting tool results."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost.analysis import project
from tools.selfhost.client import Reply, WorkerError, validate
from tools.selfhost.mcp_query import diagnostics, semantic_records, byte_position, ToolError
from tools.selfhost.mcp_server import failure, bounded_result, RESPONSE_LIMIT


def rejected(operation):
    try:
        operation()
    except (WorkerError, ToolError, ValueError):
        return
    raise AssertionError("Malformed tool record was accepted")


def ordered_diagnostics():
    paths = [f"src/{i:02d}.mgn" for i in range(11)]
    files = {name: b"x\n" * 201 for name in paths}
    table = tuple(field for i, name in enumerate(paths) for field in ("F", str(i), name))

    def check(records, truncated):
        reply = Reply("analysis", ("partial", *table, *records))
        data, complete, omitted = diagnostics(reply, {}, files)
        assert not complete and omitted == truncated
        return [(r["location"]["path"], r["location"]["range"]["start"]["line"],
                 r["phase"], r["message"]) for r in data["diagnostics"]]

    def row(file, line, phase="parse", message="error"):
        return "D", str(file), phase, message, "1", str(line * 2), str(line * 2 + 1)

    expected = [(path, line, "parse", "error") for path in paths[:10] for line in range(200)]
    for count, order in ((200, range(10)), (201, range(10)), (201, reversed(range(11)))):
        records = []
        for i in order:
            for j in reversed(range(count)):
                records.extend(row(i, j))
        records.extend(row(0, 0))  # A duplicate alone is not an omission.
        assert check(records, count > 200) == expected

    # An early source position arrives after the project is already full.
    # The file cap must evict from the same file, not the last file.
    records = [field for i in range(10) for j in range(200) for field in row(i, j)]
    records.extend(row(0, 0, "lex", "late"))
    records.extend(row(0, 0, "lex", "earlier"))
    assert check(records, True) == [(paths[0], 0, "lex", m) for m in ("earlier", "late")] + \
        expected[:198] + expected[200:]
    # A parse error on line two arrives after lexical errors on later lines.
    late = [field for j in range(2, 201) for field in row(0, j, "lex")]
    late.extend(row(0, 0, "lex"))
    late.extend(row(0, 1))
    assert [line for _, line, _, _ in check(late, True)] == list(range(200))
    # Invalid references and offsets beyond both cutoffs must still be checked.
    rejected(lambda: check(records + list(row(10, 201)), True))
    rejected(lambda: check(records + list(row(10, 0)) + ["N", "12", "bad", "0", "1"], True))


def main():
    ordered_diagnostics()
    files = {"mognitio.toml": b"", "src/a\\b.mgn": "a😀\r\nb".encode(), "src/z.mgn": b"let value:Int=1;"}
    table = ("F", "0", "src/a\\b.mgn", "F", "1", "src/z.mgn")

    def analysis(fields, profile="analysis", syntax_name=None):
        result = {"tokens": {path: [] for path in files}, "diagnostics": [], "complete": True}
        project(Reply("analysis", fields), {}, files, result, profile=profile, syntax_name=syntax_name)
        return result

    fields = ("checked", *table, "T", "0", "0", "1", "1", "0")
    assert analysis(fields)["tokens"]["src/a\\b.mgn"] == [[0, 1, 1, 0]]
    assert analysis(("checked",), "diagnostics")["complete"]
    partial = ("partial", *table, "D", "1", "semantic", "unknown name", "1", "4", "9",
               "N", "0", "related declaration", "0", "1")
    result = analysis(partial, "diagnostics")
    assert not result["complete"] and result["diagnostics"][0]["related"][0]["path"] == "src/a\\b.mgn"
    assert all(not rows for rows in result["tokens"].values())
    assert analysis(("syntax", "T", "0", "0", "1", "1", "0"), "syntax", "src/z.mgn")["tokens"]["src/z.mgn"]
    for malformed in (
        ("checked", *table[3:]),
        ("checked", *table[3:], *table[:3]),
        ("checked", *table, *table[:3]),
        ("checked", *table, "T", "00", "0", "1", "1", "0"),
        ("checked", *table, "T", "2", "0", "1", "1", "0"),
        ("checked", *table, "T", "0", "1", "2", "1", "0"),
        ("checked", *table, "T", "0", "1", "1", "1", "0"),
        (*fields, "T", "0", "0", "1", "1", "0"),
        ("partial", *table),
        ("partial", *table, "N", "0", "orphan", "0", "1"),
        ("partial", *table, "D", "0", "semantic", "broken", "2", "0", "1"),
        ("checked", *table, "T", "0", "0"),
    ):
        rejected(lambda malformed=malformed: analysis(malformed))
    rejected(lambda: analysis(fields, "diagnostics"))
    rejected(lambda: analysis(("syntax", "T", "1", "0", "1", "1", "0"), "syntax", "src/z.mgn"))
    rejected(lambda: analysis(("checked", *table), "syntax", "src/z.mgn"))

    aliases = {"000.mgn": "src/z.mgn", "001.mgn": "src/a\\b.mgn"}
    batch = ("syntax", "F", "0", "000.mgn", "F", "1", "001.mgn")
    result = {"tokens": {name: [] for name in files}, "diagnostics": [], "complete": False}

    def recover(fields):
        reply = Reply("analysis", fields)
        validate(reply, "syntax-batch", None)
        project(reply, aliases, files, result, profile="syntax-batch")

    recover((*batch, "T", "1", "1", "5", "0", "0"))
    assert result["tokens"]["src/a\\b.mgn"] == [[1, 5, 0, 0]]
    rejected(lambda: recover(batch[:-3]))
    rejected(lambda: recover(("syntax", *batch[4:], *batch[1:4])))
    rejected(lambda: recover((*batch, "T", "2", "0", "1", "0", "0")))
    rejected(lambda: recover(("checked", *batch[1:])))

    prefix = ("checked", "P", "app", "App", *table)
    # A reference may precede its target declaration, but must resolve by EOF.
    records = (*prefix, "R", "0", "0", "1", "1", "4", "S", "1", "4", "9", "let", "value", "Int")
    assert semantic_records(records, files)[0][2] == ["src/z.mgn", "4"]
    for malformed in (records[:-7], (*prefix, "R", "0", "0", "1", "1", "99"),
                      (*prefix, "R", "0", "0", "1", "0", "2"),
                      (*prefix, "P", "duplicate", "App"), (*prefix, "F", "2", "src/more.mgn")):
        rejected(lambda malformed=malformed: semantic_records(malformed, files))
    assert byte_position(files["src/a\\b.mgn"], {"line": 0, "character": 3}) == 5
    assert byte_position(files["src/a\\b.mgn"], {"line": 1, "character": 0}) == 7
    rejected(lambda: byte_position(files["src/a\\b.mgn"], {"line": 0, "character": 2}))
    validate(Reply("analysis", ("checked",)), "diagnostics", None)
    value = failure("project_invalid", "Hash mismatch for dependency library", "mognitio.toml")
    assert "mognitio.toml" in value["content"][0]["text"]
    rejected(lambda: failure("project_invalid", "invalid", "/tmp/private"))
    # The public prefix uses the actual ID and both JSON encodings.
    value = {"snapshot": "a" * 64, "complete": True, "truncated": False,
             "data": {"name": "app", "rootNamespace": "App", "files": ["src/" + "a" * 2100 + str(i) + ".mgn" for i in range(2100)]}}
    answer = bounded_result("r" * 100, "project.inspect", value)
    assert answer["result"]["structuredContent"]["truncated"]
    assert len(answer["result"]["structuredContent"]["data"]["files"]) < 2000
    print("PASS: generation-local tool records, UTF-16 positions, safe errors and bounded output")


if __name__ == "__main__":
    main()
