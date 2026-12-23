#!/usr/bin/env python3
"""Check selector ownership and repeat installs with real offline bundles."""
import argparse
import hashlib
import json
import os
import shutil
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


# Stop the isolated child inside the real filesystem operation. Unlike
# exception injection, SIGKILL cannot run finally blocks or context managers.
KILL_AT_OPERATION = """
import os, resource, runpy, signal, sys
stage = sys.argv[1]
sys.argv = sys.argv[2:]
prefix = sys.argv[2]
runtime = os.path.join(os.path.dirname(sys.argv[0]), "payload/runtime/compiler")
management = prefix + "/lib/mognitio/"
journal = management + "journal.json"
marker = management + "pending-write"
copying = False
if stage.startswith("limit-"):
    size = int(stage.split("-")[1])
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
    print("write limit applied", flush=True)

# Audit hooks run before an operation. Wrap successful syscalls as well to
# stop in the gap between filesystem creation and recording its identity.
def stop_after(operation, index, action):
    def call(*args, **kwargs):
        result = operation(*args, **kwargs)
        path = os.fsdecode(args[index])
        base = management + ".staging-"
        if path.startswith(base):
            name = path[len(base):].partition("/")[2] or "."
            if stage == action + name:
                os.kill(os.getpid(), signal.SIGKILL)
        if stage == "after-checkpoint" and action == "replace:" and path == marker:
            os.kill(os.getpid(), signal.SIGKILL)
        return result
    return call

os.mkdir = stop_after(os.mkdir, 0, "created:")
os.symlink = stop_after(os.symlink, 1, "created:")
os.rmdir = stop_after(os.rmdir, 0, "removed:")
os.replace = stop_after(os.replace, 1, "replace:")

def interrupt(event, args):
    global copying
    if event == "open" and args[0] == runtime and os.path.isfile(journal):
        copying = True
        if stage == "short-write":
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))
            print("write limit applied", flush=True)
    if copying and stage == "before-mode" and event == "os.chmod" and isinstance(args[0], int):
        info = os.fstat(args[0])
        if info.st_size == os.stat(runtime).st_size and info.st_nlink == 0:
            os.kill(os.getpid(), signal.SIGKILL)
    if event == "os.link":
        name = os.path.basename(os.fsdecode(args[1]))
        if ((stage == "before-publish" and name == "compiler")
                or (stage == "before-marker" and name == "pending-write")
                or (stage == "before-journal-link" and name.startswith("journal.json.tmp-"))):
            os.kill(os.getpid(), signal.SIGKILL)
    if stage == "before-tree" and event == "os.mkdir" and os.fsdecode(args[0]).endswith("/payload"):
        os.kill(os.getpid(), signal.SIGKILL)
    if stage == "after-journal" and event == "os.remove" and os.fsdecode(args[0]).endswith("/pending-write"):
        os.kill(os.getpid(), signal.SIGKILL)
    if event == "os.rename":
        dest = os.fsdecode(args[1])
        if (stage == "before-checkpoint" and dest == marker
                and any(os.path.islink(management + name + "/current")
                        for name in os.listdir(management) if name.startswith(".staging-"))):
            os.kill(os.getpid(), signal.SIGKILL)
        if (dest == prefix + "/" + stage
                or (stage == "prepared" and "/lib/mognitio/versions/" in dest)
                or (stage == "entries" and dest.endswith("/lib/mognitio/current"))):
            os.kill(os.getpid(), signal.SIGKILL)
    if stage == "recovered" and event == "os.remove" and os.fsdecode(args[0]).endswith("/lib/mognitio/journal.json"):
        os.kill(os.getpid(), signal.SIGKILL)
    if stage == "removing" and event == "os.rmdir" and "/lib/mognitio/versions/" in os.fsdecode(args[0]):
        os.kill(os.getpid(), signal.SIGKILL)
sys.addaudithook(interrupt)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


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

    def interrupt(self, stage):
        env = os.environ.copy()
        env.pop("MOGNITIO_INSTALL_FAULT", None)
        command = [sys.executable, "-IB", "-c", KILL_AT_OPERATION, stage,
                   bundle / "install.py", "--prefix", self.prefix]
        if stage == "removing":
            command.append("--uninstall")
        run = subprocess.run(command, env=env, capture_output=True, timeout=60)
        if stage == "short-write" or stage.startswith("limit-"):
            self.assertIn(b"write limit applied", run.stdout)
            if stage.startswith("limit-"):
                self.assertIn(b"Errno 27", run.stderr)
            self.assertIn(run.returncode, (1, 2), (run.stdout, run.stderr))
        else:
            self.assertEqual(run.returncode, -signal.SIGKILL, (run.stdout, run.stderr))

    def residue(self):
        return {p.relative_to(self.prefix) for p in self.prefix.rglob("*")
                if p.name in ("journal.json", "pending-write") or p.name.startswith(".staging-")
                or ".tmp-" in p.name}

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
        original_mode = notice.stat().st_mode & 0o7777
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
        # Recreating the file applies the caller's umask. Restore the
        # recorded mode too, so the next failure isolates the inventory.
        notice.chmod(original_mode)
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

    def test_uninstall_preflights_replaced_parents_in_all_generations(self):
        self.install(previous)
        legacy = (self.management / "current").resolve()
        self.install(bundle)
        selected = (self.management / "current").resolve()
        state = self.management / "install-state.json"
        original = state.read_bytes()
        for index, path in enumerate((selected, selected / "catalog", selected / "tools/lsp", legacy)):
            with self.subTest(path=path):
                saved = self.prefix / "saved"
                path.rename(saved)
                shutil.copytree(saved, path)
                files = {p: p.stat() for p in path.rglob("*") if p.is_file()}
                self.assertTrue(files)
                self.install(bundle, code=1)
                refused = self.install(bundle, uninstall=True, code=2)
                self.assertIn(os.fsencode(path), refused.stderr)
                self.assertEqual(state.read_bytes(), original)
                self.assertTrue((self.management / "uninstall.sh").is_file())
                for file, before in files.items():
                    self.assertTrue(os.path.samestat(file.stat(), before))
                    self.assertEqual(file.read_bytes(), (saved / file.relative_to(path)).read_bytes())
                path.rename(self.prefix / f"copy-{index}")
                saved.rename(path)
        self.install(bundle, uninstall=True)

    def test_uninstall_preserves_incomplete_inventory_and_retry_command(self):
        self.install(previous)
        legacy = (self.management / "current").resolve()
        self.install(bundle)
        selected = (self.management / "current").resolve()
        state = self.management / "install-state.json"
        original = state.read_bytes()
        for section, path in (("files", selected / "NOTICES.txt"), ("files", legacy / "NOTICES.txt"),
                              ("directories", selected / "tools/lsp")):
            with self.subTest(path=path):
                damaged = json.loads(original)
                del damaged[section][str(path.relative_to(self.prefix))]
                state.write_text(json.dumps(damaged))
                self.install(bundle, code=1)
                self.install(bundle, uninstall=True, code=1)
                self.assertEqual(json.loads(state.read_bytes()), damaged)
                self.assertTrue(path.exists())
                self.assertTrue((self.management / "uninstall.sh").is_file())
                self.versions("2.0.0")
        state.write_bytes(original)
        self.install(bundle, uninstall=True)
        self.install(bundle)

    def test_uninstall_resumes_after_manifest_removal(self):
        self.install(bundle)
        selected = (self.management / "current").resolve()
        state = self.management / "install-state.json"
        original = state.read_bytes()
        self.interrupt("removing")
        self.assertFalse((selected / "payload.json").exists())
        self.assertEqual(state.read_bytes(), original)
        damaged = json.loads(original)
        del damaged["files"][str((selected / "NOTICES.txt").relative_to(self.prefix))]
        state.write_text(json.dumps(damaged))
        self.install(bundle, uninstall=True, code=1)
        self.assertTrue(selected.is_dir())
        state.write_bytes(original)
        subprocess.run(["sh", self.management / "uninstall.sh"], check=True, capture_output=True, timeout=60)
        self.assertFalse(state.exists())
        self.assertFalse(selected.exists())
        self.install(bundle)

    def test_return_to_legacy_release_after_uninstall(self):
        self.install(previous)
        legacy = (self.management / "current").resolve()
        self.install(bundle)
        result = self.install(bundle, uninstall=True)
        self.assertIn(os.fsencode(legacy), result.stdout)
        self.assertIn(b"--prefix", result.stdout)
        self.assertTrue(legacy.is_dir())
        self.assertTrue(all(p.is_dir() and not p.is_symlink() for p in legacy.rglob("*")))
        self.install(previous, code=1)
        original = self.prefix
        self.prefix = original.parent / "fresh"
        self.install(previous)
        self.versions("1.9.0")
        self.prefix = original
        legacy.rename(self.prefix / "preserved-empty-directories")
        self.install(previous)
        self.versions("1.9.0")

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

    def test_copy_interruption_preserves_old_release_and_allows_retry_or_removal(self):
        for stage in ("before-mode", "before-publish", "short-write"):
            for remove in (False, True):
                with self.subTest(stage=stage, remove=remove):
                    self.prefix = self.prefix.parent / f"{stage}-{remove}"
                    self.install(previous)
                    state = self.management / "install-state.json"
                    before = state.read_bytes()
                    current = os.readlink(self.management / "current")
                    self.interrupt(stage)
                    self.assertFalse(list(self.management.glob(".staging-*/payload/runtime/compiler")))
                    self.assertEqual(state.read_bytes(), before)
                    self.assertEqual(os.readlink(self.management / "current"), current)
                    self.versions("1.9.0")
                    if not remove:
                        self.install(bundle)
                        self.versions("2.0.0")
                        self.install(bundle)
                    self.install(bundle, uninstall=True)
                    self.assertFalse(self.residue())
                    self.assertFalse(state.exists())

    def test_kill_during_setup_and_metadata_writes_preserves_unrelated_names(self):
        stages = ("before-marker", "before-tree", "before-journal-link",
                  "lib/mognitio/journal.json", "after-journal", "bin/mgn",
                  "bin/mognitio-lsp", "lib/mognitio/install.py", "lib/mognitio/uninstall.sh",
                  "lib/mognitio/install-state.json")
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / f"write-{index}"
                self.install(previous)
                user = self.prefix / "bin/mgn.tmp-user"
                user.write_bytes(b"user")
                link = self.management / "journal.json.tmp-user"
                link.symlink_to("missing")
                unrelated = self.residue()
                self.interrupt(stage)
                self.assertEqual((self.management / "pending-write").is_file(), stage != "before-marker")
                self.install(bundle)
                self.assertEqual(self.residue(), unrelated)
                self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertEqual(self.residue(), unrelated)
                self.assertEqual(user.read_bytes(), b"user")
                self.assertEqual(os.readlink(link), "missing")

    def test_setup_crashes_and_write_limits_preserve_upgrade(self):
        stages = ("created:.", "created:current", "created:payload", "created:payload/tools/lsp",
                  "limit-128", "limit-512", "limit-1024", "limit-2048",
                  "before-checkpoint", "after-checkpoint")
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / f"setup-{index}"
                self.install(previous)
                current = os.readlink(self.management / "current")
                state = self.management / "install-state.json"
                before = state.read_bytes()
                user = self.management / "pending-write.tmp-user"
                user.write_bytes(b"user")
                unrelated = self.residue()
                self.interrupt(stage)
                self.assertEqual(os.readlink(self.management / "current"), current)
                self.assertEqual(state.read_bytes(), before)
                self.versions("1.9.0")
                self.install(bundle)
                self.assertEqual(self.residue(), unrelated)
                self.install(bundle)
                self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertEqual(self.residue(), unrelated)
                self.assertEqual(user.read_bytes(), b"user")

    def test_fresh_setup_can_resume_after_creation(self):
        for index, stage in enumerate(("created:.", "created:current")):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / f"fresh-{index}"
                self.interrupt(stage)
                self.install(bundle)
                self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertFalse(self.residue())

    def test_interrupted_setup_cleanup_can_resume_or_uninstall(self):
        for index, stage in enumerate(("created:payload/tools/lsp", "before-checkpoint", "limit-1024")):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / f"cleanup-{index}"
                self.install(previous)
                self.interrupt(stage)
                if stage.startswith("created:"):
                    self.interrupt("removed:payload/tools/lsp")
                    self.interrupt("removed:payload")
                if not stage.startswith("limit-"):
                    self.interrupt("removed:.")
                self.versions("1.9.0")
                self.install(bundle, uninstall=True)
                self.assertFalse(self.residue())
                self.assertFalse((self.management / "install-state.json").exists())

    def test_unconfirmed_entry_conflicts_preserve_entire_tree(self):
        for index, name in enumerate((".", "current", "payload", "payload/tools/lsp")):
            with self.subTest(name=name):
                self.prefix = self.prefix.parent / f"conflict-{index}"
                self.interrupt("created:" + name)
                marker = self.management / "pending-write"
                before = marker.read_bytes()
                work, = self.management.glob(".staging-*")
                path = work / name
                if path.is_symlink():
                    path.unlink()
                    path.symlink_to("missing-user-target")
                else:
                    (path / "extra").write_bytes(b"user")
                paths = {p: p.lstat() for p in (work, *work.rglob("*"))}
                self.install(bundle, code=2)
                self.install(bundle, uninstall=True, code=2)
                self.assertEqual(before, marker.read_bytes())
                for item, info in paths.items():
                    self.assertTrue(os.path.samestat(info, item.lstat()))
                if name == "current":
                    self.assertEqual(os.readlink(path), "missing-user-target")
                else:
                    self.assertEqual((path / "extra").read_bytes(), b"user")

    def test_pending_creation_checks_private_mode_and_actual_parent(self):
        self.interrupt("created:payload/tools/lsp")
        work, = self.management.glob(".staging-*")
        parent = work / "payload/tools"
        path = parent / "lsp"
        path.chmod(0o755)
        self.install(bundle, code=2)
        self.assertEqual(path.stat().st_mode & 0o777, 0o755)
        path.chmod(0o700)
        saved = self.prefix / "saved"
        parent.rename(saved)
        parent.mkdir(mode=0o700)
        path.mkdir(mode=0o700)
        self.install(bundle, code=2)
        self.assertTrue(path.is_dir())
        self.assertTrue((saved / "lsp").is_dir())
        parent.rename(self.prefix / "other")
        saved.rename(parent)
        self.install(bundle)
        self.assertFalse(self.residue())

    def test_missing_checkpoint_prevents_upgrade_and_direct_removal(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                self.prefix = self.prefix.parent / f"missing {remove}"
                self.install(previous)
                current = self.management / "current"
                target = os.readlink(current)
                state = self.management / "install-state.json"
                before = state.read_bytes()
                self.interrupt("before-checkpoint")
                marker = self.management / "pending-write"
                successor, = self.management.glob("pending-write.tmp-*")
                work, = self.management.glob(".staging-*")
                saved = self.prefix.parent / f"saved-{remove}"
                marker.rename(saved)
                snapshot = successor.read_bytes()
                paths = {p: p.lstat() for p in (successor, work, work / "current", state, current)}
                for _ in range(2):
                    run = self.install(bundle, uninstall=remove, code=2)
                    self.assertIn(b"Missing pending write record " + os.fsencode(marker), run.stderr)
                    self.assertIn(os.fsencode(successor), run.stderr)
                    self.assertFalse(marker.exists())
                    self.assertEqual(successor.read_bytes(), snapshot)
                    self.assertEqual(state.read_bytes(), before)
                    self.assertEqual(os.readlink(current), target)
                    for path, info in paths.items():
                        self.assertTrue(os.path.samestat(info, path.lstat()))
                self.versions("1.9.0")
                saved.rename(marker)
                if not remove:
                    self.install(bundle)
                    self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertFalse(self.residue())

    def test_missing_checkpoint_keeps_changed_staging_directory(self):
        self.interrupt("before-checkpoint")
        marker = self.management / "pending-write"
        successor, = self.management.glob("pending-write.tmp-*")
        work, = self.management.glob(".staging-*")
        marker.rename(self.prefix / "saved")
        work.rename(self.prefix / "moved")
        work.mkdir(mode=0o700)
        user = work / "user"
        user.write_bytes(b"keep")
        run = self.install(bundle, code=2)
        self.assertIn(os.fsencode(work), run.stderr)
        self.assertIn(os.fsencode(successor), run.stderr)
        self.assertEqual(user.read_bytes(), b"keep")
        self.assertTrue(successor.exists())

    def test_similar_names_and_unrelated_checkpoints_are_not_transactions(self):
        self.interrupt("before-checkpoint")
        source, = self.management.glob("pending-write.tmp-*")
        # A real checkpoint from another prefix, even with a matching
        # staging name, does not describe the new installation.
        self.prefix = self.prefix.parent / "other"
        self.management.mkdir(parents=True)
        foreign = self.management / source.name
        source.rename(foreign)
        work = self.management / (".staging-" + foreign.name.split("tmp-")[1])
        work.mkdir(mode=0o700)
        plain, link, directory, pipe = [self.management / ("pending-write.tmp-" + c * 32)
                                        for c in "abcd"]
        plain.write_bytes(b"user\n")
        plain.chmod(0o600)
        link.symlink_to(foreign)
        directory.mkdir()
        os.mkfifo(pipe)
        before = {p: p.lstat() for p in (foreign, work, plain, link, directory, pipe)}
        self.install(bundle)
        self.install(bundle)
        self.install(bundle, uninstall=True)
        for path, info in before.items():
            self.assertTrue(os.path.samestat(info, path.lstat()))
        self.assertEqual(plain.read_bytes(), b"user\n")

    def test_checkpoint_diagnostics_distinguish_damage_and_legacy_format(self):
        self.interrupt("before-checkpoint")
        marker = self.management / "pending-write"
        successor, = self.management.glob("pending-write.tmp-*")
        raw = marker.read_bytes()
        marker.write_bytes(raw[:-1])
        run = self.install(bundle, code=2)
        self.assertIn(b"checksum mismatch: " + os.fsencode(marker), run.stderr)
        self.assertNotIn(b"original installer", run.stderr)
        self.assertEqual(marker.read_bytes(), raw[:-1])
        entry = json.loads(raw.partition(b" ")[2])
        old = {k: entry[k] for k in ("id", "token", "staging", "destination", "parent")}
        data = (json.dumps(old, sort_keys=True) + "\n").encode()
        marker.write_bytes(hashlib.sha256(data).hexdigest().encode() + b" " + data)
        run = self.install(bundle, code=2)
        self.assertIn(b"original installer: " + os.fsencode(marker), run.stderr)
        self.assertTrue(successor.is_file())
        marker.write_bytes(raw)
        self.install(bundle)
        self.assertFalse(self.residue())

    def test_uncommitted_checkpoint_requires_intact_record_and_confirmed_id(self):
        self.interrupt("before-checkpoint")
        work, = self.management.glob(".staging-*")
        marker = self.management / "pending-write"
        before = marker.read_bytes()
        successor, = self.management.glob("pending-write.tmp-*")
        saved = successor.read_bytes()
        moved = self.prefix / "moved"
        successor.rename(moved)
        shutil.copy2(moved, successor)
        copied = successor.stat()
        run = self.install(bundle, code=2)
        self.assertIn(b"identity changed: " + os.fsencode(successor), run.stderr)
        self.assertNotIn(b"original installer", run.stderr)
        self.assertTrue(os.path.samestat(copied, successor.stat()))
        successor.unlink()
        moved.rename(successor)
        successor.write_bytes(saved[:-1])
        run = self.install(bundle, code=2)
        self.assertIn(b"checksum mismatch: " + os.fsencode(successor), run.stderr)
        self.assertEqual(successor.read_bytes(), saved[:-1])
        successor.write_bytes(saved)
        link = work / "current"
        original = self.prefix / "saved"
        link.rename(original)
        link.symlink_to(os.readlink(original))
        replaced = link.lstat()
        self.install(bundle, code=2)
        self.assertTrue(os.path.samestat(replaced, link.lstat()))
        self.assertEqual(before, marker.read_bytes())
        self.assertEqual(saved, successor.read_bytes())
        link.unlink()
        original.rename(link)
        self.install(bundle)
        self.assertFalse(self.residue())

    def test_pending_write_refuses_modified_or_replaced_file(self):
        for stage in ("lib/mognitio/journal.json", "bin/mgn", "lib/mognitio/install-state.json"):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / Path(stage).name
                self.install(previous)
                self.interrupt(stage)
                marker = self.management / "pending-write"
                record = marker.read_bytes()
                dest = self.prefix / stage
                temporary, = dest.parent.glob(dest.name + ".tmp-*")
                saved = self.prefix / "saved"
                temporary.rename(saved)
                shutil.copy2(saved, temporary)
                copy = temporary.stat()
                self.install(bundle, code=2)
                self.assertTrue(os.path.samestat(copy, temporary.stat()))
                self.assertEqual(marker.read_bytes(), record)
                temporary.rename(self.prefix / "copy")
                saved.rename(temporary)
                content = temporary.read_bytes()
                temporary.write_bytes(b"user")
                self.install(bundle, uninstall=True, code=2)
                self.assertEqual(temporary.read_bytes(), b"user")
                self.assertEqual(marker.read_bytes(), record)
                temporary.write_bytes(content)
                self.install(bundle)
                self.assertFalse(self.residue())
                self.versions("2.0.0")

    def test_pending_setup_refuses_foreign_entries_and_replaced_record(self):
        self.interrupt("lib/mognitio/journal.json")
        work, = self.management.glob(".staging-*")
        marker = self.management / "pending-write"
        log = marker.read_bytes()
        saved = self.prefix / "saved"
        marker.rename(saved)
        shutil.copy2(saved, marker)
        run = self.install(bundle, code=2)
        self.assertIn(b"identity changed: " + os.fsencode(marker), run.stderr)
        self.assertNotIn(b"original installer", run.stderr)
        self.assertEqual(marker.read_bytes(), log)
        marker.rename(self.prefix / "copy")
        saved.rename(marker)
        damaged = log.replace(b"journal.json", b"install-state.json")
        self.assertNotEqual(damaged, log)
        marker.write_bytes(damaged)
        self.install(bundle, code=2)
        self.assertEqual(marker.read_bytes(), damaged)
        marker.write_bytes(log)
        extra = work / "payload/extra"
        extra.write_bytes(b"user")
        pending = self.residue()
        self.install(bundle, code=2)
        self.assertEqual(extra.read_bytes(), b"user")
        self.assertEqual(self.residue(), pending)
        extra.unlink()
        self.install(bundle)
        self.assertFalse(self.residue())

    def test_kill_during_rollback_and_state_commit_recovery(self):
        for phase, target in (("entries", "lib/mognitio/install.py"),
                              ("switched", "lib/mognitio/install-state.json")):
            with self.subTest(phase=phase):
                self.prefix = self.prefix.parent / phase
                self.install(previous)
                self.install(bundle, fault=phase, code=2)
                self.interrupt(target)
                self.install(bundle)
                self.assertFalse(self.residue())
                self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertFalse(self.residue())

    def test_kill_before_placement_or_switch_reclaims_only_this_workspace(self):
        for stage in ("prepared", "entries"):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / stage
                self.install(previous)
                current = self.management / "current"
                original = os.readlink(current)
                user = self.management / ".staging-user"
                user.mkdir()
                (user / "keep").write_bytes(b"user")
                unrelated = self.management / ".switch-user"
                unrelated.symlink_to("missing")
                self.interrupt(stage)
                journal = self.management / "journal.json"
                entry = json.loads(journal.read_bytes())
                self.assertEqual(entry["phase"], stage)
                self.assertEqual(os.readlink(current), original)
                work = self.management / entry["workspace"]["name"]
                self.assertTrue((work / "current").is_symlink())
                self.assertEqual((work / "payload/payload.json").is_file(), stage == "prepared")
                self.install(bundle)
                self.assertFalse(journal.exists())
                self.assertFalse(work.exists())
                self.versions("2.0.0")
                self.install(bundle, uninstall=True)
                self.assertEqual(list(self.management.glob(".staging-*")), [user])
                self.assertEqual(list(self.management.glob(".switch-*")), [unrelated])
                self.assertEqual((user / "keep").read_bytes(), b"user")
                self.assertEqual(os.readlink(unrelated), "missing")

    def test_kill_after_rollback_cleanup_before_journal_removal(self):
        self.interrupt("entries")
        self.interrupt("recovered")
        self.assertTrue((self.management / "journal.json").is_file())
        self.assertFalse(list(self.management.glob(".staging-*")))
        self.install(bundle)
        self.assertFalse((self.management / "journal.json").exists())
        self.versions("2.0.0")

    def test_recovery_preserves_changed_workspace_and_journal(self):
        for stage in ("prepared", "entries"):
            with self.subTest(stage=stage):
                self.prefix = self.prefix.parent / stage
                self.interrupt(stage)
                journal = self.management / "journal.json"
                original = journal.read_bytes()
                work = self.management / json.loads(original)["workspace"]["name"]
                saved = self.prefix / "saved"
                for path in (work, work / ("payload/NOTICES.txt" if stage == "prepared" else "current")):
                    path.rename(saved)
                    if path == work:
                        self.install(bundle, code=2)
                        self.assertEqual(journal.read_bytes(), original)
                        self.assertTrue(saved.is_dir())
                    if saved.is_symlink():
                        path.symlink_to(os.readlink(saved))
                    elif saved.is_dir():
                        shutil.copytree(saved, path, symlinks=True)
                    else:
                        path.write_bytes(b"changed")
                    before = path.lstat()
                    self.install(bundle, code=2)
                    self.assertTrue(os.path.samestat(before, path.lstat()))
                    self.assertEqual(journal.read_bytes(), original)
                    self.assertEqual((self.prefix / "bin/mgn").exists(), stage == "entries")
                    path.rename(self.prefix / ("copy-" + path.name))
                    saved.rename(path)
                extra = work / "extra"
                extra.write_bytes(b"user")
                self.install(bundle, code=2)
                self.assertEqual(extra.read_bytes(), b"user")
                self.assertEqual(journal.read_bytes(), original)
                extra.unlink()
                self.install(bundle)
                self.assertFalse(work.exists())
                self.assertFalse(journal.exists())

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
