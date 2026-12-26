"""Check the actual generation namespace and reject OS path collisions."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost import prerelease


class Isolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_reserved_paths(self):
        alias = self.base / "alias"
        alias.symlink_to("/usr/lib")
        graph, output, seed = (self.base / name for name in ("graph", "output", "seed"))
        for path in (alias / "E1", Path("/usr/bin/E1"), Path("/lib64/E1")):
            for args in ((seed, path, output), (seed, graph, path)):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "system runtime"):
                    prerelease.build(*args, "beta", True)
        self.assertFalse(graph.exists())
        self.assertFalse(output.exists())

    def test_generation_only_sees_runtime_files(self):
        producer = self.base / "B"
        (producer / "bin").mkdir(parents=True)
        driver = producer / "bin/mgn"
        driver.write_text("""#!/bin/sh
set -eu
test "$PWD" = /work/inputs
test "$1" = build
test ! -e /usr/local/mognitio-alpha/runtime/compiler
test ! -e /usr/local/mognitio-src/compiler/mgnc/mognitio.toml
test ! -e /usr/local/legacy/bin/mgn
test ! -e /usr/src/legacy/bin/mgn
test ! -e /usr/src/E1/C/compiler
test ! -e /usr/bin/mgn
echo verified >../proof
""")
        driver.chmod(0o755)
        work = self.base / "E2/C"
        (work / "inputs").mkdir(parents=True)
        proof = work / "proof"
        alpha = Path("/usr/local/mognitio-alpha")
        checkout = Path("/usr/local/mognitio-src")
        with (patch.object(prerelease, "ROOT", checkout),
              patch.object(prerelease, "measure", wraps=prerelease.measure) as measure):
            prerelease.generate(producer, work, ["build"], True, alpha)
        self.assertEqual(proof.read_text(), "verified\n")
        proof.unlink()
        stamp = work / "start-ns"
        stamp.unlink()

        # A directory bind would include arbitrary installations or builds.
        args = measure.call_args.args[0]
        at = args.index("--")
        for i, option in enumerate(args[:at]):
            if option in ("--ro-bind", "--bind") and Path(args[i + 2]).is_relative_to("/usr"):
                self.assertEqual(option, "--ro-bind")
                self.assertTrue(Path(args[i + 1]).is_file(), args[i + 1])

        # Inject one host file per run. Fail before starting the producer
        # without changing the host or requiring nested user namespaces.
        for leak in (alpha / "runtime/compiler", checkout / "compiler/mgnc/mognitio.toml",
                     "/usr/local/legacy/bin/mgn", "/usr/src/legacy/bin/mgn",
                     "/usr/src/E1/C/compiler", "/usr/bin/mgn"):
            with self.subTest(leak=leak):
                result = subprocess.run([*args[:at], "--ro-bind", driver, leak, *args[at:]],
                                        capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"visible inside sandbox", result.stderr)
                self.assertFalse(proof.exists())
                self.assertFalse(stamp.exists())


if __name__ == "__main__":
    unittest.main()
