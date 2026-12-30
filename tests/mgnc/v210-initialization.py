#!/usr/bin/env python3
"""Check reachable initialization order with an explicitly selected mgn CLI.

Run with --mgn /path/to/mgn --output /path/to/new-evidence-directory.
Every fixture and command result is retained in the output directory. All
fixtures use a single source root, so the same checks can reproduce the
initialization-order regression in earlier releases.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


IO = "use Std\\Io\\{writeStdout,IoError};\n"
MAIN = "let main:Function(List<String>):Int=function(args:List<String>):Int{0};\n"
TEST = "@test let one:Function():Unit=function():Unit{assert true;};\n"
MANIFEST = '[project]\nname="app"\nroot_namespace="Demo"\n'


def source(text):
    return "namespace Demo;\n" + text


def effect(name, imports="", extra=""):
    return source(imports + IO + "public let " + name.lower()
                  + ':Result<Unit,IoError>=writeStdout("' + name + '");\n' + extra)


def fixtures():
    """Expected sequences are independent, hand-computed graph oracles."""
    result = []
    for expected, dependency in (("BZA", "Z"), ("BAZ", "B")):
        for reverse in (False, True):
            imports = "z,a" if expected == "BAZ" else "b,a"
            if not reverse:
                imports = ",".join(reversed(imports.split(",")))
            files = {
                "A.mgn": effect("A", "use Demo\\{" + dependency.lower() + "};\n"),
                "B.mgn": effect("B"),
                "Z.mgn": effect("Z"),
                "app.mgn": source("use Demo\\{" + imports + "};\n" + MAIN + TEST),
            }
            result.append((expected.lower() + ("-reverse" if reverse else "-forward"),
                           files, expected, [("app.mgn", "one", expected)]))
    result.append(("two-names-one-file", {
        "B.mgn": effect("B", extra='public let other:Result<Unit,IoError>=writeStdout("b");\n'),
        "app.mgn": source("use Demo\\{b,other};\n" + MAIN + TEST),
    }, "Bb", [("app.mgn", "one", "Bb")]))
    result.append(("diamond-and-unreachable", {
        "A.mgn": effect("A", "use Demo\\{b};\n"),
        "B.mgn": effect("B"),
        "C.mgn": effect("C", "use Demo\\{b};\n"),
        "U.mgn": source('let unreachable:Int=panic{"unreachable initializer"};\n'),
        "app.mgn": source("use Demo\\{c,a};\n" + MAIN + TEST),
    }, "BAC", [("app.mgn", "one", "BAC")]))
    # Each selected test must rerun A's initializer, and B must see only B.
    independent = "".join(
        "@test let " + name + ":Function():Unit=function():Unit{"
        "assert true;};\n"
        for name in ("first", "second"))
    result.append(("test-isolation", {
        "A.mgn": effect("A", extra=independent),
        "B.mgn": effect("B", extra=TEST),
        "U.mgn": source('let unreachable:Int=panic{"unreachable initializer"};\n'),
        "app.mgn": source(IO + 'let marker:Result<Unit,IoError>=writeStdout("M");\n' + MAIN),
    }, "M", [("A.mgn", "first", "A"), ("A.mgn", "second", "A"), ("B.mgn", "one", "B")]))
    result.append(("type-only-import", {
        "T.mgn": effect("T", extra="public type Token=product{value:Int;};\n"),
        "app.mgn": source("use Demo\\{Token};\n" + MAIN + TEST),
    }, "T", [("app.mgn", "one", "T")]))
    # Inserting A must move it ahead of the remaining eight ready files.
    wide = {letter + ".mgn": effect(letter) for letter in "BCDEFGHIJ"}
    wide["A.mgn"] = effect("A", "use Demo\\{b};\n")
    wide["app.mgn"] = source("use Demo\\{j,i,h,g,f,e,d,c,a};\n" + MAIN + TEST)
    result.append(("many-ready", wide, "BACDEFGHIJ", [("app.mgn", "one", "BACDEFGHIJ")]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mgn", type=Path, required=True, help="CLI under test")
    parser.add_argument("--output", type=Path, required=True, help="New directory for all inputs and results")
    parser.add_argument("--timeout", type=float, default=60, help="Seconds allowed per command")
    args = parser.parse_args()
    cli = args.mgn.resolve(strict=True)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    temp = output / "tmp"
    temp.mkdir()
    environment = os.environ.copy()
    environment["TMPDIR"] = str(temp)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    failures = []
    results = []

    def invoke(directory, name, command):
        print("RUN", directory.name, name, flush=True)
        record = {"case": directory.name, "operation": name,
                  "command": [os.fspath(part) for part in command], "cwd": str(directory)}
        try:
            process = subprocess.run(command, cwd=directory, env=environment,
                                     capture_output=True, timeout=args.timeout)
            record.update(returncode=process.returncode, timed_out=False)
            stdout, stderr = process.stdout, process.stderr
        except subprocess.TimeoutExpired as error:
            record.update(returncode=None, timed_out=True)
            stdout, stderr = error.stdout or b"", error.stderr or b""
        except OSError as error:
            record.update(returncode=None, timed_out=False, error=str(error))
            stdout, stderr = b"", str(error).encode()
        (directory / (name + ".stdout")).write_bytes(stdout)
        (directory / (name + ".stderr")).write_bytes(stderr)
        (directory / (name + ".json")).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        results.append(record)
        print(json.dumps(record, sort_keys=True), flush=True)
        print("stdout:", repr(stdout), "stderr:", repr(stderr), flush=True)
        return record["returncode"], stdout, stderr

    def check(label, actual, expected):
        if actual != expected:
            failures.append(label)
            print("FAIL", label, "expected", repr(expected), "actual", repr(actual), flush=True)

    for name, files, expected, tests in fixtures():
        directory = output / name
        src = directory / "src"
        src.mkdir(parents=True)
        inputs = {"mognitio.toml": MANIFEST}
        inputs.update({"src/" + path: text for path, text in files.items()})
        print("INPUTS", name, json.dumps(inputs, sort_keys=True), flush=True)
        for path, text in inputs.items():
            (directory / path).write_text(text, encoding="utf-8")
        input_hashes = {path: hashlib.sha256((directory / path).read_bytes()).hexdigest()
                        for path in inputs}
        (directory / "inputs.json").write_text(json.dumps(input_hashes, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        check(name + "/run", invoke(directory, "run", [cli, "run", "mognitio.toml"]),
              (0, expected.encode(), b""))
        executable = directory / "application"
        build = invoke(directory, "build", [cli, "build", "mognitio.toml", "-o", executable])
        check(name + "/build", build, (0, b"", b""))
        if build[0] == 0 and executable.is_file():
            check(name + "/standalone", invoke(directory, "standalone", [executable]),
                  (0, expected.encode(), b""))
        else:
            failures.append(name + "/standalone-not-run")
            print("NOT RUN", name, "standalone: build did not produce an executable", flush=True)
        stdout = "".join("PASS src/" + path + "::Demo::" + test + "\n" for path, test, _ in tests)
        count = len(tests)
        stdout += f"tests: total={count} passed={count} failed=0 errors=0 aborted=0 not_run=0\n"
        stderr = "".join("output src/" + path + "::Demo::" + test + " stdout: "
                         + json.dumps(capture) + "\n" for path, test, capture in tests)
        check(name + "/test", invoke(directory, "test", [cli, "test", "mognitio.toml"]),
              (0, stdout.encode(), stderr.encode()))
        check(name + "/unchanged-inputs",
              {path: hashlib.sha256((directory / path).read_bytes()).hexdigest() for path in inputs}, input_hashes)
    summary = {"cases": len(fixtures()), "commands": len(results), "failures": failures}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, sort_keys=True), flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
