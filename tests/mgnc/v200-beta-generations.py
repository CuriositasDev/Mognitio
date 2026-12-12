#!/usr/bin/env python3
"""Exercise both self-built beta generations and compare their observable results."""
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


def verify(graph, payload, seed, output):
    output.mkdir(parents=True)
    frozen = validate_frozen(graph / "inputs")
    identity = payload_identity(payload)
    assert identity["version"] == "2.0.0-beta" and identity["inputs"] == frozen["inputs"]
    assert not identity["inputs"]["dirty"]
    edges = json.loads((graph / "generations.json").read_bytes())
    assert set(edges) == {"B", "C"}
    assert edges["B"]["producerCompiler"]["sha256"] == identity["inputs"]["seed"]["sha256"]
    assert edges["C"]["producerCompiler"] == file_info(payload / COMPILER)
    assert edges["C"]["producer"] == identity["build"]
    assert (graph / "B/compiler").read_bytes() == (graph / "C/compiler").read_bytes()
    stage = runpy.run_path(str(ROOT / "scripts/build-native-toolchain.py"))["stage_payload"]
    results = {}
    for role in ("B", "C"):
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
        if role == "C":
            current = folder / "payload"
            stage(work / "inputs", current, payload / HOST, frozen, work / "compiler", input_mode=0o700)
        assert file_info(current / "payload.json") == edge["payloadManifest"] == file_info(payload / "payload.json")

        def run(name, *args):
            print(role, name, flush=True)
            with (folder / (name + ".log")).open("wb") as log:
                subprocess.run([sys.executable, "-B", ROOT / "tests/mgnc" / (name + ".py"), *args],
                               check=True, stdout=log, stderr=subprocess.STDOUT, timeout=1200)

        run("v200-alpha-integers", "--compiler", current / COMPILER, "--output", folder / "integers")
        run("v200-alpha-bootstrap", "--seed-payload", seed, "--beta-payload", current, "--output", folder / "migration")
        run("v200-alpha-commands", "--beta", "--payload", current)
        integers = json.loads((folder / "integers/results.json").read_bytes())
        migration = json.loads((folder / "migration/results.json").read_bytes())
        assert integers["complete"] and migration["complete"]
        # The direct compiler prints the absolute input filename it was given.
        # Compare only after rebasing that directory, retaining each raw log.
        def diagnostic(row):
            return bytes.fromhex(row["stderr_hex"]).replace(bytes(folder / "integers"), b"$INPUT")
        results[role] = {
            "integers": integers["fixtures"],
            "observations": [(v["case"], v["exit"], v["stdout_hex"], diagnostic(v))
                             for v in integers["observations"]],
            "migration": [(v["case"], v["exit"], v["stdout"], v["stderr"])
                          for v in migration["cross_version"] if v["case"].startswith("beta-")],
            "elf": migration["reproducible_elf_sha256"],
        }
    assert results["B"] == results["C"], "Generation observations differ"
    print("PASS isolated self-build, identical compiler, native integer and migration cases, CLI, ELF, test and LSP")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("graph", "payload", "seed-payload", "output"):
        parser.add_argument("--" + argument, required=True, type=Path)
    args = parser.parse_args()
    verify(args.graph.resolve(), args.payload.resolve(), args.seed_payload.resolve(), args.output.resolve())
