"""Generate and compare two native compiler generations from a pinned prerelease."""
import filecmp
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile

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
for path in sys.argv[1:3]:
    if os.path.lexists(path):
        raise SystemExit("Original bootstrap input visible inside sandbox")
os.execv(sys.argv[3], sys.argv[3:])
"""


def generate(seed, work, command, isolate, original_producer):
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
    subprocess.run([*launcher, "--ro-bind", seed, "/producer", "--bind", work, "/work",
                    "--ro-bind", work / "inputs", "/work/inputs", "--chdir", "/work/inputs",
                    "--", "/usr/bin/python3", "-I", "-S", "-c", VERIFY_ISOLATION,
                    original_producer / COMPILER, ROOT / "compiler/mgnc/mognitio.toml",
                    "/producer/bin/mgn", *command], check=True)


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
    receipt_path = graph / ("beta-receipt.json" if mode == "rc" else "alpha-receipt.json")
    receipt_path.write_bytes(canonical(receipt) + b"\n")
    source = graph / "inputs"
    freeze(ROOT, source, receipt_path, mode=mode)
    frozen = validate_frozen(source)
    stage = runpy.run_path(str(source / "scripts/build-native-toolchain.py"))["stage_payload"]
    edges = {}
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        for role in ("B", "C"):
            work = graph / role
            work.mkdir()
            inputs = work / "inputs"
            shutil.copytree(source, inputs, symlinks=True)
            if validate_frozen(inputs) != frozen:
                raise ValueError("Generation inputs changed")
            output = work / "compiler"
            command = ["build", "compiler/mgnc/mognitio.toml", "-o", "../compiler"]
            print(f"Building {role} with {producer['version']}", flush=True)
            generate(seed, work, command, isolate, original_producer)
            if validate_frozen(inputs) != frozen:
                raise ValueError("Frozen inputs changed during generation")
            image = file_info(output)
            if role == "C" and (edges["B"]["output"] != image or
                                not filecmp.cmp(graph / "B/compiler", output, shallow=False)):
                raise ValueError("Compiler B and C differ")
            payload = Path(scratch) / role
            stage(inputs, payload, seed / HOST, frozen, output, input_mode=0o700)
            edges[role] = {
                "producer": producer["build"], "producerCompiler": file_info(seed / COMPILER),
                "adapter": file_info(seed / HOST), "build": frozen["build"], "command": command,
                "source": frozen["inputs"]["source"], "output": image, "isolated": isolate,
                "payloadManifest": file_info(payload / "payload.json"),
            }
            (work / "generation.json").write_bytes(canonical(edges[role]) + b"\n")
            producer = payload_identity(payload)
            seed = payload
        if edges["B"]["payloadManifest"] != edges["C"]["payloadManifest"]:
            raise ValueError("Generation payloads differ")
        (graph / "generations.json").write_bytes(canonical(edges) + b"\n")
        (Path(scratch) / "B").rename(destination)
    print(destination)


def verify_rc(graph, payload, identity):
    """Require both isolated generations, not just a candidate version string."""
    frozen = validate_frozen(graph / "inputs")
    lock = json.loads((ROOT / "packaging/rc-seed.json").read_bytes())
    seed = {key: value for key, value in lock["receipt"].items() if key != "schema"}
    inputs = identity["inputs"]
    if (identity.get("schema") != 2 or inputs != frozen["inputs"] or inputs["dirty"]
            or inputs["mode"] != "rc" or inputs["seed"] != seed
            or identity["version"] != lock["candidate"] or identity["version"] != frozen["version"]
            or identity["build"] != frozen["build"]):
        raise ValueError("Expected the pinned RC build and its unmodified graph")
    edges = json.loads((graph / "generations.json").read_bytes())
    image = file_info(payload / COMPILER)
    expected = {
        "adapter": file_info(payload / HOST), "build": frozen["build"],
        "command": ["build", "compiler/mgnc/mognitio.toml", "-o", "../compiler"],
        "source": inputs["source"], "output": dict(image, mode=0o700),
        "isolated": True, "payloadManifest": file_info(payload / "payload.json"),
    }
    if set(edges) != {"B", "C"}:
        raise ValueError("Incomplete RC graph")
    producer = lock["build"]
    compiler = dict(mode=0o755, size=seed["bytes"], sha256=seed["sha256"])
    for role in ("B", "C"):
        work = graph / role
        edge = dict(expected, producer=producer, producerCompiler=compiler)
        if (edges[role] != edge or json.loads((work / "generation.json").read_bytes()) != edge
                or validate_frozen(work / "inputs") != frozen or file_info(work / "compiler") != edge["output"]):
            raise ValueError("Unexpected RC generation " + role)
        producer, compiler = identity["build"], image
