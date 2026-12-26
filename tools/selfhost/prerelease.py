"""Generate and verify pinned compiler generations for prerelease and stable builds."""
import filecmp
import json
import os
import platform
import stat
import hashlib
import tarfile
import tempfile
from types import SimpleNamespace
import time
from pathlib import Path
import runpy
import shutil
import subprocess

from tools.selfhost.bootstrap import validate_frozen
from tools.selfhost.freeze import freeze
from tools.selfhost.payload import COMPILER, HOST, canonical, file_info, payload_identity

ROOT = Path(__file__).resolve().parents[2]


def qualified_producer(seed, mode):
    channel = "beta" if mode == "beta-development" else mode
    if channel not in ("beta", "rc", "release"):
        raise ValueError("Unknown producer profile")
    lock = json.loads((ROOT / f"packaging/{channel}-seed.json").read_bytes())
    receipt = lock["receipt"]
    if (file_info(seed / "payload.json")["sha256"] != receipt["manifestSha256"]
            or file_info(seed / COMPILER) != dict(mode=0o755, size=receipt["bytes"], sha256=receipt["sha256"])):
        raise ValueError("Unexpected bootstrap payload")
    if mode == "release" and (lock["version"] != "2.0.0" or lock["candidate"] != "2.0.1"
            or lock["schema"] != 2
            or lock["compilerMode"] != 0o755 or file_info(seed / HOST) != lock["adapter"]):
        raise ValueError("Invalid release producer or host adapter")
    identity = payload_identity(seed, bootstrap_seed=channel == "beta", rc_seed=channel == "rc")
    if (identity["build"] != lock["build"] or identity["version"] != lock["version"]
            or identity["inputs"]["commit"] != receipt["sourceCommit"] or identity["inputs"]["dirty"]):
        raise ValueError("Unexpected bootstrap identity")
    return receipt, identity


# Check the actual mount namespace immediately before starting the producer.
VERIFY_ISOLATION = """
import os, sys, time
paths = sys.argv[1:sys.argv.index("--")]
for path in paths:
    if os.path.lexists(path):
        raise SystemExit("Original bootstrap input visible inside sandbox")
if (set(os.listdir("/usr")) != {"bin", "lib", "lib64"}
        or set(os.listdir("/usr/bin")) != {"python3", "sh", "time"}):
    raise SystemExit("Unexpected system path visible inside sandbox")
args = sys.argv[sys.argv.index("--") + 1:]
with open("/work/start-ns", "x") as stamp:
    stamp.write(str(time.monotonic_ns()))
os.execv(args[0], args)
"""


def process_tree(pid):
    """Sample concurrent RSS on the host, including nested PID namespaces."""
    pending, seen = [pid], {}
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        path = Path("/proc") / str(current)
        try:
            fields = (path / "stat").read_bytes().rsplit(b")", 1)[1].split()
            seen[current] = (fields[19], int(fields[21]))
            for task in (path / "task").iterdir():
                try:
                    pending.extend(map(int, (task / "children").read_bytes().split()))
                except (FileNotFoundError, ProcessLookupError):
                    pass
        except (FileNotFoundError, ProcessLookupError):
            pass
    return seen


def observed_processes(observed):
    """Keep the start time in the identity, since a PID can be reused."""
    remaining = set()
    for pid, stamp in observed:
        try:
            fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if fields[19] == stamp:
                remaining.add((pid, stamp))
        except (FileNotFoundError, ProcessLookupError):
            pass
    return remaining


def finish_reaping(observed):
    # The namespace init and bwrap's outer launcher can exit in either order.
    # Include the bounded drain in elapsed time, keep the immediate snapshot
    # and reject a survivor, even a zombie. Never signal a reused PID.
    pending = observed_processes(observed)
    initial = sorted(pid for pid, _ in pending)
    deadline = time.monotonic() + 0.1
    while pending and time.monotonic() < deadline:
        time.sleep(0.002)
        pending = observed_processes(pending)
    return initial, sorted(pid for pid, _ in pending)


def measure(invocation, work):
    # A timer outside bwrap can report only the launcher's few MiB. Run the
    # kernel observer inside the sandbox and sample the full tree outside.
    resources = work / "resources.json"
    page_kib = os.sysconf("SC_PAGE_SIZE") // 1024
    peak = samples = 0
    observed = set()
    started = time.monotonic()
    child = subprocess.Popen(invocation, start_new_session=True)
    try:
        while True:
            tree = process_tree(child.pid)
            observed.update((pid, stamp) for pid, (stamp, _) in tree.items())
            peak = max(peak, sum(pages for _, pages in tree.values()) * page_kib)
            samples += 1
            try:
                status = child.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        child.kill()
        child.wait()
        raise
    initial, remaining = finish_reaping(observed)
    finished_ns = time.monotonic_ns()
    elapsed = finished_ns / 1e9 - started
    usage = json.loads(resources.read_text()) if status == 0 else {}
    if status == 0:
        # Separate the launcher's namespace setup from the timed build.
        start_ns = int((work / "start-ns").read_text())
        if not int(started * 1e9) <= start_ns < finished_ns:
            raise ValueError("Invalid build measurement interval")
        usage.update(commandStartNs=start_ns, reapedNs=finished_ns,
                     commandElapsedNs=finished_ns - start_ns)
    usage.update(exitCode=status, elapsedSeconds=elapsed, processesAtLauncherExit=initial,
                 remainingProcesses=remaining,
                 sampledTreeRssKiB=peak, samples=samples,
                 maxRssKiB=max(peak, usage.get("kernelMaxRssKiB", 0)))
    resources.write_bytes(canonical(usage) + b"\n")
    if remaining:
        raise ValueError("Generation left residual processes")
    if status:
        raise subprocess.CalledProcessError(status, invocation)
    return usage


def check_generation_paths(*paths):
    # Reserve the sandbox OS paths, including aliases through /bin and /lib.
    for path in paths:
        resolved = path.resolve()
        if any(resolved.is_relative_to(base) for base in ("/usr/bin", "/usr/lib", "/usr/lib64")):
            raise ValueError("Bootstrap path overlaps the system runtime: " + str(path))


def runtime_mounts():
    """Bind individual Ubuntu amd64 runtime files, never host directories."""
    python = Path("/usr/bin/python3")
    stdlib = Path("/usr/lib") / python.resolve().name
    # Use the distribution inventory so even a local install under the
    # standard library cannot introduce another compiler or its cache.
    files = subprocess.check_output(
        ["/usr/bin/dpkg-query", "-L", "lib" + stdlib.name + "-minimal",
         "lib" + stdlib.name + "-stdlib"], text=True, env={"LC_ALL": "C"})
    paths = {Path(line) for line in files.splitlines() if line.endswith((".py", ".so"))}
    paths = {p for p in paths if p.is_relative_to(stdlib) and not p.is_symlink()}
    paths.update((python, Path("/usr/bin/sh"), Path("/usr/bin/time"),
                  Path("/usr/lib64/ld-linux-x86-64.so.2")))
    lib = Path("/usr/lib/x86_64-linux-gnu")
    paths.update(lib / name for name in (
        "libc.so.6", "libm.so.6", "libz.so.1", "libexpat.so.1", "libgcc_s.so.1",
        "libstdc++.so.6", "libcrypto.so.3", "libbz2.so.1.0", "liblzma.so.5",
        "libzstd.so.1", "libffi.so.8"))
    mounts = []
    for path in sorted(paths):
        source = path.resolve(strict=True)
        if not source.is_file():
            raise ValueError("Expected a runtime file: " + str(path))
        mounts.extend(["--ro-bind", source, path])
    return mounts


def generate(seed, work, command, isolate, original_producer, forbidden=()):
    if not isolate:
        subprocess.run([seed / "bin/mgn", *command], cwd=work / "inputs", check=True,
                       env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "HOME": str(work)})
        return
    check_generation_paths(work)
    launcher = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                *runtime_mounts(), "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
                "--setenv", "LC_ALL", "C.UTF-8"]
    invocation = [*launcher, "--ro-bind", seed, "/producer", "--bind", work, "/work",
                    "--ro-bind", work / "inputs", "/work/inputs", "--chdir", "/work/inputs",
                    "--", "/usr/bin/python3", "-I", "-S", "-c", VERIFY_ISOLATION,
                    *map(str, [original_producer / COMPILER, ROOT / "compiler/mgnc/mognitio.toml", *forbidden]),
                    "--", "/usr/bin/time", "-f", '{"wallSeconds":%e,"kernelMaxRssKiB":%M}',
                    "-o", "/work/resources.json", "/producer/bin/mgn", *command]
    return measure(invocation, work)


def build(seed, graph, destination, mode, isolate, *, series=None, verification=None):
    triple = mode in ("rc", "release")
    if mode not in ("beta-development", "beta", "rc", "release") or (triple and not isolate):
        raise ValueError("Invalid generation options")
    if isolate:
        check_generation_paths(graph, destination)
    if mode == "release":
        if series not in ("E1", "E2") or verification is None:
            raise ValueError("Release generation requires a series and the signed 2.0.0 manifest")
        check_verification(verification)
        verify_producer_archive(seed, verification)
    elif series is not None or verification is not None:
        raise ValueError("Release options on a prerelease build")
    original_producer = seed.resolve()
    receipt, producer = qualified_producer(seed, mode)
    if (graph.is_relative_to(original_producer) or destination.is_relative_to(original_producer)
            or graph.exists() or destination.exists() or destination.is_relative_to(graph)
            or graph.is_relative_to(destination)):
        raise ValueError("Use fresh, separate graph and payload directories")
    graph.mkdir(parents=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.umask(0o022)
    if mode == "release":
        # Retain the actual A so the verifier can inspect the first edge too.
        shutil.copytree(seed, graph / "producer", symlinks=True)
        seed = graph / "producer"
        publication = graph / "publication"
        publication.mkdir()
        for name in ("manifest.json", "manifest.json.asc", *(a["filename"] for a in
                     json.loads(verification.read_bytes())["artifacts"])):
            shutil.copyfile(verification.parent / name, publication / name)
        check_verification(publication / "manifest.json")
        verify_producer_archive(seed, publication / "manifest.json")
        (graph / "series.json").write_bytes(canonical({"series": series, "graph": str(graph)}) + b"\n")
        receipt_path = graph / "release-receipt.json"
    else:
        receipt_path = graph / ("rc1-receipt.json" if mode == "rc" else "alpha-receipt.json")
    receipt_path.write_bytes(canonical(receipt) + b"\n")
    source = graph / "inputs"
    freeze(ROOT, source, receipt_path, mode=mode)
    frozen = validate_frozen(source)
    if mode == "release":
        runpy.run_path(str(source / "scripts/verify-release-notices.py"))["source_notices"](source)
    stage = runpy.run_path(str(source / "scripts/build-native-toolchain.py"))["stage_payload"]
    edges = {}
    roles = ("B", "C", "D") if triple else ("B", "C")
    host = {"system": platform.platform(), "python": platform.python_version(),
            "bwrap": file_info(Path(shutil.which("bwrap"))) if isolate else None,
            "timer": file_info(Path("/usr/bin/time")) if isolate else None}
    forbidden = []
    for role in roles:
        work = graph / role
        work.mkdir()
        inputs = work / "inputs"
        shutil.copytree(source, inputs, symlinks=True)
        if validate_frozen(source) != frozen or validate_frozen(inputs) != frozen:
            raise ValueError("Generation inputs changed")
        profile = dict(bootstrap_seed=not triple and role == "B", rc_seed=mode == "rc" and role == "B")
        producer_identity = payload_identity(seed, **profile)
        if producer_identity != producer:
            raise ValueError("Producer changed before generation")
        producer_compiler, adapter = file_info(seed / COMPILER), file_info(seed / HOST)
        output = work / "compiler"
        command = ["build", "compiler/mgnc/mognitio.toml", "-o", "../compiler"]
        print(f"Building {role} with {producer['version']}", flush=True)
        usage = generate(seed, work, command, isolate, original_producer, forbidden)
        if (validate_frozen(source) != frozen or validate_frozen(inputs) != frozen
                or payload_identity(seed, **profile) != producer):
            raise ValueError("Generation inputs changed during generation")
        image = file_info(output)
        if image["mode"] != 0o700:
            raise ValueError("Unexpected raw compiler mode")
        previous = "C" if triple else "B"
        if role == ("D" if triple else "C") and (
                edges[previous]["output"] != image or
                not filecmp.cmp(graph / previous / "compiler", output, shallow=False)):
            raise ValueError("Self-built compiler generations differ")
        payload = graph / "payloads" / role
        stage(inputs, payload, seed / HOST, frozen, output, input_mode=0o700)
        tree = payload_tree(payload)
        edges[role] = {
            "producer": producer["build"], "producerCompiler": producer_compiler,
            "adapter": adapter, "build": frozen["build"], "command": command,
            "source": frozen["inputs"]["source"], "output": image, "isolated": isolate,
            "payloadManifest": file_info(payload / "payload.json"),
        }
        if mode == "release":
            edges[role].update(series=series, parent={"B":"A", "C":"B", "D":"C"}[role],
                               producerManifest=file_info(seed / "payload.json"))
        if triple:
            edges[role].update(producerIdentity=producer, host=host, resources=usage,
                               isolation={"forbidden": list(map(str, [original_producer / COMPILER,
                                   ROOT / "compiler/mgnc/mognitio.toml", *forbidden])),
                                          "producer": "/producer", "network": False},
                               payloadTree=tree)
        (work / "generation.json").write_bytes(canonical(edges[role]) + b"\n")
        forbidden.append(seed / COMPILER)
        producer, seed = payload_identity(payload), payload
    chosen = "C" if triple else "B"
    compared = "D" if triple else "C"
    if payload_tree(graph / "payloads" / chosen) != payload_tree(graph / "payloads" / compared):
        raise ValueError("Generation payloads differ")
    (graph / "generations.json").write_bytes(canonical(edges) + b"\n")
    if triple:
        (graph / "transition.json").write_bytes(canonical({
            "from": "B", "to": "C", "sameCompiler": edges["B"]["output"] == edges["C"]["output"],
            "before": edges["B"]["output"], "after": edges["C"]["output"],
        }) + b"\n")
        verify_chain(graph, graph / "payloads/C", payload_identity(graph / "payloads/C"), series=series)
    shutil.copytree(graph / "payloads" / chosen, destination)
    if mode == "release":
        (graph / "selection.json").write_bytes(canonical(
            {"payload": str(destination), "series": series, "role": chosen}) + b"\n")
    print(destination)


def payload_tree(root):
    """Inventory all bytes, member types and permission bits, including directories."""
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        mode = path.lstat().st_mode
        name = path.relative_to(root).as_posix()
        if stat.S_ISREG(mode):
            result[name] = dict(type="file", **file_info(path))
        elif stat.S_ISDIR(mode):
            result[name] = dict(type="directory", mode=stat.S_IMODE(mode))
        else:
            raise ValueError("Unexpected distribution member type")
    return result


def check_verification(path):
    """Authenticate the pinned published producer using the repository's public trust."""
    lock = json.loads((ROOT / "packaging/release-seed.json").read_bytes())
    signature = path.with_suffix(".json.asc")
    if (path.name != "manifest.json" or lock["schema"] != 2 or lock["candidate"] != "2.0.1" or lock["version"] != "2.0.0"
            or lock["build"] != "59091b197849eebb8ea88411e39539da142dd4bc822da147a54b14d9c6cf0576"
            or lock["receipt"]["sourceCommit"] != "c26b6202d94a731411ec36f8e0f31f1c588d0d1c"
            or file_info(path)["sha256"] != lock["manifestSha256"]
            or file_info(signature)["sha256"] != lock["signatureSha256"]):
        raise ValueError("Expected the pinned signed formal 2.0.0 publication")
    manifest = json.loads(path.read_bytes())
    identity = manifest["identity"]
    inputs = identity["inputs"]
    if (manifest["schema"] != 1 or manifest["artifacts"] != lock["artifacts"]
            or identity["schema"] != 2 or identity["version"] != lock["version"]
            or identity["build"] != lock["build"] or inputs["mode"] != "release"
            or inputs["dirty"] is not False or inputs["baseVersion"] != lock["version"]
            or inputs["target"] != "linux-amd64"
            or inputs["commit"] != lock["receipt"]["sourceCommit"]):
        raise ValueError("Published producer identity differs from its release lock")
    config = json.loads((ROOT / "packaging/signing.json").read_bytes())
    public = ROOT / "packaging/mognitio.asc"
    with tempfile.TemporaryDirectory(prefix="mognitio-public-trust-") as directory:
        temporary = Path(directory)
        # Reuse expiration, revocation and designated-subkey checks; no secret keys.
        runpy.run_path(str(ROOT / "scripts/sign-release.py"))["validate_public_keys"](
            temporary, public, config)
        keyring = temporary / "public.gpg"
        subprocess.run(["gpg", "--batch", "--yes", "--dearmor", "--output", keyring, public],
                       check=True, capture_output=True)
        runpy.run_path(str(ROOT / "scripts/verify-bundle.py"))["verify"](SimpleNamespace(
            manifest=path, signature=signature, keyring=keyring,
            fingerprint=config["primary_fingerprint"]))
        status = subprocess.run(["gpgv", "--status-fd", "1", "--keyring", keyring,
                                 signature, path], check=True, capture_output=True, text=True)
        signers = [line.split()[2] for line in status.stdout.splitlines()
                   if line.startswith("[GNUPG:] VALIDSIG ")]
        if signers != [config["signing_fingerprint"]]:
            raise ValueError("Unexpected producer signing subkey")
    return manifest


def verify_producer_archive(seed, manifest_path):
    """Bind every extracted producer byte and permission to the signed offline bundle."""
    lock = json.loads((ROOT / "packaging/release-seed.json").read_bytes())
    artifact = next(a for a in lock["artifacts"] if a["filename"].endswith(".tar.gz"))
    archive_path = manifest_path.parent / artifact["filename"]
    if file_info(archive_path)["sha256"] != artifact["sha256"]:
        raise ValueError("Producer archive differs from the confirmed lock")
    expected = payload_tree(seed)
    actual = {}
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            if not member.name.startswith("mognitio/payload"):
                continue
            if member.name == "mognitio/payload":
                name = "."
            elif member.name.startswith("mognitio/payload/"):
                name = member.name[len("mognitio/payload/"):]
                if Path(name).as_posix() != name or ".." in Path(name).parts:
                    raise ValueError("Unsafe producer archive path")
            else:
                raise ValueError("Unexpected producer archive path")
            if name in actual:
                raise ValueError("Duplicate producer archive member")
            if member.isdir():
                actual[name] = dict(type="directory", mode=member.mode)
            elif member.isreg():
                data = archive.extractfile(member).read()
                actual[name] = dict(type="file", mode=member.mode, size=len(data),
                                    sha256=hashlib.sha256(data).hexdigest())
            else:
                raise ValueError("Unexpected producer archive member type")
    if actual != expected:
        raise ValueError("Producer payload differs from its signed archive")
    _, identity = qualified_producer(seed, "release")
    if identity != json.loads(manifest_path.read_bytes())["identity"]:
        raise ValueError("Producer payload differs from the signed identity")


def verify_rc(graph, payload, identity):
    return verify_chain(graph, payload, identity, series=None)


def verify_chain(graph, payload, identity, *, series):
    """Reconstruct B, C and D; require the selected C and its exact fixed point D."""
    frozen = validate_frozen(graph / "inputs")
    mode = "rc" if series is None else "release"
    receipt = "rc1-receipt.json" if series is None else "release-receipt.json"
    lock = json.loads((ROOT / f"packaging/{mode}-seed.json").read_bytes())
    if series is not None:
        if (series not in ("E1", "E2") or json.loads((graph / "series.json").read_bytes())
                != {"series": series, "graph": str(graph)}):
            raise ValueError("Incorrect release generation series")
        check_verification(graph / "publication/manifest.json")
        verify_producer_archive(graph / "producer", graph / "publication/manifest.json")
        _, first_producer = qualified_producer(graph / "producer", "release")
        if file_info(graph / "inputs/packaging/release-seed.json") != dict(
                file_info(ROOT / "packaging/release-seed.json"), mode=0o644):
            raise ValueError("Release seed lock changed")
    seed = {key: value for key, value in lock["receipt"].items() if key != "schema"}
    inputs = identity["inputs"]
    if (identity.get("schema") != 2 or inputs != frozen["inputs"] or inputs["dirty"]
            or inputs["mode"] != mode or inputs["seed"] != seed
            or identity["version"] != lock["candidate"] or identity["version"] != frozen["version"]
            or identity["build"] != frozen["build"] or payload_identity(payload) != identity
            or json.loads((graph / receipt).read_bytes()) != lock["receipt"]):
        raise ValueError("Expected the pinned build and its unmodified graph")
    edges = json.loads((graph / "generations.json").read_bytes())
    if list(edges) != ["B", "C", "D"]:
        raise ValueError("Incomplete or unordered generation graph")
    producer = lock["build"]
    compiler = dict(mode=0o755, size=seed["bytes"], sha256=seed["sha256"])
    previous_identity = None
    paths = edges["B"]["isolation"]["forbidden"]
    if (len(paths) != 2 or not Path(paths[0]).is_absolute() or not Path(paths[1]).is_absolute()
            or not paths[0].endswith("/" + COMPILER)
            or not paths[1].endswith("/compiler/mgnc/mognitio.toml")):
        raise ValueError("Invalid bootstrap paths")
    for role in ("B", "C", "D"):
        work, current = graph / role, graph / "payloads" / role
        edge = edges[role]
        current_identity = payload_identity(current)
        image = file_info(work / "compiler")
        if series is not None:
            parent = {"B":"A", "C":"B", "D":"C"}[role]
            parent_path = graph / "producer" if parent == "A" else graph / "payloads" / parent
            usage = edge["resources"]
            if (usage["commandStartNs"] != int((work / "start-ns").read_text())
                    or usage["commandElapsedNs"] <= 0
                    or usage["commandElapsedNs"] != usage["reapedNs"] - usage["commandStartNs"]):
                raise ValueError("Invalid release resource interval")
            if (edge["series"] != series or edge["parent"] != parent
                    or edge["producerManifest"] != file_info(parent_path / "payload.json")
                    or edge["adapter"] != lock["adapter"]
                    or (role == "B" and edge["producerIdentity"] != first_producer)):
                raise ValueError("Unexpected release producer for " + role)
        if (edge != json.loads((work / "generation.json").read_bytes())
                or validate_frozen(work / "inputs") != frozen
                or current_identity != identity or edge["producer"] != producer
                or edge["producerCompiler"] != compiler
                or edge["build"] != frozen["build"] or edge["source"] != inputs["source"]
                or edge["command"] != ["build", "compiler/mgnc/mognitio.toml", "-o", "../compiler"]
                or edge["output"] != image or image["mode"] != 0o700
                or file_info(current / COMPILER) != dict(image, mode=0o755)
                or edge["adapter"] != file_info(current / HOST)
                or edge["payloadManifest"] != file_info(current / "payload.json")
                or edge["payloadTree"] != payload_tree(current)
                or edge["isolated"] is not True or edge["isolation"]["network"] is not False
                or edge["isolation"]["producer"] != "/producer"
                or edge["isolation"]["forbidden"] != paths
                or edge["resources"] != json.loads((work / "resources.json").read_bytes())
                or edge["resources"]["exitCode"] != 0 or edge["resources"]["remainingProcesses"]
                or edge["resources"]["wallSeconds"] < 0 or edge["resources"]["samples"] < 1
                or edge["resources"]["kernelMaxRssKiB"] <= 0 or edge["resources"]["sampledTreeRssKiB"] <= 0
                or edge["resources"]["maxRssKiB"] != max(edge["resources"]["kernelMaxRssKiB"],
                                                         edge["resources"]["sampledTreeRssKiB"])
                or edge["resources"]["elapsedSeconds"] < 0
                or edge["host"] != edges["B"]["host"]):
            raise ValueError("Unexpected generation " + role)
        recorded_producer = edge["producerIdentity"]
        if role == "B":
            if (recorded_producer["build"] != lock["build"] or recorded_producer["version"] != lock["version"]
                    or recorded_producer["inputs"]["commit"] != seed["sourceCommit"]
                    or recorded_producer["inputs"]["dirty"]):
                raise ValueError("Unexpected pinned producer")
        elif recorded_producer != previous_identity:
            raise ValueError("Broken immediate producer link")
        if role == "B":
            paths = [*paths, paths[0] if series is None else str(graph / "producer" / COMPILER)]
        elif role == "C":
            paths = [*paths, str(graph / "payloads/B" / COMPILER)]
        previous_identity, producer, compiler = current_identity, identity["build"], file_info(current / COMPILER)
    if (edges["C"]["output"] != edges["D"]["output"]
            or payload_tree(graph / "payloads/C") != payload_tree(graph / "payloads/D")
            or payload_tree(payload) != payload_tree(graph / "payloads/C")):
        raise ValueError("Expected the verified C payload and identical D")
    transition = {"from": "B", "to": "C", "sameCompiler": edges["B"]["output"] == edges["C"]["output"],
                  "before": edges["B"]["output"], "after": edges["C"]["output"]}
    if json.loads((graph / "transition.json").read_bytes()) != transition:
        raise ValueError("Invalid B to C transition record")
    return frozen


def verify_rc_chains(graph, payload, other_graph, other_payload):
    return verify_chains(graph, payload, other_graph, other_payload, release=False)


def verify_release_chains(graph, payload, other_graph, other_payload):
    return verify_chains(graph, payload, other_graph, other_payload, release=True)


def verify_chains(graph, payload, other_graph, other_payload, *, release):
    """Verify two complete isolated chains and choose only the first C for distribution."""
    graph, other_graph = graph.resolve(), other_graph.resolve()
    if graph.is_relative_to(other_graph) or other_graph.is_relative_to(graph):
        raise ValueError("Use separate independent generation graphs")
    if release:
        locations = [graph, other_graph, payload.resolve(), other_payload.resolve()]
        if any(p.is_relative_to(q) for i, p in enumerate(locations)
               for j, q in enumerate(locations) if i != j):
            raise ValueError("Overlapping release inputs")
        for root, selected, series in ((graph, payload, "E1"), (other_graph, other_payload, "E2")):
            if json.loads((root / "selection.json").read_bytes()) != {
                    "series": series, "role": "C", "payload": str(selected.resolve())}:
                raise ValueError("Expected the selected C for " + series)
        # Equal bytes are required, but every generation must own its file.
        outputs = set()
        for root in (graph, other_graph):
            for role in ("B", "C", "D"):
                info = (root / role / "compiler").stat()
                key = (info.st_dev, info.st_ino)
                if key in outputs:
                    raise ValueError("Shared compiler in independent generations")
                outputs.add(key)
    first = verify_chain(graph, payload, payload_identity(payload), series="E1" if release else None)
    second = verify_chain(other_graph, other_payload, payload_identity(other_payload),
                          series="E2" if release else None)
    if first != second:
        raise ValueError("Independent chains used different frozen inputs")
    for role in ("B", "C", "D"):
        if (file_info(graph / role / "compiler") != file_info(other_graph / role / "compiler")
                or payload_tree(graph / "payloads" / role) != payload_tree(other_graph / "payloads" / role)):
            raise ValueError("Independent chain mismatch: " + role)
    left = json.loads((graph / "generations.json").read_bytes())
    right = json.loads((other_graph / "generations.json").read_bytes())
    if left["B"]["host"] != right["B"]["host"]:
        raise ValueError("Independent chains used different host inputs")
    print("PASS B1=B2 and C1=D1=C2=D2; selected first C")
    return first
