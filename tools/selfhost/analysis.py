"""Materialize one captured LSP generation and project native compiler records."""
import json
from pathlib import Path, PurePosixPath
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost.client import WorkerError, decimal, request

# Leave time in the generation budget to serialize and project the primary error.
RECOVERY_RESERVE = 1.0
SYNTAX_BATCH = 128


def snapshot_file(root, name, text):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name or not path.parts:
        raise WorkerError("Invalid path in captured snapshot")
    dest = root.joinpath(*path.parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as handle:
        handle.write(text.encode("utf-8", "strict"))
    dest.chmod(0o400)
    return str(dest)


def file_table(fields, index, paths):
    """Consume the one complete, ordered table before publishing any records."""
    expected = sorted(paths, key=lambda name: name.encode("utf-8", "strict"))
    for ordinal, path in enumerate(expected):
        if tuple(fields[index:index+3]) != ("F", str(ordinal), path):
            raise WorkerError("Native file table does not match the captured sources")
        index += 3
    if index < len(fields) and fields[index] == "F":
        raise WorkerError("Duplicate native file table")
    return expected, index


def file_reference(table, value):
    number = decimal(value, len(table))
    if number >= len(table):
        raise WorkerError("Unknown native file number")
    return table[number]


def source_offsets(texts, path, first, last):
    data = texts[path]
    start, end = decimal(first, len(data)), decimal(last, len(data))
    if start > end or any(pos < len(data) and data[pos] & 0xc0 == 0x80 for pos in (start, end)):
        raise WorkerError("Compiler range is outside the captured UTF-8 text")
    return start, end


def project(reply, names, texts, result, *, profile="analysis", syntax_name=None):
    def source(name):
        name = names.get(name, name)
        if name not in texts:
            raise WorkerError("Compiler referred to a file outside this snapshot")
        return name

    def diagnostic(path, phase, message, known, first, last):
        if known not in ("0", "1"):
            raise WorkerError("Invalid diagnostic position state")
        # Even an unknown position carries canonical offsets on the wire.
        start, end = source_offsets(texts, path, first, last)
        if known == "0":
            start = end = None
        item = dict(path=path, phase=phase, message=message, start=start, end=end)
        rows = result["diagnostics"]
        for row in rows:
            if all(row.get(k) == v for k, v in item.items()):
                return row
        if len(rows) < 2001:
            rows.append(item)
        if len(result["diagnostics"]) >= 200:
            result["truncated"] = True
        return item

    def related(row, path, message, first, last):
        start, end = source_offsets(texts, path, first, last)
        note = dict(path=path, message=message, start=start, end=end)
        notes = row.setdefault("related", [])
        if note not in notes:
            notes.append(note)

    if reply.status == "diagnostic":
        if profile == "syntax-batch":
            raise WorkerError("Cannot read captured syntax batch")
        status, path, phase, message, known, start, end, *_ = reply.fields
        if status == "3":
            raise WorkerError("Compiler analysis failed internally")
        result["complete"] = False
        row = diagnostic(source(path), phase, message, known, start, end)
        for i in range(12, len(reply.fields), 6):
            name, message, first, last = reply.fields[i:i+4]
            related(row, source(name), message, first, last)
        return

    if reply.status != "analysis" or not reply.fields:
        raise WorkerError("Expected a native analysis result")
    fields = reply.fields
    state = fields[0]
    allowed = ("syntax",) if profile in ("syntax", "syntax-batch") else ("checked", "partial")
    if state not in allowed or profile not in ("syntax", "syntax-batch", "analysis", "diagnostics"):
        raise WorkerError("Unexpected native analysis profile")
    if profile == "diagnostics" and state == "checked":
        if len(fields) != 1:
            raise WorkerError("Unexpected successful diagnostics payload")
        return
    if profile == "syntax":
        if syntax_name is None:
            raise WorkerError("Missing syntax source identity")
        table, i = [source(syntax_name)], 1
    elif profile == "syntax-batch":
        aliases, i = file_table(fields, 1, names)
        table = [source(alias) for alias in aliases]
    else:
        table, i = file_table(fields, 1, texts.keys() - {"mognitio.toml"})
    row = None
    diagnostic_count = 0
    while i < len(fields):
        kind = fields[i]
        if kind == "D" and i + 7 <= len(fields) and state != "checked":
            number, phase, message, known, first, last = fields[i+1:i+7]
            row = diagnostic(file_reference(table, number), phase, message, known, first, last)
            result["complete"] = False
            diagnostic_count += 1
            i += 7
        elif kind == "N" and i + 5 <= len(fields) and row is not None:
            number, message, first, last = fields[i+1:i+5]
            related(row, file_reference(table, number), message, first, last)
            i += 5
        elif kind == "T" and i + 6 <= len(fields) and profile != "diagnostics":
            row = None
            number, first, last, role, modifiers = fields[i+1:i+6]
            path = file_reference(table, number)
            start, end = source_offsets(texts, path, first, last)
            rows = result["tokens"][path]
            if start == end or rows and start < rows[-1][1]:
                raise WorkerError("Overlapping or empty native token")
            rows.append([start, end, decimal(role, 10), decimal(modifiers, 7)])
            i += 6
        else:
            raise WorkerError("Incomplete or unexpected native analysis record")
    if state == "partial" and not diagnostic_count:
        raise WorkerError("Missing primary native diagnostic")


def analyze(compiler, build, generation, directory, snapshot):
    deadline = time.monotonic() + 10
    sources = snapshot["sources"]
    names = {}
    texts = {name:text.encode("utf-8", "strict") for name, text in sources.items()}
    result = {"tokens": {name:[] for name in sources}, "diagnostics": [], "complete": True}
    def query(profile, path, batch=None):
        remaining = deadline - time.monotonic()
        if batch is not None:
            remaining -= RECOVERY_RESERVE
        if remaining <= 0:
            raise TimeoutError("Analysis generation deadline exceeded")
        answer = request(compiler, build, profile, generation=str(generation), path=path, timeout=remaining)
        project(answer, batch if batch is not None else names, texts, result,
                profile=profile, syntax_name=names.get(path))
        return answer

    if snapshot.get("root") is not None:
        manifest = snapshot_file(directory, "mognitio.toml", snapshot["manifest"])
        names[manifest] = "mognitio.toml"
        texts["mognitio.toml"] = snapshot["manifest"].encode()
        (directory / "src").mkdir()
        for name, text in sources.items():
            if not name.startswith("src/") or not name.endswith(".mgn"):
                raise WorkerError("Unexpected captured project member")
            names[snapshot_file(directory, name, text)] = name
        answer = query("analysis", manifest)
        if answer.status == "diagnostic" and answer.fields[0] in ("1", "2"):
            # Recover lexical data from this generation only. Finish the open
            # documents first so closed files cannot consume their time budget.
            opened = set(snapshot.get("open", ()))
            groups = ([name for name in sources if name in opened],
                      [name for name in sources if name not in opened])
            for group, members in enumerate(groups):
                for start in range(0, len(members), SYNTAX_BATCH):
                    batch_root = directory / f"syntax-{group}-{start}"
                    aliases = {}
                    for index, member in enumerate(members[start:start + SYNTAX_BATCH]):
                        alias = f"{index:03d}.mgn"
                        snapshot_file(batch_root, alias, sources[member])
                        aliases[alias] = member
                    try:
                        query("syntax-batch", batch_root, aliases)
                    except TimeoutError:
                        # Keep the input diagnostic and fully validated batches.
                        # Never substitute the previous generation's tokens.
                        result["truncated"] = True
                        return result
    else:
        for index, (uri, text) in enumerate(sources.items()):
            path = snapshot_file(directory, f"source-{index}.mgn", text)
            names[path] = uri
            query("syntax", path)
    return result


if __name__ == "__main__":
    result = analyze(sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4]), json.load(sys.stdin.buffer))
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
