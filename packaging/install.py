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
import shlex
import shutil
import subprocess
import sys
import tempfile

TRANSACTION_STARTED = False

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def write_json(path, value):
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    temporary = Path(name)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)

def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected regular metadata")
    return json.loads(path.read_text())

def record(path):
    if path.is_symlink():
        return {"kind": "link", "target": os.readlink(path)}
    if not path.is_file():
        raise ValueError("Not a regular owned file: " + str(path))
    return {"kind": "file", "digest": sha(path), "mode": path.stat().st_mode & 0o777}

def matches(path, value):
    try:
        return record(path) == value
    except (OSError, ValueError):
        return False

def member(prefix, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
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
    import re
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
        return not path.exists() and not path.is_symlink()
    return matches(path, value)

def recover(management):
    global TRANSACTION_STARTED
    journal = management / "journal.json"
    if not journal.exists() and not journal.is_symlink():
        return
    # A retained journal represents a partial operation even in a fresh process.
    TRANSACTION_STARTED = True
    entry = load(journal)
    current = management / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("Interrupted transaction has a changed current selector")
    selected = os.readlink(current) if current.is_symlink() else None
    prefix = management.parent.parent
    if selected == entry["new"]:
        identity = verify_payload(management / selected)
        if identity["build"] != entry["state"]["build"]:
            raise ValueError("Interrupted transaction identity mismatch")
        for name, expected in entry["state"]["files"].items():
            if not matches(member(prefix, name), expected):
                raise ValueError("Interrupted transaction contents changed: " + name)
        write_json(management / "install-state.json", entry["state"])
    elif selected == entry["old"]:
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
            expected = entry["installed"][name]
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
    else:
        raise ValueError("Interrupted transaction has an unknown current selector")
    journal.unlink()
    TRANSACTION_STARTED = False

def fault(stage):
    if os.environ.get("MOGNITIO_INSTALL_FAULT") == stage:
        raise RuntimeError("Injected interruption at " + stage)

def uninstall(prefix, management, state):
    global TRANSACTION_STARTED
    if not state:
        raise ValueError("Ownership record is missing")
    retained = []
    late = {"lib/mognitio/uninstall.sh", "lib/mognitio/install.py"}
    for name, value in state["files"].items():
        if name in late:
            continue
        path = member(prefix, name)
        if not path.exists() and not path.is_symlink():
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
        if path.exists() and not matches(path, state["files"][name]):
            print("Retained modified management file: " + name, file=sys.stderr)
            return 2
    for name in late:
        member(prefix, name).unlink(missing_ok=True)
    (management / "install-state.json").unlink()
    (management / "journal.json").unlink(missing_ok=True)
    # Remove only empty directories. Unknown user files are always retained.
    for directory in sorted(management.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not directory.is_symlink():
            try:
                directory.rmdir()
            except OSError:
                pass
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
        state = load(state_file) if state_file.exists() else None
        if state and (state.get("schema") != 1 or state.get("prefix") != str(prefix)):
            raise ValueError("Ownership record does not match this prefix")
        if args.uninstall:
            return uninstall(prefix, management, state)
        assert identity is not None
        if state and version_tuple(identity["version"]) < version_tuple(state["version"]):
            raise ValueError("Downgrades are not supported")
        destinations = ["bin/mgn", "bin/mognitio-lsp", "lib/mognitio/current",
                        "lib/mognitio/uninstall.sh", "lib/mognitio/install.py"]
        target = "versions/" + identity["build"]
        destination = member(management, target)
        manifest = load(bundle / "payload/payload.json")
        if state and identity["version"] == state["version"]:
            if identity["build"] != state["build"]:
                raise ValueError("The same version has different build contents")
            owned = state["files"]
            required_names = set(destinations)
            required_names.update(f"lib/mognitio/{target}/{name}" for name in (*manifest["files"], "payload.json"))
            if (not required_names.issubset(owned)
                    or owned["lib/mognitio/current"] != {"kind": "link", "target": target}):
                raise ValueError("Invalid ownership record for the selected version")
            for name, value in owned.items():
                if not matches(member(prefix, name), value):
                    raise ValueError("Owned contents changed: " + name)
            if verify_payload(destination, reference=manifest) != identity:
                raise ValueError("Installed payload differs from the bundle")
            print("The same verified version is already installed.")
            return 0
        for name in destinations:
            path = member(prefix, name)
            if path.exists() or path.is_symlink():
                if not state or name not in state["files"] or not matches(path, state["files"][name]):
                    raise ValueError("Installation path conflict: " + name)
        destination.parent.mkdir(exist_ok=True)
        if destination.exists() or destination.is_symlink():
            if verify_payload(destination, reference=manifest) != identity:
                raise ValueError("Immutable payload path conflict")
        else:
            with tempfile.TemporaryDirectory(prefix=".staging-", dir=management) as temp:
                staged = Path(temp) / "payload"
                shutil.copytree(bundle / "payload", staged)
                verify_payload(staged)
                subprocess.run([str(staged / "bin/mgn"), "--version"], check=True, capture_output=True, timeout=10)
                staged.rename(destination)
        previous = {}
        for name in destinations:
            if name == "lib/mognitio/current":
                continue
            path = member(prefix, name)
            previous[name] = ({"bytes": base64.b64encode(path.read_bytes()).decode(),
                               "mode": path.stat().st_mode & 0o777} if path.exists() else None)
        entries = {}
        for tool in ["mgn", "mognitio-lsp"]:
            text = "#!/bin/sh\nexec " + shlex.quote(str(management / "current/bin" / tool)) + ' "$@"\n'
            entries["bin/" + tool] = (text.encode(), 0o755)
        entries["lib/mognitio/install.py"] = ((bundle / "install.py").read_bytes(),
                                             (bundle / "install.py").stat().st_mode & 0o777)
        text = ("#!/bin/sh\nexec python3 -I " + shlex.quote(str(management / "install.py")) +
                " --prefix " + shlex.quote(str(prefix)) + ' --uninstall "$@"\n')
        entries["lib/mognitio/uninstall.sh"] = (text.encode(), 0o755)
        owned = dict(state["files"]) if state else {}
        current = management / "current"
        old = os.readlink(current) if current.is_symlink() else None
        journal = {"phase": "prepared", "old": old, "new": target, "state": None, "previous": previous,
                   "installed": {name: file_record(data, mode) for name, (data, mode) in entries.items()}}
        write_json(management / "journal.json", journal)
        TRANSACTION_STARTED = True
        fault("prepared")
        (prefix / "bin").mkdir(exist_ok=True)
        for name, (data, mode) in entries.items():
            atomic_file(member(prefix, name), data, mode)
        uninstall_script = management / "uninstall.sh"
        for path in destination.rglob("*"):
            if path.is_file():
                owned[str(path.relative_to(prefix))] = record(path)
        for name in destinations:
            if name != "lib/mognitio/current":
                owned[name] = record(member(prefix, name))
        owned["lib/mognitio/current"] = {"kind": "link", "target": target}
        new = {"schema": 1, "prefix": str(prefix), "version": identity["version"],
               "build": identity["build"], "files": owned}
        journal["state"] = new
        write_json(management / "journal.json", journal)
        fault("entries")
        switch(current, target)
        journal["phase"] = "switched"
        write_json(management / "journal.json", journal)
        fault("switched")
        write_json(state_file, new)
        journal["phase"] = "cleaned"
        write_json(management / "journal.json", journal)
        fault("cleaned")
        (management / "journal.json").unlink()
        # Retain old generations; live sessions may still need their runtime.
        print("Installed " + identity["version"] + " in " + str(prefix))
        print("Add " + shlex.quote(str(prefix / "bin")) + " to PATH.")
        print("Uninstall: sh " + shlex.quote(str(uninstall_script)))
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
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print("Mognitio installer: " + str(error), file=sys.stderr)
        sys.exit(2 if TRANSACTION_STARTED or isinstance(error, RuntimeError) else 1)
