#!/usr/bin/env python3
"""Check version ordering, opt-in staging and isolation before a full build."""
import argparse
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build, qualified_producer

version = runpy.run_path(str(ROOT / "packaging/install.py"))["version_tuple"]


class Staging(unittest.TestCase):
    def test_order(self):
        versions = ["1.9.0", "2.0.0-rc.1", "2.0.0-rc.2", "2.0.0-rc.10", "2.0.0", "2.0.1"]
        def deb(value):
            return value.replace("-rc.", "~rc.") + "-1"
        for left, right in zip(versions, versions[1:]):
            self.assertLess(version(left), version(right))
            subprocess.run(["dpkg", "--compare-versions", deb(left), "lt", deb(right)], check=True)

    def test_other_channels(self):
        for value in ("2.0.0-beta", "2.0.0-rc", "2.0.0-rc.0", "2.0.0-rc.01",
                      "2.0.0-rc.1+dev", "02.0.0", "2.0.1-rc.1", "2.0.0-rc.1\n"):
            with self.assertRaises(ValueError):
                version(value)

    def test_apt_control_fields(self):
        check = runpy.run_path(str(ROOT / "scripts/apt-repository.py"))["check_package"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src/DEBIAN").mkdir(parents=True)
            deb = root / "mognitio_2.0.0-1_amd64.deb"
            for suite, wire in (("stable", "1.9.0-1"), ("rc", "2.0.0~rc.1-1"), (None, "2.0.0~beta-1")):
                (root / "src/DEBIAN/control").write_text(
                    f"Package: mognitio\nVersion: {wire}\nArchitecture: amd64\n"
                    "Maintainer: ProjectCuriositas\nDescription: suite fixture\n")
                subprocess.run(["dpkg-deb", "--build", root / "src", deb], check=True, capture_output=True)
                for target in ("stable", "rc"):
                    if target == suite:
                        check(deb, target)
                    else:
                        with self.assertRaisesRegex(ValueError, "Unexpected package"):
                            check(deb, target)

    def test_isolation_required(self):
        with self.assertRaisesRegex(ValueError, "generation options"):
            build(None, None, None, "rc", False)

    def test_pinned_beta(self):
        _, producer = qualified_producer(beta, "rc")
        self.assertEqual(producer["version"], "2.0.0-beta")
        with self.assertRaisesRegex(ValueError, "bootstrap payload"):
            qualified_producer(beta, "beta")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "packages"
            result = subprocess.run([sys.executable, "-IB", ROOT / "scripts/package-toolchain.py",
                                     beta, "--rc-graph", Path(temp), "--output", output], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--beta-payload", required=True, type=Path)
    beta = parser.parse_args().beta_payload.resolve()
    unittest.main(argv=[sys.argv[0]])
