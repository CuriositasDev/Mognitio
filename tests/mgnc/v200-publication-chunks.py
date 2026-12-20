#!/usr/bin/env python3
"""Check the native publisher's request size, progress and atomic commit."""
import argparse
import hashlib
import json
import stat
import subprocess
import sys
from pathlib import Path

LIMIT = 128 * 1024
OBSERVER = Path(__file__).with_name("publication-observe.py")


def fixture(size, mode):
    # Double immutable chunks. Give each boundary a distinct byte so that
    # repeating an earlier complete chunk cannot produce the expected file.
    code = [r"""namespace App;
use Std\Numeric\{Bits};
use Std\Binary\{Bytes,bytesFromBits,publishFile,BinaryFileMode,BinaryOutputError};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 var body:Bytes=bytesFromBits(List<Bits<8>>[]);
 let b0:Bytes=bytesFromBits(List<Bits<8>>[Bits<8>{165}]);"""]
    for i in range(1, LIMIT.bit_length() - 1):
        code.append(f" let b{i}:Bytes=b{i-1}->concat(b{i-1});")
    expected = bytearray()
    for i, offset in enumerate(range(0, size, LIMIT)):
        count = min(LIMIT, size - offset) - 1
        code.append(f" body=body->concat(bytesFromBits(List<Bits<8>>[Bits<8>{{{i}}}]));")
        expected += bytes([i]) + b"\xa5" * count
        for j in range(count.bit_length()):
            if count & (1 << j):
                code.append(f" body=body->concat(b{j});")
    code.append(' branch on publishFile("output",body,BinaryFileMode::' + mode +
                '){Result<Unit,BinaryOutputError>::Ok(u:Unit)=>0,'
                'Result<Unit,BinaryOutputError>::Err(e:BinaryOutputError)=>7}\n};\n')
    return "\n".join(code), expected


def observe(folder, image, expected, mode, rules, success):
    folder.mkdir()
    path = folder / "output"
    log = folder.parent / (folder.name + ".json")
    result = subprocess.run(
        [sys.executable, "-IB", OBSERVER, "--report", log,
         "--rules", json.dumps(rules), image],
        cwd=folder, capture_output=True, timeout=90, umask=0o022)
    assert (result.returncode, result.stdout, result.stderr) == (
        0 if success else 7, b"", b""), (folder, result)
    events = json.loads(log.read_bytes())["events"]
    writes = [e for e in events if e["call"] == 1]
    commits = [e for e in events if e["call"] == 316]
    assert len(commits) == int(success)
    progress = 0
    for e in writes:
        fd, address, count = e["arguments"][:3]
        assert fd == e["owned"]["file"] and e["owned"]["temp_owned"] == 1
        assert address == writes[0]["arguments"][1] + progress
        assert count == min(len(expected) - progress, LIMIT) > 0, (folder, count, progress)
        n = e.get("reported_return", e["kernel_return"])
        if n == -4:
            continue
        if n <= 0:
            assert not success and e is writes[-1]
            break
        assert n <= count
        progress += n
    assert list(folder.iterdir()) == ([path] if success else [])
    if success:
        assert progress == len(expected) and path.read_bytes() == expected
        assert stat.S_IMODE(path.stat().st_mode) == (0o755 if mode == "Executable" else 0o644)
        if writes:
            assert events.index(writes[-1]) < events.index(commits[0])
    else:
        assert progress == LIMIT
    return dict(case=folder.name, size=len(expected), writes=len(writes),
                sha256=hashlib.sha256(log.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--compiler", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    rows = []
    for n in (0, LIMIT - 1, LIMIT, LIMIT + 1, 17 * LIMIT + 23):
        mode = "Executable" if n >= LIMIT else "Data"
        source, expected = fixture(n, mode)
        project = root / str(n)
        project.mkdir()
        src = project / "app.mgn"
        src.write_text(source)
        image = project / "publish"
        build = subprocess.run([args.compiler.resolve(), "build", src, "-o", image],
                               capture_output=True, timeout=180)
        assert (build.returncode, build.stdout, build.stderr) == (0, b"", b""), build
        rows.append(observe(project / "normal", image, expected, mode, [], True))
        if n > 2 * LIMIT:
            for label, action, success in [
                    ("short", {"limit": 17}, True),
                    ("interrupted", {"return": -4}, True),
                    ("zero", {"return": 0}, False),
                    ("no-space", {"return": -28}, False)]:
                rules = [dict(call=1, ordinal=2, **action)]
                rows.append(observe(project / label, image, expected, mode, rules, success))
    (root / "results.json").write_text(json.dumps(rows, indent=2) + "\n")
    print(f"PUBLICATION_CHUNKS_OK limit={LIMIT} cases={len(rows)}")


if __name__ == "__main__":
    main()
