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


def verify(graph, payload, seed, output, rc=False):
    output.mkdir(parents=True)
    frozen = validate_frozen(graph / "inputs")
    identity = payload_identity(payload)
    channel = "rc.2" if rc else "beta"
    assert identity["version"] == "2.0.0-" + channel and identity["inputs"] == frozen["inputs"]
    assert identity["inputs"]["mode"] == ("rc" if rc else "beta")
    if rc:
        from tools.selfhost.prerelease import verify_rc
        verify_rc(graph, payload, identity)
    assert not identity["inputs"]["dirty"]
    edges = json.loads((graph / "generations.json").read_bytes())
    roles = ("C", "D") if rc else ("B", "C")
    assert set(edges) == ({"B", "C", "D"} if rc else {"B", "C"})
    assert edges["B"]["producerCompiler"]["sha256"] == identity["inputs"]["seed"]["sha256"]
    assert edges["D" if rc else "C"]["producerCompiler"] == file_info(payload / COMPILER)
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
        if rc:
            run("v200-rc-operations", "--payload", current)
        run("v200-alpha-integers", "--compiler", current / COMPILER, "--output", "integers")
        run("v200-alpha-bootstrap", "--seed-payload", seed, "--rc-payload" if rc else "--beta-payload", current, "--output", folder / "migration")
        run("v200-alpha-commands", "--rc" if rc else "--beta", "--payload", current)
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
    parser.add_argument("--rc", action="store_true")
    args = parser.parse_args()
    verify(args.graph.resolve(), args.payload.resolve(), args.seed_payload.resolve(), args.output.resolve(), rc=args.rc)
