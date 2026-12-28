#!/usr/bin/env python3
"""Exercise release notice rejection independently of compiled toolchains."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("notices", ROOT / "scripts/verify-release-notices.py")
notices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notices)


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "source"
        self.payload = Path(self.temp.name) / "payload"
        self.payload.mkdir()
        self.data = {"LICENSE": (ROOT / "LICENSE").read_bytes(),
                     "NOTICES.txt": b"Third party attribution\n", "ASMJIT-LICENSE.txt": b"Third party license\n"}
        files, inventory = {}, []
        for name, data in self.data.items():
            original = self.source / notices.NOTICES[name]
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(data)
            original.chmod(0o644)
            target = self.payload / name
            target.write_bytes(data)
            target.chmod(0o644)
            digest = hashlib.sha256(data).hexdigest()
            files[name] = dict(size=len(data), sha256=digest, mode=0o644)
            inventory.append(dict(path=notices.NOTICES[name], bytes=len(data), sha256=digest))
        (self.payload / "payload.json").write_text(json.dumps(dict(files=files)))
        (self.payload / "inventory.json").write_text(json.dumps(inventory))
        self.copyright = Path(self.temp.name) / "copyright"
        self.copyright.write_bytes(b"Source: https://github.com/CuriositasDev/Mognitio\n\n" + b"\n".join(self.data.values()))
        self.copyright.chmod(0o644)
        (self.source / "VERSION").write_text("2.0.0\n")
        url = notices.LICENSE_URL.format(version="2.0.0")
        self.release = dict(isDraft=True, tagName="v2.0.0",
                            descriptionHTML=f'<a href="{url}">MIT License</a><br>{notices.COPYRIGHT}.')

    def test_matching_payload_and_draft(self):
        notices.verify_payload(self.source, self.payload, self.copyright)
        notices.verify_release(self.source, self.release)

    def test_checkout_group_write_is_allowed_only_for_source(self):
        for original in notices.NOTICES.values():
            (self.source / original).chmod(0o664)
        notices.verify_payload(self.source, self.payload, self.copyright)
        (self.payload / "LICENSE").chmod(0o664)
        with self.assertRaises(ValueError):
            notices.verify_payload(self.source, self.payload)

    def test_wrong_release_link_year_and_state(self):
        for old, new in [("v2.0.0", "main"), ("2026", "2025"), ("CuriositasDev", "placeholder")]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                html = self.release["descriptionHTML"].replace(old, new)
                notices.verify_release(self.source, dict(self.release, descriptionHTML=html))
        with self.assertRaises(ValueError):
            notices.verify_release(self.source, dict(self.release, isDraft=False))

    def test_truncated_or_wrong_source_license(self):
        for data in [b"", b"MIT License\n", self.data["LICENSE"].replace(b"2026", b"2025")]:
            (self.source / "LICENSE").write_bytes(data)
            with self.assertRaises(ValueError):
                notices.source_notices(self.source)

    def test_missing_changed_unreadable_or_linked_notices(self):
        for name in self.data:
            target = self.payload / name
            target.unlink()
            with self.assertRaises(FileNotFoundError):
                notices.verify_payload(self.source, self.payload)
            target.write_bytes(b"changed")
            target.chmod(0o644)
            with self.assertRaises(ValueError):
                notices.verify_payload(self.source, self.payload)
            target.write_bytes(self.data[name])
            target.chmod(0o600)
            with self.assertRaises(ValueError):
                notices.verify_payload(self.source, self.payload)
            target.unlink()
            target.symlink_to(self.source / notices.NOTICES[name])
            with self.assertRaises(ValueError):
                notices.verify_payload(self.source, self.payload)
            target.unlink()
            target.write_bytes(self.data[name])
            target.chmod(0o644)

    def test_stale_metadata(self):
        record = json.loads((self.payload / "payload.json").read_text())
        record["files"]["LICENSE"]["sha256"] = "0" * 64
        (self.payload / "payload.json").write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            notices.verify_payload(self.source, self.payload)

    def test_debian_missing_third_party_notice(self):
        self.copyright.write_text("https://github.com/CuriositasDev/Mognitio\n" + self.data["LICENSE"].decode())
        with self.assertRaises(ValueError):
            notices.verify_payload(self.source, self.payload, self.copyright)


if __name__ == "__main__":
    unittest.main()
