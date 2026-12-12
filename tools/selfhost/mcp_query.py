"""Read one pinned project and project native, generation-local semantic records."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from tools.lsp.snapshot import PROJECT_BYTES, SOURCE_BYTES, SOURCE_COUNT, position_steps
from tools.selfhost.analysis import project
from tools.selfhost.client import WorkerError, WorkerLimit, decimal, request

MANIFEST = "mognitio.toml"
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class ToolError(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class Snapshot:
    digest: str
    files: dict
    stamps: dict


def capture(root_fd, build):
    """Open each entry relative to its already-open parent, never to a supplied path."""
    deadline = time.monotonic() + 5
    files, stamps, seen = {}, {}, set()
    entries = total = 0

    def check_limit(condition=False):
        if condition or time.monotonic() > deadline:
            raise ToolError("limit_exceeded")

    def unchanged(fd, before):
        if stamp(os.fstat(fd)) != stamp(before):
            raise ToolError("snapshot_changed")

    def read(parent, leaf, path, before):
        nonlocal total
        if not stat.S_ISREG(before.st_mode) or (before.st_dev, before.st_ino) in seen:
            raise ToolError("project_invalid")
        seen.add((before.st_dev, before.st_ino))
        check_limit(before.st_size > SOURCE_BYTES)
        if path != MANIFEST:
            total += before.st_size
            check_limit(len(files) > SOURCE_COUNT or total > PROJECT_BYTES)
        with os.fdopen(os.open(leaf, READ, dir_fd=parent), "rb") as stream:
            unchanged(stream.fileno(), before)
            data = stream.read(before.st_size + 1)
            unchanged(stream.fileno(), before)
        if len(data) != before.st_size:
            raise ToolError("snapshot_changed")
        files[path] = data
        stamps[path] = stamp(before)

    def walk(parent, leaf, path, before, depth):
        nonlocal entries
        check_limit(depth > 64)
        if not stat.S_ISDIR(before.st_mode):
            raise ToolError("project_invalid")
        fd = os.open(leaf, READ | os.O_DIRECTORY, dir_fd=parent)
        try:
            unchanged(fd, before)
            with os.scandir(fd) as children:
                for child in children:
                    entries += 1
                    check_limit(entries > 65536)
                    name = child.name
                    name.encode("utf-8", "strict")
                    current = path + "/" + name
                    info = child.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        walk(fd, name, current, info, depth + 1)
                    elif not stat.S_ISREG(info.st_mode):
                        raise ToolError("project_invalid")
                    elif name.endswith(".mgn"):
                        read(fd, name, current, info)
            unchanged(fd, before)
        finally:
            os.close(fd)

    try:
        read(root_fd, MANIFEST, MANIFEST, os.stat(MANIFEST, dir_fd=root_fd, follow_symlinks=False))
        walk(root_fd, "src", "src", os.stat("src", dir_fd=root_fd, follow_symlinks=False), 0)
    except (OSError, UnicodeError) as error:
        raise ToolError("project_invalid") from error
    digest = hashlib.sha256()
    for part in (build.encode(), files[MANIFEST]):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    for name in sorted(files.keys() - {MANIFEST}):
        for part in (name.encode(), files[name]):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    check_limit()
    return Snapshot(digest.hexdigest(), files, stamps)


def byte_position(data, position):
    """Translate only actual UTF-16 boundaries, without clamping to a nearby token."""
    start = 0
    line = 0
    for match in re.finditer(rb"\r\n?|\n", data):
        if line == position["line"]:
            end = match.start()
            break
        start = match.end()
        line += 1
    else:
        end = len(data)
    if line != position["line"]:
        raise ToolError("invalid_argument")
    try:
        units = data[start:end].decode().encode("utf-16-le")
        stop = 2 * position["character"]
        if stop > len(units):
            raise ToolError("invalid_argument")
        return start + len(units[:stop].decode("utf-16-le").encode())
    except UnicodeDecodeError as error:
        raise ToolError("invalid_argument" if error.encoding == "utf-16-le" else "analysis_incomplete") from error


def locations(files, ranges):
    """Convert all selected byte spans per file in a single pass, as for LSP."""
    needed = defaultdict(set)
    for path, start, end in ranges:
        needed[path].update((start, end))
    by_path = {}
    for path, offsets in needed.items():
        steps = position_steps(files[path].decode(), offsets)
        try:
            while True:
                next(steps)
        except StopIteration as done:
            by_path[path] = done.value
    return {(path, start, end): {"path": path, "range": {
                "start": by_path[path][start], "end": by_path[path][end]}}
            for path, start, end in ranges}


def diagnostics(reply, names, files):
    result = {"diagnostics": [], "complete": True, "tokens": {path: [] for path in files}}
    project(reply, names, files, result)
    rows = sorted(result["diagnostics"], key=lambda d: (
        d["path"], -1 if d["start"] is None else d["start"], d["end"], d["phase"], d["message"]))
    if not rows and not result["complete"]:
        raise ToolError("analysis_failed")
    selected, counts = [], defaultdict(int)
    # Count actual omissions per source, not the LSP projection's early warning.
    truncated = len(rows) > 2000
    for row in rows:
        path = row["path"]
        if counts[path] >= 200 or len(selected) >= 2000:
            truncated = True
            continue
        counts[path] += 1
        span = (path, row["start"], row["end"]) if row["start"] is not None and path != MANIFEST else None
        selected.append((row, span))
    index = locations(files, [span for _, span in selected if span])
    items = [{"phase": row["phase"], "message": row["message"], "location": index.get(span)}
             for row, span in selected]
    return {"diagnostics": items}, result["complete"] and not truncated, truncated


def semantic_records(fields, files):
    widths = {"S": 7, "R": 6, "V": 5, "K": 4, "X": 4, "P": 3}
    i = 1
    while i < len(fields):
        tag = fields[i]
        width = widths.get(tag)
        if width is None or i + width > len(fields):
            raise WorkerError("Invalid native index record")
        if tag != "P":
            path, first, last, *values = fields[i + 1:i + width]
            if path == MANIFEST or path not in files:
                raise WorkerError("Foreign index path")
            data = files[path]
            start, end = decimal(first, len(data)), decimal(last, len(data))
            if start > end or any(p < len(data) and data[p] & 0xc0 == 0x80 for p in (start, end)):
                raise WorkerError("Invalid index span")
            yield tag, (path, start, end), values
        i += width


def describe(records, path, point):
    token = excluded = False
    binding = None
    best = None
    for tag, (source, start, end), values in records:
        if source != path or not start <= point < end:
            continue
        if tag == "S":
            binding = values[2] if values[0] in ("let", "var", "parameter", "valueParameter", "template") else ""
        elif tag == "K":
            token = True
        elif tag == "X":
            excluded = True
        elif tag == "V" and (best is None or end - start < best[0]):
            # Checked children precede their parents for equal source extents.
            best = end - start, values[0]
    value = binding
    if value is None and token and not excluded and best is not None:
        value = best[1]
    if not value:
        raise ToolError("not_found")
    return {"type": value}


def symbols(records, files, name, args, point):
    declarations, references = {}, defaultdict(set)
    targets = set()
    for tag, span, values in records:
        path, start, end = span
        if tag == "S":
            kind, identifier, _ = values
            key = path, start
            if not kind or not identifier or start == end:
                raise WorkerError("Invalid declaration record")
            declarations[key] = span, kind, identifier
        elif tag == "R":
            target, offset = values
            if target not in files or target == MANIFEST:
                raise WorkerError("Invalid declaration path")
            key = target, decimal(offset, len(files[target]))
            if key != (path, start):
                references[key].add(span)
        else:
            continue
        if path == args.get("path") and start <= point < end:
            targets.add(key)

    def describe_symbols(rows):
        index = locations(files, [row[0] for row in rows])
        return [{"name": identifier, "kind": kind, "location": index[span]} for span, kind, identifier in rows]

    if name == "symbol.find":
        matches = sorted(item for item in declarations.values() if item[2] == args["name"])
        return {"symbols": describe_symbols(matches)}
    if not targets:
        raise ToolError("not_found")
    if len(targets) != 1 or not targets.issubset(declarations):
        raise ToolError("analysis_incomplete")
    key = targets.pop()
    if name == "symbol.definition":
        return {"symbol": describe_symbols([declarations[key]])[0]}
    spans = sorted(references[key])
    index = locations(files, spans)
    return {"references": [index[span] for span in spans]}


def analyze(compiler, build, name, args, snapshot):
    files = snapshot.files
    if "snapshot" in args and args["snapshot"] != snapshot.digest:
        raise ToolError("snapshot_changed")
    point = None
    if "path" in args:
        if args["path"] not in files or args["path"] == MANIFEST:
            raise ToolError("out_of_scope")
        point = byte_position(files[args["path"]], args["position"])
    profile = {"diagnostic.list": "analysis", "project.inspect": "inspect"}.get(name, "index")
    with tempfile.TemporaryDirectory(prefix="mgn-query-") as directory:
        root = Path(directory)
        (root / "src").mkdir()
        names = {}
        for path, data in files.items():
            dest = root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as handle:
                handle.write(data)
            dest.chmod(0o400)
            names[str(dest)] = path
        reply = request(compiler, build, profile, generation="1", path=root / MANIFEST, timeout=10)
    fields = reply.fields
    if reply.status == "diagnostic":
        if fields[0] == "2" or fields[1] == MANIFEST:
            raise ToolError("project_invalid")
        if fields[0] == "3":
            raise ToolError("analysis_failed")
    if name == "diagnostic.list":
        return diagnostics(reply, names, files)
    if reply.status != "analysis" or fields[0] != "checked":
        raise ToolError("analysis_incomplete")
    if name == "project.inspect":
        if len(fields) != 4 or fields[1] != "P":
            raise WorkerError("Missing validated project")
        data = {"name": fields[2], "rootNamespace": fields[3], "files": sorted(files.keys() - {MANIFEST})}
    else:
        records = semantic_records(fields, files)
        if name == "type.describe":
            data = describe(records, args["path"], point)
        else:
            data = symbols(records, files, name, args, point)
    return data, True, False


def query(root_fd, compiler, build, name, arguments):
    snapshot = capture(root_fd, build)
    try:
        data, complete, truncated = analyze(compiler, build, name, arguments, snapshot)
    except (TimeoutError, MemoryError, WorkerLimit) as error:
        raise ToolError("limit_exceeded") from error
    except WorkerError as error:
        raise ToolError("analysis_failed") from error
    finally:
        try:
            current = capture(root_fd, build)
        except ToolError as error:
            raise ToolError("snapshot_changed") from error
        if current.digest != snapshot.digest or current.stamps != snapshot.stamps:
            raise ToolError("snapshot_changed")
    return {"snapshot": snapshot.digest, "complete": complete, "truncated": truncated, "data": data}
