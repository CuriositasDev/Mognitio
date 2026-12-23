#!/usr/bin/env python3
"""Check selector ownership and repeat installs with real offline bundles."""
import argparse
import json
import os
import shutil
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

    def install(self, source, *, fault=None, uninstall=False, code=0):
        env = os.environ.copy()
        env.pop("MOGNITIO_INSTALL_FAULT", None)
        if fault:
            env["MOGNITIO_INSTALL_FAULT"] = fault
        command = ["sh", source / "install.sh", "--prefix", self.prefix]
        if uninstall:
            command.append("--uninstall")
        run = subprocess.run(command, env=env, capture_output=True, timeout=60)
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

    def test_invalid_or_dangling_state_is_not_absent(self):
        for index, data in enumerate((b"{}", b"null", b"[]", b"false", None)):
            with self.subTest(data=data):
                self.prefix = self.prefix.parent / f"invalid-{index}"
                self.management.mkdir(parents=True)
                path = self.management / "install-state.json"
                if data is None:
                    path.symlink_to("missing")
                else:
                    path.write_bytes(data)
                before = path.lstat()
                self.install(bundle, code=1)
                self.assertTrue(os.path.samestat(before, path.lstat()))
                self.assertFalse((self.management / "current").is_symlink())
                self.assertFalse((self.management / "journal.json").exists())

    def test_recovery_checks_state_before_touching_any_entry(self):
        for stage, upgrade in (("prepared", False), ("entries", True), ("switched", False),
                               ("switched", True), ("cleaned", True)):
            with self.subTest(stage=stage, upgrade=upgrade):
                self.prefix = self.prefix.parent / f"{stage}-{upgrade}"
                if upgrade:
                    self.install(previous)
                self.install(bundle, fault=stage, code=2)
                state = self.management / "install-state.json"
                journal = self.management / "journal.json"
                transaction = journal.read_bytes()
                if stage == "entries":
                    state.unlink()
                    state.symlink_to("missing-user-target")
                elif upgrade:
                    state.chmod(0o640)
                else:
                    state.write_bytes(b"user change")
                before = state.lstat()
                for _ in range(2):
                    self.install(bundle, code=2)
                    self.assertEqual(journal.read_bytes(), transaction)
                    self.assertTrue(os.path.samestat(before, state.lstat()))
                    self.assertEqual(state.lstat().st_mode, before.st_mode)
                if stage == "entries":
                    self.assertEqual(os.readlink(state), "missing-user-target")
                elif not upgrade:
                    self.assertEqual(state.read_bytes(), b"user change")

    def test_upgrade_rejects_changes_to_inherited_files_before_staging(self):
        self.install(previous)
        current = self.management / "current"
        old = os.readlink(current)
        state = self.management / "install-state.json"
        before = state.read_bytes()
        notice = current / "NOTICES.txt"
        original = notice.read_bytes()
        for content in (b"local change", None):
            with self.subTest(content=content):
                if content is None:
                    notice.unlink()
                else:
                    notice.write_bytes(content)
                self.install(bundle, fault="switched", code=1)
                self.assertEqual(os.readlink(current), old)
                self.assertEqual(state.read_bytes(), before)
                self.assertFalse((self.management / "journal.json").exists())
                self.assertEqual(list((self.management / "versions").iterdir()), [self.management / old])
                self.assertEqual(notice.read_bytes() if notice.exists() else None, content)
        notice.write_bytes(original)
        incomplete = json.loads(before)
        del incomplete["files"]["lib/mognitio/" + old + "/NOTICES.txt"]
        state.write_text(json.dumps(incomplete))
        self.install(bundle, code=1)
        self.assertEqual(os.readlink(current), old)
        self.assertFalse((self.management / "journal.json").exists())
        state.write_bytes(before)
        self.install(bundle)
        self.install(bundle)
        self.versions("2.0.0")

    def test_uninstall_retains_replaced_management_links_and_user_directories(self):
        self.install(bundle)
        extra = self.management / "user-dir"
        extra.mkdir()
        for name in ("install.py", "uninstall.sh"):
            path = self.management / name
            data, mode = path.read_bytes(), path.stat().st_mode & 0o777
            path.unlink()
            path.symlink_to("missing-user-target")
            self.install(bundle, uninstall=True, code=2)
            self.assertEqual(os.readlink(path), "missing-user-target")
            self.assertTrue((self.management / "install-state.json").exists())
            path.unlink()
            path.write_bytes(data)
            path.chmod(mode)
        self.install(bundle, uninstall=True)
        self.assertTrue(extra.is_dir())
        self.assertEqual(list((self.management / "versions").iterdir()), [])

    def test_matching_unowned_payload_is_a_conflict(self):
        build = json.loads((bundle / "payload/identity.json").read_bytes())["build"]
        dest = self.management / "versions" / build
        shutil.copytree(bundle / "payload", dest)
        self.install(bundle, code=1)
        self.install(bundle, uninstall=True, code=1)
        self.assertFalse((self.management / "install-state.json").exists())
        self.assertFalse((self.management / "journal.json").exists())
        self.assertFalse((self.management / "current").is_symlink())
        for item in (bundle / "payload").rglob("*"):
            if item.is_file():
                self.assertEqual((dest / item.relative_to(bundle / "payload")).read_bytes(), item.read_bytes())

    def test_interruption_around_payload_placement(self):
        for stage in ("prepared", "placed"):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / stage
                self.install(bundle, fault=stage, code=2)
                record = json.loads((self.management / "journal.json").read_bytes())
                self.assertEqual((self.management / record["new"]).exists(), stage == "placed")
                self.install(bundle)
                self.versions("2.0.0")
                self.assertFalse((self.management / "journal.json").exists())

    def test_interrupted_payload_cannot_be_replaced_by_an_identical_copy(self):
        for stage in ("entries", "switched"):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / stage
                self.check_replacement(stage)

    def check_replacement(self, stage):
        self.install(bundle, fault=stage, code=2)
        journal = self.management / "journal.json"
        original = journal.read_bytes()
        dest = self.management / json.loads(original)["new"]
        saved = self.prefix / "saved"
        dest.rename(saved)
        shutil.copytree(saved, dest)
        self.install(bundle, code=2)
        self.assertEqual(journal.read_bytes(), original)
        self.assertTrue((self.prefix / "bin/mgn").is_file())
        self.assertEqual((dest / "payload.json").read_bytes(), (saved / "payload.json").read_bytes())
        dest.rename(self.prefix / "user-copy")
        saved.rename(dest)
        self.install(bundle)
        self.versions("2.0.0")

    def test_recovery_preserves_already_committed_state(self):
        self.install(bundle, fault="cleaned", code=2)
        path = self.management / "install-state.json"
        before = path.lstat()
        self.install(bundle)
        self.assertTrue(os.path.samestat(before, path.lstat()))
        self.assertFalse((self.management / "journal.json").exists())
        self.versions("2.0.0")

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
