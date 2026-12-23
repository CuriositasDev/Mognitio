#!/usr/bin/env python3
"""Offline, ownership-recorded user installation. Verify the bundle externally first."""
import argparse
import base64
from contextlib import contextmanager
import errno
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
import secrets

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

def file_record(data, mode):
    return {"kind": "file", "digest": hashlib.sha256(data).hexdigest(), "mode": mode}

def anonymous(directory):
    # An interrupted write has no directory entry, even after SIGKILL.
    try:
        fd = os.open(directory, os.O_TMPFILE | os.O_RDWR, 0o600)
    except OSError as error:
        if error.errno in (errno.EOPNOTSUPP, errno.EISDIR, errno.EINVAL):
            raise ValueError("Choose a prefix supporting Linux unnamed temporary files: " + str(directory)) from error
        raise
    return os.fdopen(fd, "w+b")

def publish(stream, path, mode):
    stream.flush()
    os.fchmod(stream.fileno(), mode)
    os.fsync(stream.fileno())
    # A directory descriptor selects linkat with AT_SYMLINK_FOLLOW for the
    # anonymous Linux file. A pre-existing destination always wins.
    parent = os.open(path.parent, os.O_DIRECTORY | os.O_PATH)
    try:
        os.link(f"/proc/self/fd/{stream.fileno()}", path.name, dst_dir_fd=parent, follow_symlinks=True)
    finally:
        os.close(parent)

def copy_payload_file(source, destination):
    path = Path(destination)
    with open(source, "rb") as incoming, anonymous(path.parent) as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
        publish(outgoing, path, os.fstat(incoming.fileno()).st_mode & 0o7777)
    return destination

def file_id(stream):
    info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino]

def append_entry(log, entry):
    data = json_bytes(entry)
    log.write(hashlib.sha256(data).hexdigest().encode() + b" " + data)
    log.flush()

def read_entry(line):
    checksum, _, data = line.partition(b" ")
    if checksum != hashlib.sha256(data).hexdigest().encode():
        raise ValueError("Pending write record changed")
    entry = json.loads(data)
    if not isinstance(entry, dict):
        raise ValueError("Invalid pending write record")
    return entry

@contextmanager
def pending_write(management, destination, *, staging=False):
    # At most one rename can be in flight under the installer lock. Before
    # the first journal commit this log also covers the empty staging tree.
    global TRANSACTION_STARTED
    marker = management / "pending-write"
    token = secrets.token_hex(16)
    with anonymous(management) as log:
        header = {"id": file_id(log), "token": token, "staging": staging,
                  "destination": str(destination.relative_to(management.parent.parent)),
                  "parent": directory_id(destination.parent)}
        append_entry(log, header)
        publish(log, marker, 0o600)
        TRANSACTION_STARTED = True
        yield log, token
        if directory_id(marker) != header["id"]:
            raise ValueError("Pending write record changed")
        marker.unlink()

def replace_file(path, data, mode, pending):
    log, token = pending
    temporary = path.with_name(path.name + ".tmp-" + token)
    with anonymous(path.parent) as stream:
        stream.write(data)
        append_entry(log, {"temporary": file_id(stream), "expected": file_record(data, mode)})
        os.fsync(log.fileno())
        publish(stream, temporary, mode)
        temporary.replace(path)

def atomic_file(path, data, mode):
    management = path.parent if path.parent.name != "bin" else path.parent.parent / "lib/mognitio"
    with pending_write(management, path) as pending:
        replace_file(path, data, mode, pending)

def state_matches(path, value):
    if value is None:
        return not present(path)
    return matches(path, value)

def inventories(files):
    generations = {}
    for name in files:
        if name.startswith("lib/mognitio/versions/"):
            generation, relative = name.split("/", 4)[3:]
            generations.setdefault(generation, set()).add(relative)
    return generations

def inventory_digest(state):
    # Detect incomplete records even when a previous uninstall attempt has
    # already removed the corresponding payload.json. This is a consistency
    # check, not a substitute for checking the actual directories and files.
    return hashlib.sha256(json_bytes({k: v for k, v in state.items() if k != "inventoryDigest"})).hexdigest()

def check_state(prefix, state):
    if not isinstance(state, dict):
        raise ValueError("Missing transaction ownership record")
    files = state.get("files")
    if (state.get("schema") not in (1, 2) or state.get("prefix") != str(prefix)
            or not isinstance(files, dict) or not set(ENTRIES).issubset(files)
            or not isinstance(state.get("directories", {}), dict)
            or not re.fullmatch("[0-9a-f]{64}", state.get("build", ""))):
        raise ValueError("Invalid ownership record for this prefix")
    if state["schema"] == 1 and ("inventoryDigest" in state or "preserve" in state):
        raise ValueError("Unexpected legacy ownership fields")
    if state["schema"] == 2:
        if state.get("inventoryDigest") != inventory_digest(state):
            raise ValueError("Incomplete or changed ownership record: install-state.json")
        if not isinstance(state.get("preserve"), list) or not set(state["preserve"]) <= set(state["directories"]):
            raise ValueError("Invalid retained directory list")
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
    for build, names in inventories(files).items():
        target = "lib/mognitio/versions/" + build
        if "payload.json" not in names or "identity.json" not in names:
            raise ValueError("Missing ownership of payload metadata: " + target)
        if state["schema"] == 2 or target in directories or (build == state["build"] and state["version"] == "2.0.0"):
            if any(str(Path(target) / parent) not in directories for name in names for parent in Path(name).parents):
                raise ValueError("Missing parent directory ownership: " + target)

def verify_owned(prefix, state, *, removing=False):
    # Preflight the entire installation before unlinking anything. A retry
    # may skip absent entries, never a replacement at a recorded path.
    for name, expected in state.get("directories", {}).items():
        path = member(prefix, name)
        if removing and not present(path):
            continue
        check_directory(path, expected)
    for name, expected in state["files"].items():
        path = member(prefix, name)
        if removing and not present(path):
            continue
        if not matches(path, expected):
            raise ValueError("Owned contents changed: " + name)
    for build, names in inventories(state["files"]).items():
        target = "lib/mognitio/versions/" + build
        path = member(prefix, target + "/payload.json")
        if removing and not present(path) and state["schema"] == 2:
            continue  # check_state verified the complete saved inventory.
        manifest = load(path)
        identity = manifest["identity"]
        if (identity["build"] != build or names != set(manifest["files"]) | {"payload.json"}
                or (build == state["build"] and identity["version"] != state["version"])):
            raise ValueError("Incomplete ownership record: " + target)

def inherited_directories(prefix, state):
    # Old installers recorded only files. Pin the parents observed during a
    # verified upgrade for later checks without acquiring the right to prune them.
    directories = dict(state.get("directories", {}))
    preserve = list(state.get("preserve", []))
    for build, names in inventories(state["files"]).items():
        target = "lib/mognitio/versions/" + build
        if target in directories:
            continue
        preserve.append(target)
        for name in names:
            for parent in Path(name).parents:
                key = str(Path(target) / parent)
                directories[key] = directory_id(member(prefix, key))
    return directories, preserve

def directory_id(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]

def prepare_workspace(management, source, journal):
    target = Path("lib/mognitio") / journal["new"]
    state = journal["state"]
    path = management / "journal.json"
    with pending_write(management, path, staging=True) as pending:
        log, token = pending
        work = management / (".staging-" + token)
        work.mkdir(mode=0o700)
        append_entry(log, {"directory": ".", "id": directory_id(work)})
        link = work / "current"
        link.symlink_to(journal["new"])
        append_entry(log, {"selector": journal["new"], "id": directory_id(link)})
        journal["workspace"] = {"name": work.name, "id": directory_id(work), "link": directory_id(link)}
        for item in (source, *sorted(source.rglob("*"))):
            relative = item.relative_to(source)
            name = str(target / relative)
            if item.is_dir() and not item.is_symlink():
                directory = work / "payload" / relative
                directory.mkdir()
                key = directory_id(directory)
                append_entry(log, {"directory": str(directory.relative_to(work)), "id": key})
                state["directories"][name] = key
            else:
                state["files"][name] = record(item)
        state["inventoryDigest"] = inventory_digest(state)
        replace_file(path, json_bytes(journal), 0o600, pending)
    return work

def check_directory(path, expected):
    if path.is_symlink() or not path.is_dir() or directory_id(path) != expected:
        raise ValueError("Owned payload directory changed: " + str(path))

def pending_payload(destination, target, state):
    # The same directory identities apply on either side of the rename.
    if not present(destination):
        return []
    check_directory(destination, state["directories"][target])
    pending = []
    for path in (destination, *destination.rglob("*")):
        name = str(Path(target) / path.relative_to(destination))
        if name in state["directories"]:
            expected = state["directories"][name]
            check_directory(path, expected)
        else:
            expected = state["files"].get(name)
            if expected is None or not matches(path, expected):
                raise ValueError("Interrupted payload contents changed: " + str(path))
        pending.append((path, expected))
    return sorted(pending, key=lambda item: len(item[0].parts), reverse=True)

def pending_workspace(management, entry, *, switching=False):
    info = entry["workspace"]
    if not re.fullmatch(r"[.]staging-[a-zA-Z0-9_-]+", info["name"]):
        raise ValueError("Invalid transaction workspace")
    work = management / info["name"]
    if not present(work) and (entry["phase"] == "cleaned" or entry.get("cleaning") is True):
        return []  # Cleanup completed before journal removal.
    check_directory(work, info["id"])
    if any(p.name not in ("current", "payload") for p in work.iterdir()):
        raise ValueError("Unrecognized transaction contents: " + str(work))
    pending = pending_payload(work / "payload", "lib/mognitio/" + entry["new"], entry["state"])
    link = work / "current"
    if switching and (pending or not present(link)):
        raise ValueError("Expected only the temporary selector before switching")
    if present(link):
        if directory_id(link) != info["link"] or not matches(link, entry["state"]["files"][SELECTOR]):
            raise ValueError("Temporary selector changed: " + str(link))
        pending.append((link, entry["state"]["files"][SELECTOR]))
    pending.append((work, info["id"]))
    return pending

def cleanup(pending):
    for path, expected in pending:
        if isinstance(expected, list):
            check_directory(path, expected)
            path.rmdir()
        elif matches(path, expected):
            path.unlink()
        else:
            raise ValueError("Interrupted payload changed during recovery: " + str(path))

def commit_state(path, journal):
    after = file_record(json_bytes(journal["state"]), 0o600)
    if matches(path, after):
        return  # Already committed, including a crash just before "cleaned".
    if journal["phase"] == "cleaned" or not state_matches(path, journal["priorState"]):
        raise ValueError("Ownership record changed during installation")
    write_json(path, journal["state"])

def unfinished_tree(work, entries):
    # No payload bytes can have been copied before the journal was committed.
    # Allow a retry after removing some of the recorded empty directories.
    if not present(work):
        return []
    if not entries or entries[0].get("directory") != ".":
        raise ValueError("Unidentified staging directory: " + str(work))
    check_directory(work, entries[0]["id"])
    expected = {}
    for entry in entries:
        if "selector" in entry:
            path = work / "current"
            value = {"kind": "link", "target": entry["selector"]}
        else:
            name = entry["directory"]
            if name != "." and not (name == "payload" or name.startswith("payload/")):
                raise ValueError("Invalid pending directory")
            path = work if name == "." else member(work, name)
            value = entry["id"]
        expected[path] = (entry["id"], value)
    pending = []
    for path in (work, *work.rglob("*")):
        if path not in expected or directory_id(path) != expected[path][0]:
            raise ValueError("Unrecognized staging entry: " + str(path))
        value = expected[path][1]
        if isinstance(value, list):
            check_directory(path, value)
        elif not matches(path, value):
            raise ValueError("Changed staging selector: " + str(path))
        pending.append((path, value))
    return sorted(pending, key=lambda item: len(item[0].parts), reverse=True)

def recover_write(management):
    marker = management / "pending-write"
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_mode & 0o7777 != 0o600:
        raise ValueError("Invalid pending write record")
    lines = marker.read_bytes().splitlines(keepends=True)
    if not lines:
        raise ValueError("Empty pending write record")
    header, *entries = map(read_entry, lines)
    token = header["token"]
    target = header["destination"]
    if (header["id"] != directory_id(marker) or not re.fullmatch("[0-9a-f]{32}", token)
            or target not in (*ENTRIES, "lib/mognitio/journal.json", "lib/mognitio/install-state.json")
            or (header["staging"] and target != "lib/mognitio/journal.json")):
        raise ValueError("Unrecognized pending write")
    destination = member(management.parent.parent, target)
    check_directory(destination.parent, header["parent"])
    temporary = destination.with_name(destination.name + ".tmp-" + token)
    record = entries.pop() if entries and "temporary" in entries[-1] else None
    pending = []
    if present(temporary):
        if (not record or directory_id(temporary) != record["temporary"] or temporary.is_symlink()
                or not matches(temporary, record["expected"])):
            raise ValueError("Pending file changed: " + str(temporary))
        pending.append((temporary, record["expected"]))
    if header["staging"]:
        if present(destination):
            # The journal took ownership of the tree just before the kill.
            if (not record or pending or directory_id(destination) != record["temporary"]
                    or not matches(destination, record["expected"])):
                raise ValueError("Initial transaction journal changed")
        else:
            pending.extend(unfinished_tree(management / (".staging-" + token), entries))
    elif entries:
        raise ValueError("Unexpected pending entries")
    cleanup(pending)
    if directory_id(marker) != header["id"]:
        raise ValueError("Pending write record changed")
    marker.unlink()

def recover(management):
    global TRANSACTION_STARTED
    if present(management / "pending-write"):
        TRANSACTION_STARTED = True
        recover_write(management)
        TRANSACTION_STARTED = False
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
    if "priorState" not in entry or "workspace" not in entry:
        raise ValueError("Missing transaction ownership evidence. Recover with the original installer.")
    state = entry["state"]
    check_state(prefix, state)
    if (entry["new"] != "versions/" + state["build"] or set(entry["previous"]) != set(ENTRIES)
            or entry["phase"] not in ("prepared", "entries", "switched", "cleaned")):
        raise ValueError("Inconsistent transaction journal")
    work = pending_workspace(management, entry)
    if selected == entry["new"]:
        verify_owned(prefix, state)
        identity = verify_payload(member(management, selected))
        if identity["build"] != state["build"] or identity["version"] != state["version"]:
            raise ValueError("Interrupted transaction identity mismatch")
        commit_state(state_file, entry)
    elif selected == entry["old"] and entry["phase"] in ("prepared", "entries"):
        if not state_matches(state_file, entry["priorState"]):
            raise ValueError("Ownership record changed during installation")
        target = "lib/mognitio/" + entry["new"]
        payload = pending_payload(member(prefix, target), target, state)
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
        cleanup(payload)
    else:
        raise ValueError("Interrupted transaction has an unknown current selector")
    if entry["phase"] != "cleaned" and not entry.get("cleaning"):
        # Only a cleanup that has actually started may resume without its
        # workspace. A missing workspace before this point is a conflict.
        entry["cleaning"] = True
        write_json(journal, entry)
    cleanup(work)
    journal.unlink()
    TRANSACTION_STARTED = False

def fault(stage):
    if os.environ.get("MOGNITIO_INSTALL_FAULT") == stage:
        raise RuntimeError("Injected interruption at " + stage)

def uninstall(prefix, management, state, prior):
    if not state:
        raise ValueError("Ownership record is missing")
    try:
        verify_owned(prefix, state, removing=True)
    except ValueError as error:
        print("Uninstall stopped, retained installation: " + str(error), file=sys.stderr)
        return 2

    state_file = management / "install-state.json"
    late = ("lib/mognitio/install.py", "lib/mognitio/uninstall.sh")
    def remove(name):
        global TRANSACTION_STARTED
        path = member(prefix, name)
        if present(path):
            if not matches(path, state["files"][name]):
                raise ValueError("Retained modified file: " + name)
            TRANSACTION_STARTED = True
            path.unlink()

    for name in state["files"]:
        if name not in late:
            remove(name)
    # Keep the retry command and metadata until all payload cleanup succeeds.
    preserve = state.get("preserve", [])
    for name, expected in sorted(state.get("directories", {}).items(), reverse=True):
        if any(name == root or name.startswith(root + "/") for root in preserve):
            continue
        directory = member(prefix, name)
        if not present(directory):
            continue
        check_directory(directory, expected)
        try:
            directory.rmdir()
        except OSError as error:
            if error.errno != errno.ENOTEMPTY:
                raise  # Keep unrelated user content in nonempty directories.
    if not matches(state_file, prior):
        raise ValueError("Ownership record changed during uninstall")
    for name in late:
        remove(name)
    state_file.unlink()
    print("Mognitio uninstalled; unrelated files were retained.")
    for name in preserve:
        if present(member(prefix, name)):
            print("Retained legacy directory: " + str(prefix / name))
            print("To reinstall an older release, use a fresh --prefix.")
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
        directories, preserve = {}, []
        if state is not None:
            if version_tuple(identity["version"]) < version_tuple(state["version"]):
                raise ValueError("Downgrades are not supported")
            owned = dict(state["files"])
            verify_owned(prefix, state)
            directories, preserve = inherited_directories(prefix, state)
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
        owned.update({name: file_record(data, mode) for name, (data, mode) in entries.items()})
        owned[SELECTOR] = {"kind": "link", "target": target}
        new = {"schema": 2, "prefix": str(prefix), "version": identity["version"],
               "build": identity["build"], "files": owned, "directories": directories, "preserve": preserve}
        journal = {"phase": "prepared", "old": old, "new": target, "state": new,
                   "priorState": prior, "previous": previous}
        work = prepare_workspace(management, bundle / "payload", journal)
        TRANSACTION_STARTED = True
        staged = work / "payload"
        try:
            shutil.copytree(bundle / "payload", staged, dirs_exist_ok=True, copy_function=copy_payload_file)
            if verify_payload(staged) != identity:
                raise ValueError("Staged payload changed")
            if identity.get("schema") != 2:
                subprocess.run([staged / "bin/mgn", "--version"], check=True, capture_output=True, timeout=10)
        except (OSError, ValueError, subprocess.SubprocessError):
            recover(management)
            raise
        if state is not None:
            verify_owned(prefix, state)
        fault("prepared")
        if present(destination) or not state_matches(state_file, prior):
            raise ValueError("Installation destination or ownership changed during staging")
        check_directory(work, journal["workspace"]["id"])
        check_directory(staged, new["directories"][str(destination.relative_to(prefix))])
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
        pending_workspace(management, journal, switching=True)
        (work / "current").replace(current)
        journal["phase"] = "switched"
        write_json(management / "journal.json", journal)
        fault("switched")
        verify_owned(prefix, new)
        commit_state(state_file, journal)
        journal["phase"] = "cleaned"
        write_json(management / "journal.json", journal)
        cleanup(pending_workspace(management, journal))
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
