"""Exercise the beta generation sandbox with bootstrap inputs under /usr."""
from pathlib import Path
import sys
import subprocess
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import generate
alpha = Path("/usr/local/mognitio-alpha")
checkout = Path("/usr/local/mognitio-src")
launch = subprocess.Popen


def verify(base):
    # Inject the two host directories immediately after the /usr bind. This
    # needs neither writes to the real /usr nor nested user namespaces.
    original = base / "original"
    (original / "runtime").mkdir(parents=True)
    (original / "runtime/compiler").touch()
    producer = base / "B"
    (producer / "bin").mkdir(parents=True)
    driver = producer / "bin/mgn"
    driver.write_text("""#!/bin/sh
set -eu
test "$PWD" = /work/inputs
test "$1" = build
test ! -e /usr/local/mognitio-alpha/runtime/compiler
test ! -e /usr/local/mognitio-src/compiler/mgnc/mognitio.toml
echo verified >../proof
""")
    driver.chmod(0o755)
    work = base / "C"
    (work / "inputs").mkdir(parents=True)
    proof = work / "proof"

    def with_layout(args, **kwargs):
        offset = args.index("/usr") + 2
        args[offset:offset] = ["--tmpfs", "/usr/local", "--ro-bind", original, alpha,
                               "--ro-bind", ROOT, checkout]
        if leak:
            index = next(i for i, arg in enumerate(args) if arg == "--tmpfs" and args[i+1] == leak)
            del args[index:index+2]
        return launch(args, stderr=errors, **kwargs)

    with (tempfile.TemporaryFile() as errors, patch.dict(generate.__globals__, ROOT=checkout),
          patch("subprocess.Popen", with_layout)):
        for leak in (alpha, checkout, None):
            errors.seek(0)
            errors.truncate()
            try:
                generate(producer, work, ["build"], True, alpha)
            except subprocess.CalledProcessError:
                errors.seek(0)
                message = errors.read()
                assert leak and b"Original bootstrap input visible" in message, message
                assert not proof.exists()
            else:
                assert not leak and proof.read_text() == "verified\n"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        verify(Path(directory))
    print("PASS generation C hides original alpha and checkout, rejects either exposed path")
