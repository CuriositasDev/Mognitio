"""Generate and verify pinned prerelease compiler generations."""
import filecmp
import json
import os
import platform
import stat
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
    channel = "rc" if mode == "rc" else "beta"
    lock = json.loads((ROOT / f"packaging/{channel}-seed.json").read_bytes())
    receipt = lock["receipt"]
    if (file_info(seed / "payload.json")["sha256"] != receipt["manifestSha256"]
            or file_info(seed / COMPILER) != dict(mode=0o755, size=receipt["bytes"], sha256=receipt["sha256"])):
        raise ValueError("Unexpected bootstrap payload")
    identity = payload_identity(seed, bootstrap_seed=channel == "beta")
    if (identity["build"] != lock["build"] or identity["version"] != lock["version"]
            or identity["inputs"]["commit"] != receipt["sourceCommit"] or identity["inputs"]["dirty"]):
        raise ValueError("Unexpected bootstrap identity")
    return receipt, identity


# Check the actual mount namespace immediately before starting the producer.
VERIFY_ISOLATION = """
import os, sys
paths = sys.argv[1:sys.argv.index("--")]
for path in paths:
    if os.path.lexists(path):
        raise SystemExit("Original bootstrap input visible inside sandbox")
args = sys.argv[sys.argv.index("--") + 1:]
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
    elapsed = time.monotonic() - started
    usage = json.loads(resources.read_text()) if status == 0 else {}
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


def generate(seed, work, command, isolate, original_producer, forbidden=()):
    if not isolate:
        subprocess.run([seed / "bin/mgn", *command], cwd=work / "inputs", check=True,
                       env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "HOME": str(work)})
        return
    # Expose the selected producer, frozen inputs and OS only. In particular C
    # cannot reopen A or an installed compiler via the host filesystem.
    launcher = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
                "--setenv", "LC_ALL", "C.UTF-8"]
    # /usr is the only host tree exposed wholesale. Mask the real locations
    # both while bootstrapping B and when B takes over to build C.
    directories = {path for path in (Path("/usr/lib/mognitio"), Path("/usr/lib/sbcl")) if path.is_dir()}
    directories.update(path for path in (original_producer, ROOT, seed, work.parent)
                       if path.is_relative_to("/usr"))
    hidden = []
    for path in sorted(directories):
        if not any(path.is_relative_to(parent) for parent in hidden):
            launcher.extend(["--tmpfs", path])
            hidden.append(path)
    for path in map(Path, ("/usr/bin/mgn", "/usr/bin/mognitio-lsp", "/usr/bin/sbcl")):
        if path.exists() and not any(path.is_relative_to(parent) for parent in hidden):
            launcher.extend(["--ro-bind", "/dev/null", path])
    invocation = [*launcher, "--ro-bind", seed, "/producer", "--bind", work, "/work",
                    "--ro-bind", work / "inputs", "/work/inputs", "--chdir", "/work/inputs",
                    "--", "/usr/bin/python3", "-I", "-S", "-c", VERIFY_ISOLATION,
                    *map(str, [original_producer / COMPILER, ROOT / "compiler/mgnc/mognitio.toml", *forbidden]),
                    "--", "/usr/bin/time", "-f", '{"wallSeconds":%e,"kernelMaxRssKiB":%M}',
                    "-o", "/work/resources.json", "/producer/bin/mgn", *command]
    return measure(invocation, work)


def build(seed, graph, destination, mode, isolate):
    if mode not in ("beta-development", "beta", "rc") or (mode == "rc" and not isolate):
        raise ValueError("Invalid prerelease generation options")
    original_producer = seed.resolve()
    receipt, producer = qualified_producer(seed, mode)
    if (graph.exists() or destination.exists() or destination.is_relative_to(graph)
            or graph.is_relative_to(destination)):
        raise ValueError("Use fresh, separate graph and payload directories")
    graph.mkdir(parents=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.umask(0o022)
    receipt_path = graph / ("rc1-receipt.json" if mode == "rc" else "alpha-receipt.json")
    receipt_path.write_bytes(canonical(receipt) + b"\n")
    source = graph / "inputs"
    freeze(ROOT, source, receipt_path, mode=mode)
    frozen = validate_frozen(source)
    stage = runpy.run_path(str(source / "scripts/build-native-toolchain.py"))["stage_payload"]
    edges = {}
    roles = ("B", "C", "D") if mode == "rc" else ("B", "C")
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
        producer_identity = payload_identity(seed, bootstrap_seed=mode != "rc" and role == "B")
        if producer_identity != producer:
            raise ValueError("Producer changed before generation")
        producer_compiler, adapter = file_info(seed / COMPILER), file_info(seed / HOST)
        output = work / "compiler"
        command = ["build", "compiler/mgnc/mognitio.toml", "-o", "../compiler"]
        print(f"Building {role} with {producer['version']}", flush=True)
        usage = generate(seed, work, command, isolate, original_producer, forbidden)
        if (validate_frozen(source) != frozen or validate_frozen(inputs) != frozen
                or payload_identity(seed, bootstrap_seed=mode != "rc" and role == "B") != producer):
            raise ValueError("Generation inputs changed during generation")
        image = file_info(output)
        if image["mode"] != 0o700:
            raise ValueError("Unexpected raw compiler mode")
        previous = "C" if mode == "rc" else "B"
        if role == ("D" if mode == "rc" else "C") and (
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
        if mode == "rc":
            edges[role].update(producerIdentity=producer, host=host, resources=usage,
                               isolation={"forbidden": list(map(str, [original_producer / COMPILER,
                                   ROOT / "compiler/mgnc/mognitio.toml", *forbidden])),
                                          "producer": "/producer", "network": False},
                               payloadTree=tree)
        (work / "generation.json").write_bytes(canonical(edges[role]) + b"\n")
        forbidden.append(seed / COMPILER)
        producer, seed = payload_identity(payload), payload
    chosen = "C" if mode == "rc" else "B"
    compared = "D" if mode == "rc" else "C"
    if payload_tree(graph / "payloads" / chosen) != payload_tree(graph / "payloads" / compared):
        raise ValueError("Generation payloads differ")
    (graph / "generations.json").write_bytes(canonical(edges) + b"\n")
    if mode == "rc":
        (graph / "transition.json").write_bytes(canonical({
            "from": "B", "to": "C", "sameCompiler": edges["B"]["output"] == edges["C"]["output"],
            "before": edges["B"]["output"], "after": edges["C"]["output"],
        }) + b"\n")
        verify_rc(graph, graph / "payloads/C", payload_identity(graph / "payloads/C"))
    shutil.copytree(graph / "payloads" / chosen, destination)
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


def verify_rc(graph, payload, identity):
    """Reconstruct B, C and D; require the selected C and its exact fixed point D."""
    frozen = validate_frozen(graph / "inputs")
    lock = json.loads((ROOT / "packaging/rc-seed.json").read_bytes())
    seed = {key: value for key, value in lock["receipt"].items() if key != "schema"}
    inputs = identity["inputs"]
    if (identity.get("schema") != 2 or inputs != frozen["inputs"] or inputs["dirty"]
            or inputs["mode"] != "rc" or inputs["seed"] != seed
            or identity["version"] != lock["candidate"] or identity["version"] != frozen["version"]
            or identity["build"] != frozen["build"] or payload_identity(payload) != identity
            or json.loads((graph / "rc1-receipt.json").read_bytes()) != lock["receipt"]):
        raise ValueError("Expected the pinned RC build and its unmodified graph")
    edges = json.loads((graph / "generations.json").read_bytes())
    if list(edges) != ["B", "C", "D"]:
        raise ValueError("Incomplete or unordered RC graph")
    producer = lock["build"]
    compiler = dict(mode=0o755, size=seed["bytes"], sha256=seed["sha256"])
    previous_identity = None
    paths = edges["B"]["isolation"]["forbidden"]
    if (len(paths) != 2 or not Path(paths[0]).is_absolute() or not Path(paths[1]).is_absolute()
            or not paths[0].endswith("/" + COMPILER)
            or not paths[1].endswith("/compiler/mgnc/mognitio.toml")):
        raise ValueError("Invalid RC bootstrap paths")
    for role in ("B", "C", "D"):
        work, current = graph / role, graph / "payloads" / role
        edge = edges[role]
        current_identity = payload_identity(current)
        image = file_info(work / "compiler")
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
            raise ValueError("Unexpected RC generation " + role)
        recorded_producer = edge["producerIdentity"]
        if role == "B":
            if (recorded_producer["build"] != lock["build"] or recorded_producer["version"] != lock["version"]
                    or recorded_producer["inputs"]["commit"] != seed["sourceCommit"]
                    or recorded_producer["inputs"]["dirty"]):
                raise ValueError("Unexpected pinned RC.1 producer")
        elif recorded_producer != previous_identity:
            raise ValueError("Broken immediate producer link")
        if role == "B":
            paths = [*paths, paths[0]]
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
    """Verify two complete isolated chains and choose only the first C for distribution."""
    graph, other_graph = graph.resolve(), other_graph.resolve()
    if graph.is_relative_to(other_graph) or other_graph.is_relative_to(graph):
        raise ValueError("Use separate independent generation graphs")
    first = verify_rc(graph, payload, payload_identity(payload))
    second = verify_rc(other_graph, other_payload, payload_identity(other_payload))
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
