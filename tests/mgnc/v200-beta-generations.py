#!/usr/bin/env python3
"""Exercise both self-built candidate generations and compare their observable results."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost.bootstrap import validate_frozen
from tools.selfhost.payload import COMPILER, HOST, file_info, payload_identity


def verify(graph, payload, seed, output, rc=False, release=False):
    output.mkdir(parents=True)
    frozen = validate_frozen(graph / "inputs")
    identity = payload_identity(payload)
    channel = "release" if release else "rc.2" if rc else "beta"
    mode = "rc" if rc else channel
    expected = "2.0.0" if release else "2.0.0-" + channel
    assert identity["version"] == expected and identity["inputs"] == frozen["inputs"]
    assert identity["inputs"]["mode"] == mode
    triple = rc or release
    if triple:
        from tools.selfhost.prerelease import verify_chain
        series = json.loads((graph / "series.json").read_bytes())["series"] if release else None
        verify_chain(graph, payload, identity, series=series)
    assert not identity["inputs"]["dirty"]
    edges = json.loads((graph / "generations.json").read_bytes())
    roles = ("C", "D") if triple else ("B", "C")
    assert set(edges) == ({"B", "C", "D"} if triple else {"B", "C"})
    assert edges["B"]["producerCompiler"]["sha256"] == identity["inputs"]["seed"]["sha256"]
    assert edges["D" if triple else "C"]["producerCompiler"] == file_info(payload / COMPILER)
    assert edges["C"]["producer"] == identity["build"]
    assert (graph / roles[0] / "compiler").read_bytes() == (graph / roles[1] / "compiler").read_bytes()
    stage = runpy.run_path(str(ROOT / "scripts/build-native-toolchain.py"))["stage_payload"]
    results = {}
    for role in roles:
        work = graph / role
        edge = edges[role]
        assert edge["isolated"] and edge == json.loads((work / "generation.json").read_bytes())
        assert validate_frozen(work / "inputs") == frozen
        assert edge["source"] == identity["inputs"]["source"] and edge["build"] == identity["build"]
        assert edge["output"] == file_info(work / "compiler") == dict(file_info(payload / COMPILER), mode=0o700)
        assert edge["adapter"] == file_info(payload / HOST)
        folder = output / role
        folder.mkdir()
        current = payload
        if role == roles[1]:
            current = folder / "payload"
            stage(work / "inputs", current, payload / HOST, frozen, work / "compiler", input_mode=0o700)
        assert file_info(current / "payload.json") == edge["payloadManifest"] == file_info(payload / "payload.json")

        def run(name, *args):
            print(role, name, flush=True)
            with (folder / (name + ".log")).open("wb") as log:
                subprocess.run([sys.executable, "-B", ROOT / "tests/mgnc" / (name + ".py"), *args],
                               cwd=folder, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=1200)

        # Assertion sites embed the input spelling in the ELF. Supply the same
        # relative path from separate generation directories for a byte comparison.
        if triple:
            run("v200-rc-operations", "--payload", current)
        run("v200-alpha-integers", "--compiler", current / COMPILER, "--output", "integers")
        run("v200-alpha-bootstrap", "--seed-payload", seed, f"--{mode}-payload", current, "--output", folder / "migration")
        run("v200-alpha-commands", f"--{mode}", "--payload", current)
        integers = json.loads((folder / "integers/results.json").read_bytes())
        migration = json.loads((folder / "migration/results.json").read_bytes())
        assert integers["complete"] and migration["complete"]
        results[role] = {
            "integers": integers["fixtures"],
            "observations": [(v["case"], v["exit"], v["stdout_hex"], v["stderr_hex"])
                             for v in integers["observations"]],
            "migration": [(v["case"], v["exit"], v["stdout"], v["stderr"])
                          for v in migration["cross_version"] if v["case"].startswith(channel + "-")],
            "elf": migration["reproducible_elf_sha256"],
        }
    assert all(results[role]["migration"] for role in roles)
    assert results[roles[0]] == results[roles[1]], "Generation observations differ"
    print("PASS isolated self-build, identical compiler, native integer and migration cases, CLI, ELF, test and LSP")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("graph", "payload", "seed-payload", "output"):
        parser.add_argument("--" + argument, required=True, type=Path)
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--rc", action="store_true")
    channel.add_argument("--release", action="store_true")
    args = parser.parse_args()
    verify(args.graph.resolve(), args.payload.resolve(), args.seed_payload.resolve(), args.output.resolve(),
           rc=args.rc, release=args.release)
