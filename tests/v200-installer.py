#!/usr/bin/env python3
"""Check selector ownership and repeat installs with real offline bundles."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = Path(tmp.name) / "prefix"

    @property
    def management(self):
        return self.prefix / "lib/mognitio"

    def install(self, source, *, fault=None, code=0):
        env = os.environ.copy()
        env.pop("MOGNITIO_INSTALL_FAULT", None)
        if fault:
            env["MOGNITIO_INSTALL_FAULT"] = fault
        run = subprocess.run(["sh", source / "install.sh", "--prefix", self.prefix],
                             env=env, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr))
        return run

    def versions(self, version):
        for tool, title in (("mgn", "Mognitio"), ("mognitio-lsp", "mognitio-lsp")):
            result = subprocess.run([self.prefix / "bin" / tool, "--version"],
                                    capture_output=True, timeout=15)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, f"{title} {version}\n".encode(), b""))

    def check_switch(self, *, link=False, upgrade=False, fault=None):
        if upgrade:
            self.install(previous)
            self.versions("1.9.0")
        self.management.mkdir(parents=True, exist_ok=True)
        unrelated = self.management / "current.next"
        if link:
            unrelated.symlink_to("missing-user-target")
        else:
            unrelated.write_bytes(b"user data")
            unrelated.chmod(0o640)
        before = unrelated.lstat()
        if fault:
            self.install(bundle, fault=fault, code=2)
            self.assertTrue(unrelated.is_symlink() if link else unrelated.is_file())
            self.assertTrue(os.path.samestat(before, unrelated.lstat()))
        self.install(bundle)
        self.assertTrue(unrelated.is_symlink() if link else unrelated.is_file())
        self.assertTrue(os.path.samestat(before, unrelated.lstat()))
        if link:
            self.assertEqual(os.readlink(unrelated), "missing-user-target")
        else:
            self.assertEqual(unrelated.read_bytes(), b"user data")
            self.assertEqual(unrelated.stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.management / "journal.json").exists())
        self.assertFalse(list(self.management.glob(".switch-*")))
        self.versions("2.0.0")

    def test_fresh_install_preserves_user_file(self):
        self.check_switch()

    def test_upgrade_preserves_user_file(self):
        self.check_switch(upgrade=True)

    def test_rollback_preserves_user_link(self):
        self.check_switch(link=True, fault="entries")

    def test_roll_forward_preserves_user_link(self):
        self.check_switch(link=True, upgrade=True, fault="switched")

    def test_repeat_requires_exact_active_payload(self):
        for name in ("notes.txt", "empty", "__pycache__", "dangling"):
            with self.subTest(name=name):
                self.prefix = self.prefix.parent / name
                self.install(bundle)
                state = self.management / "install-state.json"
                before = state.read_bytes()
                current = self.management / "current"
                target = os.readlink(current)
                extra = current / name
                if name == "empty":
                    extra.mkdir()
                elif name == "dangling":
                    extra.symlink_to("missing")
                else:
                    if name == "__pycache__":
                        extra.mkdir()
                        extra = extra / "extra.pyc"
                    extra.write_bytes(b"user data")
                failed = subprocess.run([self.prefix / "bin/mgn", "--version"],
                                        capture_output=True, timeout=15)
                self.assertEqual(failed.returncode, 3)
                result = self.install(bundle, code=1)
                self.assertIn(b"payload", result.stderr.lower())
                self.assertEqual(state.read_bytes(), before)
                self.assertEqual(os.readlink(current), target)
                if name == "empty":
                    self.assertTrue(extra.is_dir())
                elif name == "dangling":
                    self.assertEqual(os.readlink(extra), "missing")
                else:
                    self.assertEqual(extra.read_bytes(), b"user data")

    def test_repeat_requires_ownership_of_the_selected_generation(self):
        self.install(bundle)
        path = self.management / "install-state.json"
        current = self.management / "current"
        target = os.readlink(current)
        state = json.loads(path.read_bytes())
        missing = f"lib/mognitio/{target}/LICENSE"
        item = state["files"].pop(missing)
        path.write_text(json.dumps(state))
        self.install(bundle, code=1)
        self.assertEqual(json.loads(path.read_bytes()), state)
        state["files"][missing] = item
        # A link and an ownership record can agree on the wrong generation.
        current.unlink()
        current.symlink_to("versions/other")
        state["files"]["lib/mognitio/current"]["target"] = "versions/other"
        path.write_text(json.dumps(state))
        self.install(bundle, code=1)
        self.assertEqual(os.readlink(current), "versions/other")
        self.assertEqual(json.loads(path.read_bytes()), state)

    def test_repeat_checks_modes_and_preserves_clean_install(self):
        self.install(bundle)
        state = self.management / "install-state.json"
        before = state.read_bytes()
        notice = self.management / "current/LICENSE"
        notice.chmod(0o600)
        self.install(bundle, code=1)
        self.assertEqual(notice.stat().st_mode & 0o777, 0o600)
        notice.chmod(0o644)
        self.install(bundle)
        self.assertEqual(state.read_bytes(), before)
        self.versions("2.0.0")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True, type=Path, help="Extracted 2.0.0 bundle")
    parser.add_argument("--previous", required=True, type=Path, help="Extracted 1.9.0 bundle")
    args, rest = parser.parse_known_args()
    bundle, previous = args.bundle.resolve(), args.previous.resolve()
    unittest.main(argv=[__file__, *rest])
