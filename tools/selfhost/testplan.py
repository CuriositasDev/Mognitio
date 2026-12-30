"""Validate one suite's file identities, declaration order, and failure sites."""
from pathlib import PurePosixPath
import os

from ..runner.suite import Case, Span
from .client import WorkerError, decimal
from .analysis import source_offsets

OPERATION_MASK = sum(1 << kind for kind in (3, 4, 7, 8, 9, 10))


def span(path, values, texts=None):
    if not path or "\0" in path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
        raise WorkerError("Invalid source path in test plan")
    start, end, line, column = (decimal(value, 999999999) for value in values)
    if start >= end or line == 0 or column == 0:
        raise WorkerError("Invalid source span in test plan")
    if texts is not None:
        source_offsets(texts, path, values[0], values[1])
        prefix = texts[path][:start].decode("utf-8", "strict")
        actual_line, actual_column, previous_cr = 1, 1, False
        for char in prefix:
            if char == "\r":
                actual_line, actual_column = actual_line + 1, 1
            elif char == "\n":
                actual_line, actual_column = actual_line + (not previous_cr), 1
            else:
                actual_column += 1
            previous_cr = char == "\r"
        if (line, column) != (actual_line, actual_column):
            raise WorkerError("Compiler source line and column disagree")
    return Span(path, line, column, start, end)


def cases_from(fields, inputs=(), texts=None):
    if len(fields) < 4:
        raise WorkerError("Incomplete test metadata")
    stage, count, site_count, file_count = fields[:4]
    count, site_count, file_count = (decimal(v, 9999999) for v in (count, site_count, file_count))
    if len(fields) != 4 + 3 * file_count + 8 * count + 6 * site_count:
        raise WorkerError("Incomplete test metadata")
    if not count:
        if tuple(fields) != ("", "0", "0", "0") or inputs:
            raise WorkerError("Invalid empty suite")
        return []
    if not stage or not inputs:
        raise WorkerError("Missing suite preparation")
    root = os.path.dirname(inputs[0])
    expected = sorted((os.path.relpath(p, root) for p in inputs[1:]), key=lambda p: p.encode("utf-8"))
    if len(expected) != file_count or len(set(expected)) != file_count:
        raise WorkerError("Invalid suite source identities")
    files = []
    for i in range(file_count):
        tag, ordinal, path = fields[4 + 3 * i:7 + 3 * i]
        if tag != "F" or ordinal != str(i) or path != expected[i] or not path.startswith("src/"):
            raise WorkerError("Invalid suite file table")
        files.append(path)
    def source(value):
        index = decimal(value, 9999999)
        if index >= len(files):
            raise WorkerError("Unknown suite file number")
        return files[index]
    first_case = 4 + 3 * file_count
    first_site = first_case + 8 * count
    sites, masks = [], []
    for i in range(first_site, len(fields), 6):
        mask = decimal(fields[i], 999999999)
        if mask not in (2, 4) and (not mask or mask & ~OPERATION_MASK):
            raise WorkerError("Invalid failure kind mask")
        masks.append(mask)
        sites.append(span(source(fields[i + 1]), fields[i + 2:i + 6], texts))
    sites, masks = tuple(sites), tuple(masks)
    cases, previous = [], None
    for i in range(first_case, first_site, 8):
        ordinal, file_id, namespace, name = fields[i:i + 4]
        path = source(file_id)
        declaration = span(path, fields[i + 4:i + 8], texts)
        order = (path.encode(), declaration.start)
        if ordinal != str(len(cases)) or not namespace or not name or (previous is not None and previous >= order):
            raise WorkerError("Invalid test identity or ordering")
        previous = order
        cases.append(Case(f"{path}::{namespace}::{name}", declaration, sites, masks))
    return cases
