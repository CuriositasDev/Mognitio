#!/usr/bin/env python3
"""Offline, ownership-recorded user installation. Verify the bundle externally first."""
import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

TRANSACTION_STARTED = False
SELECTOR = "lib/mognitio/current"
ENTRIES = ("bin/mgn", "bin/mognitio-lsp", "lib/mognitio/uninstall.sh", "lib/mognitio/install.py")

def present(path):
    # A dangling link is still a directory entry owned by someone.
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def json_bytes(value):
    return (json.dumps(value, sort_keys=True) + "\n").encode()

def write_json(path, value):
    atomic_file(path, json_bytes(value), 0o600)

def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected regular metadata")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("Expected metadata object: " + str(path))
    return data

def record(path):
    if path.is_symlink():
        return {"kind": "link", "target": os.readlink(path)}
    if not path.is_file():
        raise ValueError("Not a regular owned file: " + str(path))
    return {"kind": "file", "digest": sha(path), "mode": path.stat().st_mode & 0o7777}

def matches(path, value):
    try:
        return record(path) == value
    except (OSError, ValueError):
        return False

def member(prefix, name):
    relative = Path(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts or str(relative) != name:
        raise ValueError("Unsafe ownership path")
    target = prefix / relative
    # Do not traverse changed directory links, including within old payloads.
    for parent in target.parents:
        if parent == prefix:
            break
        if parent.is_symlink():
            raise ValueError("Managed directory was replaced by a symlink")
    return target

def version_tuple(value):
    # The final component orders each RC below the corresponding stable version.
    match = re.fullmatch(r"(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(?:-rc[.]([1-9][0-9]*))?", value)
    if not match or (match[4] and match.group(1, 2, 3) != ("2", "0", "0")):
        raise ValueError("Expected a formal version or numbered 2.0.0 release candidate")
    return (*map(int, match.group(1, 2, 3)), 0 if match[4] else 1, int(match[4] or 0))

def verify_payload(payload, *, reference=None):
    if payload.is_symlink():
        raise ValueError("Payload directory is a symlink")
    manifest = load(payload / "payload.json")
    if reference is not None and manifest != reference:
        raise ValueError("Installed payload manifest differs from the bundle")
    expected = manifest["files"]
    members = set(expected) | {"payload.json"}
    native = manifest["identity"].get("schema") == 2
    if native:
        # Match the native launcher's closure, including empty directories and
        # broken links. Check it before running the installed version probe.
        members.update(str(p) for name in expected for p in Path(name).parents if p != Path("."))
        if (payload / "payload.json").stat().st_mode & 0o7777 != 0o644:
            raise ValueError("Invalid native payload manifest mode")
    actual = {str(p.relative_to(payload)) for p in payload.rglob("*") if native or p.is_file()}
    if actual != members:
        raise ValueError("Unexpected or missing payload entry")
    for name, item in expected.items():
        path = member(payload, name)
        if path.is_symlink() or not path.is_file() or sha(path) != item["sha256"] or path.stat().st_size != item["size"]:
            raise ValueError("Payload digest mismatch: " + name)
    identity = load(payload / "identity.json")
    if identity != manifest["identity"]:
        raise ValueError("Payload identity mismatch")
    if identity["inputs"]["target"] != "linux-amd64":
        raise ValueError("Wrong payload target")
    if version_tuple(identity["version"])[:3] >= (1, 9, 0) and identity.get("schema") != 2:
        raise ValueError("Mognitio 1.9 and later require a native payload")
    if identity["version"] == "2.0.0":
        if (identity["inputs"].get("mode") != "release" or identity["inputs"].get("dirty") is not False
                or identity["inputs"].get("baseVersion") != "2.0.0"):
            raise ValueError("Invalid 2.0.0 release identity")
        for notice in ("LICENSE", "NOTICES.txt", "ASMJIT-LICENSE.txt"):
            if expected.get(notice, {}).get("mode") != 0o644 or not expected[notice]["size"]:
                raise ValueError("Missing or invalid toolchain notice: " + notice)
    if "-rc." in identity["version"]:
        if identity["inputs"].get("mode") != "rc" or identity["inputs"].get("dirty") is not False:
            raise ValueError("Invalid release candidate identity")
    if native:
        for name, item in expected.items():
            if item.get("mode") != (payload / name).stat().st_mode & 0o7777:
                raise ValueError("Native payload permission mismatch: " + name)
        probe = subprocess.run([payload / "bin/mgn", "--version"], capture_output=True, timeout=15)
        if probe.returncode or probe.stderr or probe.stdout != ("Mognitio " + identity["version"] + "\n").encode():
            raise ValueError("Native compiler identity mismatch")
    return identity

def switch(current, target):
    # Keep the rename atomic without claiming a fixed name in the user prefix.
    with tempfile.TemporaryDirectory(prefix=".switch-", dir=current.parent) as directory:
        temporary = Path(directory) / "current"
        temporary.symlink_to(target)
        temporary.replace(current)

def file_record(data, mode):
    return {"kind": "file", "digest": hashlib.sha256(data).hexdigest(), "mode": mode}

def atomic_file(path, data, mode):
    # Replacing a directory entry never writes through its final symlink.
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)

def state_matches(path, value):
    if value is None:
        return not present(path)
    return matches(path, value)

def check_state(prefix, state):
    if not isinstance(state, dict):
        raise ValueError("Missing transaction ownership record")
    files = state.get("files")
    if (state.get("schema") != 1 or state.get("prefix") != str(prefix)
            or not isinstance(files, dict) or not set(ENTRIES).issubset(files)
            or not isinstance(state.get("directories", {}), dict)
            or not re.fullmatch("[0-9a-f]{64}", state.get("build", ""))):
        raise ValueError("Invalid ownership record for this prefix")
    version_tuple(state["version"])
    target = "versions/" + state["build"]
    if files.get(SELECTOR) != {"kind": "link", "target": target}:
        raise ValueError("Invalid ownership record for the selected version")
    if any(f"lib/mognitio/{target}/{name}" not in files for name in ("payload.json", "identity.json")):
        raise ValueError("Missing ownership of the selected payload")
    directories = state.get("directories", {})
    for name, value in files.items():
        if name == SELECTOR:
            continue
        if name not in ENTRIES and not re.fullmatch("lib/mognitio/versions/[0-9a-f]{64}/.+", name):
            raise ValueError("Unexpected ownership path: " + name)
        if (not isinstance(value, dict) or value.get("kind") != "file"
                or not re.fullmatch("[0-9a-f]{64}", value.get("digest", ""))
                or type(value.get("mode")) is not int or not 0 <= value["mode"] <= 0o7777):
            raise ValueError("Invalid file record: " + name)
        member(prefix, name)
    for name, value in directories.items():
        if (not re.fullmatch("lib/mognitio/versions/[0-9a-f]{64}(/.+)?", name)
                or not isinstance(value, list) or len(value) != 2 or not all(type(n) is int for n in value)):
            raise ValueError("Invalid directory record: " + name)
        member(prefix, name)

def verify_owned(prefix, state):
    for name, expected in state.get("directories", {}).items():
        path = member(prefix, name)
        if path.is_symlink() or not path.is_dir() or directory_id(path) != expected:
            raise ValueError("Owned payload directory changed: " + name)
    for name, expected in state["files"].items():
        if not matches(member(prefix, name), expected):
            raise ValueError("Owned contents changed: " + name)
    # Validate the old generation's inventory too, before inheriting it.
    target = "lib/mognitio/versions/" + state["build"]
    manifest = load(member(prefix, target + "/payload.json"))
    if (manifest["identity"]["build"] != state["build"] or manifest["identity"]["version"] != state["version"]
            or any(f"{target}/{name}" not in state["files"] for name in manifest["files"])):
        raise ValueError("Incomplete ownership record for the selected version")

def directory_id(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]

def staged_members(staged, target):
    # Rename preserves directory identity. Identical bytes alone cannot prove
    # that a pre-existing generation was placed by this transaction.
    files, directories = {}, {}
    for path in (staged, *staged.rglob("*")):
        name = str(target / path.relative_to(staged))
        if path.is_dir() and not path.is_symlink():
            directories[name] = directory_id(path)
        else:
            files[name] = record(path)
    return files, directories

def pending_payload(prefix, target, state):
    destination = member(prefix, target)
    if not present(destination):
        return []
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError("Interrupted payload directory changed")
    # A previous rollback may have removed some members already. Preflight
    # every remaining entry before touching either the payload or launchers.
    paths = []
    for path in (destination, *destination.rglob("*")):
        name = str(path.relative_to(prefix))
        if path.is_dir() and not path.is_symlink():
            if state["directories"].get(name) != directory_id(path):
                raise ValueError("Interrupted payload directory changed: " + name)
        elif name not in state["files"] or not matches(path, state["files"][name]):
            raise ValueError("Interrupted payload contents changed: " + name)
        paths.append(path)
    return sorted(paths, key=lambda path: len(path.parts), reverse=True)

def commit_state(path, journal):
    after = file_record(json_bytes(journal["state"]), 0o600)
    if matches(path, after):
        return  # Already committed, including a crash just before "cleaned".
    if journal["phase"] == "cleaned" or not state_matches(path, journal["priorState"]):
        raise ValueError("Ownership record changed during installation")
    write_json(path, journal["state"])

def recover(management):
    global TRANSACTION_STARTED
    journal = management / "journal.json"
    if not present(journal):
        return
    # A retained journal represents a partial operation even in a fresh process.
    TRANSACTION_STARTED = True
    entry = load(journal)
    current = management / "current"
    if present(current) and not current.is_symlink():
        raise ValueError("Interrupted transaction has a changed current selector")
    selected = os.readlink(current) if current.is_symlink() else None
    prefix = management.parent.parent
    state_file = management / "install-state.json"
    if "priorState" not in entry:
        raise ValueError("Missing prior ownership evidence. Recover with the original installer.")
    state = entry["state"]
    check_state(prefix, state)
    if (entry["new"] != "versions/" + state["build"] or set(entry["previous"]) != set(ENTRIES)
            or entry["phase"] not in ("prepared", "entries", "switched", "cleaned")):
        raise ValueError("Inconsistent transaction journal")
    if selected == entry["new"]:
        verify_owned(prefix, state)
        identity = verify_payload(member(management, selected))
        if identity["build"] != state["build"] or identity["version"] != state["version"]:
            raise ValueError("Interrupted transaction identity mismatch")
        commit_state(state_file, entry)
    elif selected == entry["old"] and entry["phase"] in ("prepared", "entries"):
        if not state_matches(state_file, entry["priorState"]):
            raise ValueError("Ownership record changed during installation")
        payload = pending_payload(prefix, "lib/mognitio/" + entry["new"], state)
        # Validate every entry before any rollback; keep the journal on conflict.
        rollback = []
        for name, previous in entry["previous"].items():
            path = member(prefix, name)
            before = None
            if previous is not None:
                data = base64.b64decode(previous["bytes"], validate=True)
                before = file_record(data, previous["mode"])
            if state_matches(path, before):
                continue
            expected = state["files"][name]
            if not matches(path, expected):
                raise ValueError("Interrupted transaction contents changed: " + name)
            rollback.append((path, previous, expected))
        for path, previous, expected in rollback:
            if not matches(path, expected):
                raise ValueError("Interrupted transaction contents changed: " + str(path))
            if previous is None:
                path.unlink()
            else:
                atomic_file(path, base64.b64decode(previous["bytes"], validate=True), previous["mode"])
        for path in payload:
            name = str(path.relative_to(prefix))
            if name in state["directories"] and directory_id(path) == state["directories"][name]:
                path.rmdir()
            elif name in state["files"] and matches(path, state["files"][name]):
                path.unlink()
            else:
                raise ValueError("Interrupted payload changed during recovery: " + name)
    else:
        raise ValueError("Interrupted transaction has an unknown current selector")
    journal.unlink()
    TRANSACTION_STARTED = False

def fault(stage):
    if os.environ.get("MOGNITIO_INSTALL_FAULT") == stage:
        raise RuntimeError("Injected interruption at " + stage)

def uninstall(prefix, management, state, prior):
    global TRANSACTION_STARTED
    if not state:
        raise ValueError("Ownership record is missing")
    retained = []
    late = {"lib/mognitio/uninstall.sh", "lib/mognitio/install.py"}
    for name, value in state["files"].items():
        if name in late:
            continue
        path = member(prefix, name)
        if not present(path):
            continue
        if matches(path, value):
            TRANSACTION_STARTED = True
            path.unlink()
        else:
            retained.append(name)
    if retained:
        print("Retained modified files: " + ", ".join(retained), file=sys.stderr)
        return 2
    for name in late:
        path = member(prefix, name)
        if present(path) and not matches(path, state["files"][name]):
            print("Retained modified management file: " + name, file=sys.stderr)
            return 2
    state_file = management / "install-state.json"
    if not matches(state_file, prior):
        raise ValueError("Ownership record changed during uninstall")
    for name in late:
        member(prefix, name).unlink(missing_ok=True)
    state_file.unlink()
    # Older records contain no directory ownership. Never infer it by
    # walking the prefix, even for empty directories.
    for name, expected in sorted(state.get("directories", {}).items(), reverse=True):
        directory = member(prefix, name)
        if directory.is_dir() and not directory.is_symlink() and directory_id(directory) == expected:
            try:
                directory.rmdir()
            except OSError:
                pass  # Retain directories with user content.
    print("Mognitio uninstalled; unrelated files were retained.")
    return 0

def run(args):
    global TRANSACTION_STARTED
    if args.uninstall and args.version:
        raise ValueError("--uninstall cannot be combined with --version")
    prefix = Path(args.prefix).expanduser().absolute()
    if prefix != prefix.resolve() or str(prefix) in ("/", "/usr", "/usr/local", "/opt", "/bin", "/sbin"):
        raise ValueError("Choose a non-symlink user prefix outside system package locations")
    if os.geteuid() == 0:
        raise ValueError("Run the user installer without sudo")
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("Only Linux amd64 is supported")
    management = prefix / "lib/mognitio"
    bundle = Path(__file__).resolve().parent
    identity = None if args.uninstall else verify_payload(bundle / "payload")
    if identity and "-rc." in identity["version"] and args.version != identity["version"]:
        raise ValueError("Select this candidate explicitly with --version " + identity["version"])
    if identity and args.version and args.version != identity["version"]:
        raise ValueError("The bundle does not contain the requested version")
    if identity:
        version_tuple(identity["version"])
        required = sum(p.stat().st_size for p in (bundle / "payload").rglob("*") if p.is_file())
        existing = prefix
        while not existing.exists():
            existing = existing.parent
        if shutil.disk_usage(existing).free < required * 2 + 1024 * 1024:
            raise ValueError("Insufficient free space")
    for parent in [management, *management.parents]:
        if parent == prefix:
            break
        if parent.is_symlink():
            raise ValueError("Management path contains a symlink")
    management.mkdir(parents=True, exist_ok=True)
    if management.is_symlink():
        raise ValueError("Management directory is a symlink")
    lock_fd = os.open(management / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another installer operation holds the lock") from error
        recover(management)
        state_file = management / "install-state.json"
        state = None
        prior = None
        if present(state_file):
            prior = record(state_file)
            state = load(state_file)
            check_state(prefix, state)
        if args.uninstall:
            return uninstall(prefix, management, state, prior)
        assert identity is not None
        if not re.fullmatch("[0-9a-f]{64}", identity["build"]):
            raise ValueError("Invalid bundle build ID")
        target = "versions/" + identity["build"]
        destination = member(management, target)
        owned = {}
        directories = {}
        if state is not None:
            if version_tuple(identity["version"]) < version_tuple(state["version"]):
                raise ValueError("Downgrades are not supported")
            owned = dict(state["files"])
            directories = dict(state.get("directories", {}))
            verify_owned(prefix, state)
            if identity["version"] == state["version"]:
                if identity["build"] != state["build"]:
                    raise ValueError("The same version has different build contents")
                manifest = load(bundle / "payload/payload.json")
                if any(f"lib/mognitio/{target}/{name}" not in owned for name in (*manifest["files"], "payload.json")):
                    raise ValueError("Incomplete ownership record for the selected version")
                if verify_payload(destination, reference=manifest) != identity:
                    raise ValueError("Installed payload differs from the bundle")
                print("The same verified version is already installed.")
                return 0
        for name in (*ENTRIES, SELECTOR):
            if name not in owned and present(member(prefix, name)):
                raise ValueError("Installation path conflict: " + name)
        if present(destination):
            raise ValueError("Unowned payload path conflict: " + str(destination))
        previous = {}
        for name in ENTRIES:
            path = member(prefix, name)
            previous[name] = ({"bytes": base64.b64encode(path.read_bytes()).decode(),
                               "mode": path.stat().st_mode & 0o7777} if present(path) else None)
        entries = {}
        for tool in ["mgn", "mognitio-lsp"]:
            text = "#!/bin/sh\nexec " + shlex.quote(str(management / "current/bin" / tool)) + ' "$@"\n'
            entries["bin/" + tool] = (text.encode(), 0o755)
        entries["lib/mognitio/install.py"] = ((bundle / "install.py").read_bytes(),
                                             (bundle / "install.py").stat().st_mode & 0o777)
        text = ("#!/bin/sh\nexec python3 -I " + shlex.quote(str(management / "install.py")) +
                " --prefix " + shlex.quote(str(prefix)) + ' --uninstall "$@"\n')
        entries["lib/mognitio/uninstall.sh"] = (text.encode(), 0o755)
        current = management / "current"
        old = os.readlink(current) if current.is_symlink() else None
        destination.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=management) as temp:
            staged = Path(temp) / "payload"
            shutil.copytree(bundle / "payload", staged)
            if verify_payload(staged) != identity:
                raise ValueError("Staged payload changed")
            if identity.get("schema") != 2:
                subprocess.run([staged / "bin/mgn", "--version"], check=True, capture_output=True, timeout=10)
            files, created = staged_members(staged, destination.relative_to(prefix))
            if present(destination) or not state_matches(state_file, prior):
                raise ValueError("Installation destination or ownership changed during staging")
            if state is not None:
                verify_owned(prefix, state)
            owned.update(files)
            owned.update({name: file_record(data, mode) for name, (data, mode) in entries.items()})
            owned[SELECTOR] = {"kind": "link", "target": target}
            directories.update(created)
            new = {"schema": 1, "prefix": str(prefix), "version": identity["version"],
                   "build": identity["build"], "files": owned, "directories": directories}
            journal = {"phase": "prepared", "old": old, "new": target, "state": new,
                       "priorState": prior, "previous": previous}
            write_json(management / "journal.json", journal)
            TRANSACTION_STARTED = True
            fault("prepared")
            if present(destination):
                raise ValueError("Payload destination appeared before placement")
            staged.rename(destination)
        fault("placed")
        (prefix / "bin").mkdir(exist_ok=True)
        for name, (data, mode) in entries.items():
            path = member(prefix, name)
            if not state_matches(path, state["files"][name] if state else None):
                raise ValueError("Installation path changed: " + name)
            atomic_file(path, data, mode)
        journal["phase"] = "entries"
        write_json(management / "journal.json", journal)
        fault("entries")
        if (not state_matches(state_file, prior)
                or not state_matches(current, state["files"][SELECTOR] if state else None)):
            raise ValueError("Ownership or selector changed before switching")
        switch(current, target)
        journal["phase"] = "switched"
        write_json(management / "journal.json", journal)
        fault("switched")
        commit_state(state_file, journal)
        journal["phase"] = "cleaned"
        write_json(management / "journal.json", journal)
        fault("cleaned")
        (management / "journal.json").unlink()
        # Retain old generations; live sessions may still need their runtime.
        print("Installed " + identity["version"] + " in " + str(prefix))
        print("Add " + shlex.quote(str(prefix / "bin")) + " to PATH.")
        print("Uninstall: sh " + shlex.quote(str(management / "uninstall.sh")))
        return 0

if __name__ == "__main__":
    class Arguments(argparse.ArgumentParser):
        def error(self, message):
            self.exit(1, "Mognitio installer: " + message + "\n")
    parser = Arguments(description="Offline user installation from an externally verified bundle. No network download.")
    parser.add_argument("--prefix", default="~/.local")
    parser.add_argument("--version", help="Require this exact bundled version; does not download versions")
    parser.add_argument("--uninstall", action="store_true")
    try:
        sys.exit(run(parser.parse_args()))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print("Mognitio installer: " + str(error), file=sys.stderr)
        sys.exit(2 if TRANSACTION_STARTED or isinstance(error, RuntimeError) else 1)
