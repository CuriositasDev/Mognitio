"""Read one pinned project and project native, generation-local semantic records."""
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from tools.lsp.snapshot import PROJECT_BYTES, SOURCE_BYTES, SOURCE_COUNT, position_steps
from tools.selfhost.analysis import project, file_table, file_reference, source_offsets
from tools.selfhost.client import WorkerError, WorkerLimit, decimal, request

MANIFEST = "mognitio.toml"
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class ToolError(Exception):
    def __init__(self, code, message="", target=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.target = target


def stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class Snapshot:
    digest: str
    files: dict
    stamps: dict
    directories: dict


def capture(root_fd, build, *, previous=None, deadline=None):
    """Inventory the pinned tree before reading any source through its parents."""
    end = time.monotonic() + 5
    if deadline is not None:
        end = min(end, deadline)
    files, stamps, directories, seen = {}, {}, {}, {}
    entries = total = 0

    def check_limit(condition=False):
        if condition or time.monotonic() >= end:
            raise ToolError("limit_exceeded")

    def changed(condition):
        if condition:
            raise ToolError("snapshot_changed")

    active_path = MANIFEST

    def inspect(parent, name, *, inode=None, known=False, unrelated=False):
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            if unrelated:
                return None
            changed(known or inode is not None)
            raise
        if unrelated:
            # A regular sibling can disappear or be replaced with another
            # regular file. A new directory can hide sources, even on inode reuse.
            changed(not stat.S_ISREG(info.st_mode))
        else:
            changed(inode is not None and info.st_ino != inode)
        return info

    def directory_entries(fd, path, *, recheck=False):
        # Preserve the observed type as well as the inode across the stat window.
        result = {}
        with os.scandir(fd) as children:
            for child in children:
                check_limit(len(result) >= 65536)
                try:
                    child.name.encode("utf-8", "strict")
                except UnicodeError as error:
                    changed(recheck or previous is not None)
                    raise ToolError("project_invalid", "An entry name is not strict UTF-8", path) from error
                changed(child.name in result)
                unrelated = not child.name.endswith(".mgn") and child.is_file(follow_symlinks=False)
                result[child.name] = child.inode(), unrelated
        return result

    def verify_node(before, after):
        changed((before.st_dev, before.st_ino, stat.S_IFMT(before.st_mode)) !=
                (after.st_dev, after.st_ino, stat.S_IFMT(after.st_mode)))
        if not stat.S_ISDIR(before.st_mode):
            changed(stamp(before) != stamp(after))

    @contextmanager
    def opened(parent, name, before):
        flags = READ | (os.O_DIRECTORY if stat.S_ISDIR(before.st_mode) else 0)
        try:
            fd = os.open(name, flags, dir_fd=parent)
            try:
                verify_node(before, os.fstat(fd))
                yield fd
                verify_node(before, os.fstat(fd))
                verify_node(before, inspect(parent, name, known=True))
            finally:
                os.close(fd)
        except OSError:
            # An access failure alone is not evidence of an edit.
            verify_node(before, inspect(parent, name, known=True))
            raise

    def record(path, info):
        nonlocal total
        if previous is not None:
            changed(previous.stamps.get(path) != stamp(info))
        identity = info.st_dev, info.st_ino
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("project_invalid", "Expected a regular input file", path)
        if identity in seen:
            raise ToolError("project_invalid", "Duplicate physical input also used by " + seen[identity], path)
        seen[identity] = path
        check_limit(info.st_size > SOURCE_BYTES)
        if path != MANIFEST:
            total += info.st_size
            check_limit(len(stamps) > SOURCE_COUNT or total > PROJECT_BYTES)
        stamps[path] = stamp(info)

    @contextmanager
    def check_directory(fd, path, before, names, selected):
        # A timestamp alone is not evidence of a different set of inputs.
        # Do not mask a known change with a time limit during re-enumeration.
        check = True
        try:
            yield
        except ToolError as error:
            check = error.code == "project_invalid"
            raise
        finally:
            if check and stamp(os.fstat(fd)) != stamp(before):
                current = directory_entries(fd, path, recheck=True)
                for name in names.keys() | current.keys():
                    if names.get(name) == current.get(name):
                        continue
                    # A changed directory can hide sources. For other siblings
                    # ignore only regular non-inputs, never links or devices.
                    changed(name in selected or (name in names and not names[name][1]))
                    if name in current:
                        inode, unrelated = current[name]
                        changed(not unrelated)
                        inspect(fd, name, inode=inode, unrelated=unrelated)

    def inventory(parent, leaf, path, before, depth):
        nonlocal entries, active_path
        active_path = path
        check_limit(depth > 64)
        identity = before.st_dev, before.st_ino
        if previous is not None and path in previous.directories:
            changed(previous.directories[path] != identity)
        if not stat.S_ISDIR(before.st_mode):
            changed(previous is not None)
            raise ToolError("project_invalid", "Expected a source directory", path)
        directories[path] = identity
        with opened(parent, leaf, before) as fd:
            names = directory_entries(fd, path)
            entries += len(names)
            check_limit(entries > 65536)
            selected = {}
            with check_directory(fd, path, before, names, selected):
                for name, (inode, unrelated) in names.items():
                    check_limit()
                    current = path + "/" + name
                    active_path = current
                    info = inspect(fd, name, inode=inode, unrelated=unrelated)
                    if info is None:
                        continue
                    if previous is not None and not stat.S_ISREG(info.st_mode) and current in previous.stamps:
                        raise ToolError("snapshot_changed")
                    if stat.S_ISDIR(info.st_mode):
                        children = inventory(fd, name, current, info, depth + 1)
                        selected[name] = info, children
                    elif not stat.S_ISREG(info.st_mode):
                        # A successful earlier inventory could not contain a link or special file.
                        changed(previous is not None)
                        raise ToolError("project_invalid", "Links and special entries are not allowed", current)
                    elif name.endswith(".mgn"):
                        record(current, info)
                        selected[name] = info, None
            return names, selected

    def read(parent, leaf, path, before, directory=None):
        nonlocal active_path
        active_path = path
        check_limit()
        with opened(parent, leaf, before) as fd:
            if directory is None:
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(before.st_size + 1)
                changed(len(data) != before.st_size)
                files[path] = data
                return
            names, selected = directory
            with check_directory(fd, path, before, names, selected):
                for name, (info, children) in selected.items():
                    read(fd, name, path + "/" + name, info, children)

    try:
        active_path = MANIFEST
        manifest = inspect(root_fd, MANIFEST, known=previous is not None)
        record(MANIFEST, manifest)
        active_path = "src"
        source = inspect(root_fd, "src", known=previous is not None)
        tree = inventory(root_fd, "src", "src", source, 0)
        if previous is not None:
            changed(previous.stamps.keys() != stamps.keys())
        read(root_fd, MANIFEST, MANIFEST, manifest)
        read(root_fd, "src", "src", source, tree)
    except UnicodeError as error:
        changed(previous is not None)
        raise ToolError("project_invalid", "The captured input cannot be read as a regular UTF-8 project", active_path) from error
    except OSError as error:
        raise ToolError("project_invalid", "The captured input cannot be read as a regular UTF-8 project", active_path) from error
    digest = hashlib.sha256()
    for part in (build.encode(), files[MANIFEST]):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    for name in sorted(files.keys() - {MANIFEST}):
        for part in (name.encode(), files[name]):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    check_limit()
    return Snapshot(digest.hexdigest(), files, stamps, directories)


def input_reason(fields, root, target, files):
    """Keep compiler input errors readable within the supervisor's byte limit."""
    reason = fields[3].replace(str(root) + "/", "")
    if str(root) in reason:
        raise WorkerError("Invalid rejected-input reason")
    prefix = ""
    if fields[4] == "1" and target in files:
        start, end = source_offsets(files, target, fields[5], fields[6])
        span = target, start, end
        point = locations(files, [span])[span]["range"]["start"]
        prefix = (f"line {fields[7]}, column {fields[8]} "
                  f"(UTF-16 {point['line']}:{point['character']}): ")
    # Preserve path separators and already escaped paths. Limit work before
    # expanding control characters and cut only at a complete UTF-8 boundary.
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", lambda m: json.dumps(m[0])[1:-1], reason[:8192])
    data = (prefix + text).encode("utf-8")
    if len(data) > 8192 or len(reason) > 8192:
        return data[:8189].decode("utf-8", "ignore") + "..."
    return prefix + text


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
    project(reply, names, files, result, profile="diagnostics")
    rows = sorted(result["diagnostics"], key=lambda d: (
        d["path"], -1 if d["start"] is None else d["start"], d["end"], d["phase"], d["message"]))
    if not rows and not result["complete"]:
        raise ToolError("analysis_failed")
    selected, counts = [], defaultdict(int)
    # Apply the per-source limit after ordering the retained diagnostics.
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
    if len(fields) < 4 or fields[0] != "checked" or fields[1] != "P":
        raise WorkerError("Missing native project index identity")
    table, i = file_table(fields, 4, files.keys() - {MANIFEST})
    widths = {"S": 7, "R": 6, "V": 5, "K": 4, "X": 4}
    records, declarations, references = [], set(), []
    while i < len(fields):
        tag = fields[i]
        width = widths.get(tag)
        if width is None or i + width > len(fields):
            raise WorkerError("Invalid native index record")
        number, first, last, *values = fields[i+1:i+width]
        path = file_reference(table, number)
        start, end = source_offsets(files, path, first, last)
        if tag in ("S", "R", "K") and start == end:
            raise WorkerError("Empty native index span")
        if tag == "S":
            if not values[0] or not values[1]:
                raise WorkerError("Invalid native declaration")
            declarations.add((path, start))
        elif tag == "R":
            target = file_reference(table, values[0])
            offset, _ = source_offsets(files, target, values[1], values[1])
            values = [target, str(offset)]
            references.append((target, offset))
        records.append((tag, (path, start, end), values))
        i += width
    if any(target not in declarations for target in references):
        raise WorkerError("Native reference has no declaration in this generation")
    return records


def describe(records, path, point):
    token = excluded = False
    binding = None
    best = None
    for tag, (source, start, end), values in records:
        if source != path or not start <= point < end:
            continue
        if tag == "S":
            binding = values[2] if values[0] in ("let", "var", "parameter", "valueParameter") else ""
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


def analyze(compiler, build, name, args, snapshot, *, deadline):
    files = snapshot.files
    point = None
    profile = {"diagnostic.list": "diagnostics", "project.inspect": "inspect"}.get(name, "index")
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

        def compile_snapshot(operation):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ToolError("limit_exceeded")
            reply = request(compiler, build, operation, generation="1", path=root / MANIFEST, timeout=remaining)
            if reply.status == "diagnostic":
                if reply.fields[0] == "3":
                    raise ToolError("analysis_failed")
                target = names.get(reply.fields[1], reply.fields[1])
                if target != MANIFEST and not (target.startswith("src/") and all(
                        part not in ("", ".", "..") for part in target.split("/"))):
                    raise WorkerError("Invalid rejected-input target")
                raise ToolError("project_invalid", input_reason(reply.fields, root, target, files), target)
            if operation == "inspect":
                if reply.status != "analysis" or reply.fields[0] != "checked":
                    raise ToolError("analysis_incomplete")
                if len(reply.fields) != 4 or reply.fields[1] != "P":
                    raise WorkerError("Missing validated project")
            return reply

        if "path" in args:
            # Validate this exact copy before comparing the caller's snapshot
            # or looking up a path. Static errors are handled by the index.
            compile_snapshot("inspect")
            if "snapshot" in args and args["snapshot"] != snapshot.digest:
                raise ToolError("snapshot_changed")
            if args["path"] not in files or args["path"] == MANIFEST:
                raise ToolError("out_of_scope")
            point = byte_position(files[args["path"]], args["position"])
        reply = compile_snapshot(profile)
    fields = reply.fields
    if "snapshot" in args and args["snapshot"] != snapshot.digest:
        raise ToolError("snapshot_changed")
    if name == "diagnostic.list":
        return diagnostics(reply, names, files)
    if reply.status != "analysis" or fields[0] != "checked":
        raise ToolError("analysis_incomplete")
    if name == "project.inspect":
        data = {"name": fields[2], "rootNamespace": fields[3], "files": sorted(files.keys() - {MANIFEST})}
    else:
        records = semantic_records(fields, files)
        if name == "type.describe":
            data = describe(records, args["path"], point)
        else:
            data = symbols(records, files, name, args, point)
    return data, True, False


def query(root_fd, compiler, build, name, arguments):
    deadline = time.monotonic() + 10
    snapshot = capture(root_fd, build, deadline=deadline)
    try:
        data, complete, truncated = analyze(compiler, build, name, arguments, snapshot, deadline=deadline)
    except (TimeoutError, MemoryError, WorkerLimit) as error:
        raise ToolError("limit_exceeded") from error
    except WorkerError as error:
        raise ToolError("analysis_failed") from error
    finally:
        current = capture(root_fd, build, previous=snapshot, deadline=deadline)
        if current.digest != snapshot.digest:
            raise ToolError("snapshot_changed")
    return {"snapshot": snapshot.digest, "complete": complete, "truncated": truncated, "data": data}
