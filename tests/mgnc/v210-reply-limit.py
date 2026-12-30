#!/usr/bin/env python3
"""Apply the worker limit to the complete header and counted-field payload."""
import argparse
from pathlib import Path
import resource
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.selfhost.client import MAX_REPLY, WorkerLimit, request

GUARD = r'''
import os, socket, sys
sock = socket.socket(fileno=0)
build = "a" * 64
sock.send(b"MGN-WORKER/1\0" + build.encode() + b"\0")
size = sock.recv(128)
assert sock.recv(1) == b""
sock.send(b"MGN-BODY/1\0" + size + b"\0")
parts = []
while True:
    block = sock.recv(8192)
    if not block:
        break
    parts.append(block)
fields = b"".join(parts).split(b"\0")
header = b"\0".join([b"MGN-RESULT/1", *fields[1:5], b"ok"]) + b"\0"
total = 64 * 1024 * 1024 + int(sys.argv[-1].endswith("over"))
length = total - len(header) - 67
while length + len(str(length)) + 1 + 67 + len(header) != total:
    length = total - len(header) - len(str(length)) - 1 - 67
sock.send(header)
sock.send(b"R" + str(length).encode() + b":")
remaining = length
while remaining:
    amount = min(65536, remaining)
    sock.send(b"R" + b"x" * amount)
    remaining -= amount
sock.send(b"R64:" + b"a" * 64)
'''


def main(directory):
    directory.mkdir(parents=True, exist_ok=False)
    guard = directory / "guard.py"
    guard.write_text(GUARD)
    started = time.monotonic()
    reply = request(directory / "exact", "a" * 64, "identity", guard=guard, timeout=20)
    assert reply.status == "ok" and len(reply.fields[0]) > MAX_REPLY - 1024
    del reply
    try:
        request(directory / "over", "a" * 64, "identity", guard=guard, timeout=20)
    except WorkerLimit:
        pass
    else:
        raise AssertionError("The worker accepted a response one byte above its limit")
    print("PASS exact 64 MiB response and one-byte overflow", {
        "elapsed_seconds": time.monotonic() - started,
        "maximum_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    main(parser.parse_args().directory)
