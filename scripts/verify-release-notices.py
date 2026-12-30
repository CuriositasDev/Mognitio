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
    BLOCKED = {"pre", "code", "script", "style", "template", "details", "title", "textarea"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "param", "source", "track", "wbr"}

    def __init__(self, license_url):
        super().__init__()
        self.license_url = license_url
        self.stack = []
        self.parts = []
        self.linked = False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        style = re.sub(r"\s+", "", attrs.get("style") or "").lower()
        hidden = (any(item[1] for item in self.stack) or tag in self.BLOCKED
                  or "hidden" in attrs or "display:none" in style or "visibility:hidden" in style)
        if tag not in self.VOID:
            label = (len(self.parts) if tag == "a" and not hidden
                     and attrs.get("href") == self.license_url else None)
            self.stack.append((tag, hidden, label))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                label = self.stack[index][2]
                if label is not None and self.parts[label:] == ["MIT License"]:
                    self.linked = True
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not any(item[1] for item in self.stack):
            self.parts.append(data)


def verify_release(source, release):
    source_notices(source)
    version = (source / "VERSION").read_text().strip()
    if version not in ("2.0.0", "2.0.1", "2.1.0"):
        raise ValueError("Unsupported formal release version")
    if (not isinstance(release, dict) or release.get("isDraft") is not True
            or release.get("tagName") != "v" + version):
        raise ValueError("Expected the versioned draft release")
    # Trust the rendering from the same GitHub Release node as the draft
    # state and tag. Local Markdown dialects can expose discarded footnotes.
    html = release.get("descriptionHTML")
    if not isinstance(html, str) or not html.strip():
        raise ValueError("Expected GitHub-rendered draft descriptionHTML")
    notice = VisibleNotice(LICENSE_URL.format(version=version))
    notice.feed(html)
    # Do not flush an unfinished HTML comment into visible text at EOF.
    if not notice.linked or not any(COPYRIGHT + "." in part for part in notice.parts):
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
    parser.add_argument("--release-json", type=Path,
                        help="GitHub Release node with isDraft, tagName and descriptionHTML")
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
