#!/usr/bin/env python3
"""Check the emitted small integer paths in a real, lowered application."""
import argparse
from pathlib import Path
import subprocess
import tempfile


def verify(payload):
    source = Path(__file__).parent / "fixtures/v200-rc-integers.mgn"
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        (root / "src").mkdir()
        (root / "src/app.mgn").write_bytes(source.read_bytes())
        manifest = root / "mognitio.toml"
        manifest.write_text('[project]\nname="app"\nroot_namespace="App"\n')
        program = root / "program"
        subprocess.run([payload / "bin/mgn", "build", manifest, "-o", program],
                       cwd=root, check=True, timeout=120)
        # The literal and its consumer often land in separate basic blocks.
        # A same-block-only implementation passes synthetic IR examples but
        # emits no fast path here. Each sequence ends at the fallback call.
        image = program.read_bytes()
        for op, sequence in (
            ("add", "a801740e488d51ff4801c270054889d0eb05e8"),
            ("sub", "a8017411488d51ff4989c04929d070054c89c0eb05e8"),
            ("compare", "a80174054839c8eb08e8"),
        ):
            if bytes.fromhex(sequence) not in image:
                raise AssertionError(f"missing {op} fast path")
        result = subprocess.run([program], cwd=root, capture_output=True, check=True, timeout=10)
        if result.stdout or result.stderr:
            raise AssertionError(result)
    print("PASS emitted integer operations, overflow fallback and repeated updates")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload", required=True, type=Path)
    verify(parser.parse_args().payload.resolve())
