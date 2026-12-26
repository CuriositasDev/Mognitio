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
    # Inject host directories immediately after the /usr bind. This
    # needs neither writes to the real /usr nor nested user namespaces.
    original = base / "original"
    (original / "runtime").mkdir(parents=True)
    (original / "runtime/compiler").touch()
    # This installation is unrelated to the selected seed and checkout.
    legacy = base / "legacy"
    (legacy / "bin").mkdir(parents=True)
    (legacy / "bin/mgn").touch()
    producer = base / "B"
    (producer / "bin").mkdir(parents=True)
    driver = producer / "bin/mgn"
    driver.write_text("""#!/bin/sh
set -eu
test "$PWD" = /work/inputs
test "$1" = build
test ! -e /usr/local/mognitio-alpha/runtime/compiler
test ! -e /usr/local/mognitio-src/compiler/mgnc/mognitio.toml
test ! -e /usr/local/bin/mgn
echo verified >../proof
""")
    driver.chmod(0o755)
    work = base / "C"
    (work / "inputs").mkdir(parents=True)
    proof = work / "proof"

    def with_layout(args, **kwargs):
        offset = args.index("/usr") + 2
        args[offset:offset] = ["--tmpfs", "/usr/local", "--ro-bind", original, alpha,
                               "--ro-bind", ROOT, checkout, "--ro-bind", legacy / "bin", "/usr/local/bin"]
        if leak:
            # Restore just one path after the real masks. The preflight must
            # fail before the producer runs, even for an unlisted installation.
            source = {alpha: original, checkout: ROOT, Path("/usr/local/bin"): legacy / "bin"}[leak]
            at = args.index("--")
            args[at:at] = ["--ro-bind", source, leak]
        return launch(args, stderr=errors, **kwargs)

    with (tempfile.TemporaryFile() as errors, patch.dict(generate.__globals__, ROOT=checkout),
          patch("subprocess.Popen", with_layout)):
        for leak in (alpha, checkout, Path("/usr/local/bin"), None):
            errors.seek(0)
            errors.truncate()
            try:
                generate(producer, work, ["build"], True, alpha)
            except subprocess.CalledProcessError:
                errors.seek(0)
                message = errors.read()
                expected = (b"Local installation visible" if leak == Path("/usr/local/bin")
                            else b"Original bootstrap input visible")
                assert leak and expected in message, message
                assert not proof.exists()
            else:
                assert not leak and proof.read_text() == "verified\n"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        verify(Path(directory))
    print("PASS generation C hides original alpha, checkout and unrelated local installs")
