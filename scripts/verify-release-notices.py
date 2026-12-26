#!/usr/bin/env python3
"""Verify formal release notices against the frozen source before signing or use."""
import argparse
import hashlib
import json
import re
from html.parser import HTMLParser
from pathlib import Path
import stat

ROOT = Path(__file__).resolve().parent.parent
LICENSE_URL = "https://github.com/CuriositasDev/Mognitio/blob/v{version}/LICENSE"
COPYRIGHT = "Copyright (c) 2026 CuriositasDev"
# Whitespace-normalized SHA-256 of the approved complete MIT license.
LICENSE_SHA256 = "87e95d991f3c0250c4d0eb7cb63e771b37b81df2bb490faf3749195275af9f83"
NOTICES = {"LICENSE": "LICENSE", "NOTICES.txt": "packaging/native/NOTICES.txt",
           "ASMJIT-LICENSE.txt": "packaging/native/ASMJIT-LICENSE.txt"}


def regular(path, *, source=False):
    mode = path.lstat().st_mode
    allowed = (0o644, 0o664) if source else (0o644,)
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) not in allowed:
        raise ValueError("Notice must be a regular readable non-executable file: " + str(path))
    data = path.read_bytes()
    if not data.strip():
        raise ValueError("Empty notice: " + str(path))
    data.decode("utf-8")
    return data


def source_notices(source):
    notices = {name: regular(source / original, source=True) for name, original in NOTICES.items()}
    normalized = " ".join(notices["LICENSE"].decode().split()).encode()
    if hashlib.sha256(normalized).hexdigest() != LICENSE_SHA256:
        raise ValueError("Source must contain the full MIT license and approved copyright")
    return notices


class VisibleNotice(HTMLParser):
    """Retain prose, excluding HTML attributes, comments and non-prose containers."""
    BLOCKED = {"pre", "code", "script", "style", "template"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []
        self.parts = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        style = re.sub(r"\s+", "", attrs.get("style") or "").lower()
        hidden = (any(item[1] for item in self.stack) or tag in self.BLOCKED
                  or "hidden" in attrs or "display:none" in style or "visibility:hidden" in style)
        if tag not in self.VOID:
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not any(item[1] for item in self.stack):
            self.parts.append(data)


def visible_notice(body):
    # Remove even an unterminated comment, rather than treating its contents as prose.
    body = re.sub(r"<!--.*?(?:-->|$)", " ", body, flags=re.S)
    lines = []
    fence = None
    for line in body.splitlines(keepends=True):
        content = re.sub(r"^(?: {0,3}>[ \t]?)+", "", line)
        content = re.sub(r"^ {0,3}(?:[-+*]|[0-9]+[.)])[ \t]+", "", content)
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", content)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
        elif not re.match(r"(?: {4}|\t)", content):
            lines.append(line)
    prose = "".join(lines)
    # Equal backtick runs delimit inline code, including multiline code spans.
    prose = re.sub(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)", " ", prose)
    parser = VisibleNotice()
    parser.feed(prose)
    parser.close()
    return " ".join(parser.parts)


def verify_release(source, release):
    source_notices(source)
    version = (source / "VERSION").read_text().strip()
    if version not in ("2.0.0", "2.0.1"):
        raise ValueError("Unsupported formal release version")
    if (release.get("isDraft") is not True or release.get("tagName") != "v" + version):
        raise ValueError("Expected the versioned draft release")
    body = visible_notice(release.get("body") or "")
    expected = "[MIT License](" + LICENSE_URL.format(version=version) + ")"
    link = r"(?<![!\\])" + re.escape(expected)
    if not re.search(link, body) or COPYRIGHT + "." not in body:
        raise ValueError("Draft must link the exact versioned MIT license and approved year/owner")


def verify_payload(source, payload, copyright_file=None):
    notices = source_notices(source)
    manifest = json.loads((payload / "payload.json").read_bytes())
    inventory = {row["path"]: row for row in json.loads((payload / "inventory.json").read_bytes())}
    for name, data in notices.items():
        actual = regular(payload / name)
        expected = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mode": 0o644}
        row = inventory[NOTICES[name]]
        if (actual != data or manifest["files"][name] != expected
                or row["bytes"] != len(data) or row["sha256"] != expected["sha256"]):
            raise ValueError("Frozen source, payload and notice metadata differ: " + name)
    if copyright_file is not None:
        copyright_text = regular(copyright_file).decode()
        if "https://github.com/CuriositasDev/Mognitio" not in copyright_text:
            raise ValueError("Debian copyright is missing the source URL")
        for name, data in notices.items():
            if data.decode().strip() not in copyright_text:
                raise ValueError("Debian copyright is missing the full notice: " + name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--release-json", type=Path)
    parser.add_argument("--payload", type=Path)
    parser.add_argument("--copyright", type=Path)
    args = parser.parse_args()
    source_notices(args.source)
    if args.release_json:
        verify_release(args.source, json.loads(args.release_json.read_bytes()))
    if args.payload:
        verify_payload(args.source, args.payload, args.copyright)
    elif args.copyright:
        parser.error("--copyright requires --payload")
    print("PASS: formal release license and third-party notices")


if __name__ == "__main__":
    main()
