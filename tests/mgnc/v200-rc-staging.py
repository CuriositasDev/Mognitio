#!/usr/bin/env python3
"""Check version ordering, opt-in staging and isolation before a full build."""
import argparse
import io
import json
import shutil
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build, qualified_producer
from tools.selfhost import prerelease
from tools.selfhost.payload import COMPILER, HOST, canonical, file_info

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

    def test_reproducible_archives(self):
        package = runpy.run_path(str(ROOT / "scripts/package-toolchain.py"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products = []
            for index, stamp in enumerate((12345, 1234567890)):
                tree = root / str(index)
                (tree / "DEBIAN").mkdir(parents=True)
                (tree / "DEBIAN/control").write_text(
                    "Package: mognitio\nVersion: 2.0.0~rc.1-1\nArchitecture: amd64\n"
                    "Maintainer: ProjectCuriositas\nDescription: metadata fixture\n")
                (tree / "usr/bin").mkdir(parents=True)
                binary = tree / "usr/bin/mgn"
                binary.write_bytes(b"payload")
                binary.chmod(0o755)
                package["normalize_permissions"](tree)
                for member in [tree, *tree.rglob("*")]:
                    os.utime(member, (stamp, stamp))
                bundle = root / f"{index}.tar.gz"
                deb = root / f"{index}.deb"
                package["write_bundle"](tree / "usr", bundle)
                package["write_deb"](tree, deb)
                products.append((bundle.read_bytes(), deb.read_bytes()))
                header = products[-1][0][:10]
                self.assertFalse(header[3] & 8, "gzip must omit the host filename")
                self.assertEqual(int.from_bytes(header[4:8], "little"), 0)
                with tarfile.open(bundle) as archive:
                    self.assertEqual(archive.extractfile("mognitio/bin/mgn").read(), b"payload")
                    self.assertEqual(archive.getmember("mognitio/bin/mgn").mode, 0o755)
                    for item in archive:
                        self.assertEqual((item.uid, item.gid, item.uname, item.gname, item.mtime),
                                         (0, 0, "root", "root", 0))
                for part in ("--fsys-tarfile", "--ctrl-tarfile"):
                    data = subprocess.check_output(["dpkg-deb", part, deb])
                    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                        for item in archive:
                            self.assertEqual((item.uid, item.gid, item.mtime), (0, 0, 0))
            self.assertEqual(products[0], products[1])

    def test_isolation_required(self):
        with self.assertRaisesRegex(ValueError, "generation options"):
            build(None, None, None, "rc", False)

    def test_payload_rechecks_real_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "producer"
            shutil.copytree(rc1, root)
            original = prerelease.payload_identity(root, rc_seed=True)
            self.assertEqual(original["version"], "2.0.0-rc.1")
            # Same length, permissions and mtime. Exercise a non-first hash
            # chunk, the final chunk, and each parsed metadata document.
            for member in (COMPILER, "inventory.json", "identity.json", "host-lock.json"):
                path = root / member
                info = path.stat()
                for offset in ([8 * 1024 * 1024 + 5, info.st_size - 1] if member == COMPILER else [0]):
                    with path.open("r+b") as stream:
                        stream.seek(offset)
                        byte = stream.read(1)
                        stream.seek(offset)
                        stream.write(bytes([byte[0] ^ 1]))
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                    with self.assertRaisesRegex(ValueError, "Payload component mismatch"):
                        prerelease.payload_identity(root, rc_seed=True)
                    with path.open("r+b") as stream:
                        stream.seek(offset)
                        stream.write(byte)
            self.assertEqual(prerelease.payload_identity(root, rc_seed=True), original)

    def test_pinned_rc1(self):
        _, producer = qualified_producer(rc1, "rc")
        self.assertEqual(producer["version"], "2.0.0-rc.1")
        with self.assertRaisesRegex(ValueError, "bootstrap payload"):
            qualified_producer(rc1, "beta")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "packages"
            result = subprocess.run([sys.executable, "-IB", ROOT / "scripts/package-toolchain.py",
                                     rc1, "--rc-graph", Path(temp), "--output", output], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())


class GenerationGraph(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.seed = self.root / "seed"
        for name, data in ((COMPILER, b"pinned"), (HOST, b"host"), ("payload.json", b"manifest")):
            path = self.seed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if name == COMPILER else 0o644)
        image = file_info(self.seed / COMPILER)
        receipt = dict(schema=1, bytes=image["size"], sha256=image["sha256"],
                       manifestSha256=file_info(self.seed / "payload.json")["sha256"], sourceCommit="a" * 40)
        self.producer = dict(schema=2, version="2.0.0-rc.1", build="old-build",
                             inputs=dict(commit="a" * 40, dirty=False))
        self.inputs = dict(mode="rc", dirty=False, source="source", seed={k:v for k,v in receipt.items() if k != "schema"})
        self.frozen = dict(build="new-build", version="2.0.0-rc.2", inputs=self.inputs)
        self.identity = dict(schema=2, version=self.frozen["version"], build=self.frozen["build"], inputs=self.inputs)
        (self.root / "packaging").mkdir()
        (self.root / "packaging/rc-seed.json").write_bytes(canonical(dict(
            receipt=receipt, candidate="2.0.0-rc.2", version="2.0.0-rc.1", build="old-build")))
        self.first_bytes = b"old-codegen"
        self.last_bytes = b"new-codegen"

        def freeze(root, destination, receipt, mode):
            destination.mkdir()
            (destination / "input").write_bytes(b"fixed")

        def identify(path, **kwargs):
            return self.producer if path == self.seed else json.loads((path / "identity.json").read_bytes())

        def generate(seed, work, command, isolate, original_producer, forbidden):
            output = work / "compiler"
            output.write_bytes(self.first_bytes if work.name == "B" else self.last_bytes)
            output.chmod(0o700)
            usage = dict(wallSeconds=0.1, maxRssKiB=1024, sampledTreeRssKiB=1024, samples=2,
                         kernelMaxRssKiB=900, exitCode=0, elapsedSeconds=0.2, remainingProcesses=[])
            (work / "resources.json").write_bytes(canonical(usage))
            return usage

        def stage(inputs, destination, adapter, frozen, output, input_mode):
            destination.mkdir(parents=True)
            for name, data in ((COMPILER, output.read_bytes()), (HOST, adapter.read_bytes()),
                               ("identity.json", canonical(self.identity)), ("payload.json", b"manifest")):
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(0o755 if name == COMPILER else 0o644)

        for name, value in (("ROOT", self.root), ("qualified_producer", lambda *args: (receipt, self.producer)),
                            ("freeze", freeze), ("validate_frozen", lambda path: self.frozen),
                            ("payload_identity", identify), ("generate", generate)):
            mocked = patch.object(prerelease, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        mocked = patch.object(prerelease.runpy, "run_path", return_value={"stage_payload":stage})
        mocked.start()
        self.addCleanup(mocked.stop)
        self.graph = self.root / "graph1"
        self.payload = self.root / "payload1"
        build(self.seed, self.graph, self.payload, "rc", True)

    def verify(self):
        return prerelease.verify_rc(self.graph, self.payload, self.identity)

    def test_b_differs_and_c_is_selected(self):
        self.verify()
        self.assertNotEqual((self.graph / "B/compiler").read_bytes(), (self.graph / "C/compiler").read_bytes())
        self.assertEqual((self.payload / COMPILER).read_bytes(), b"new-codegen")
        second, payload = self.root / "graph2", self.root / "payload2"
        build(self.seed, second, payload, "rc", True)
        prerelease.verify_rc_chains(self.graph, self.payload, second, payload)

    def test_incomplete_graph_rejected(self):
        path = self.graph / "generations.json"
        edges = json.loads(path.read_bytes())
        del edges["D"]
        path.write_bytes(canonical(edges))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.verify()

    def test_b_hash_cannot_be_replaced_by_c(self):
        path = self.graph / "generations.json"
        edges = json.loads(path.read_bytes())
        edges["C"]["producerCompiler"] = file_info(self.graph / "payloads/C" / COMPILER)
        path.write_bytes(canonical(edges))
        (self.graph / "C/generation.json").write_bytes(canonical(edges["C"]))
        with self.assertRaisesRegex(ValueError, "generation C"):
            self.verify()

    def test_forbidden_path_substitution_rejected(self):
        path = self.graph / "generations.json"
        edges = json.loads(path.read_bytes())
        edges["D"]["isolation"]["forbidden"][-1] = "/wrong/compiler"
        path.write_bytes(canonical(edges))
        (self.graph / "D/generation.json").write_bytes(canonical(edges["D"]))
        with self.assertRaisesRegex(ValueError, "generation D"):
            self.verify()

    def test_launcher_peak_cannot_replace_full_tree(self):
        path = self.graph / "generations.json"
        edges = json.loads(path.read_bytes())
        edge = edges["D"]
        edge["resources"]["maxRssKiB"] = 900
        path.write_bytes(canonical(edges))
        (self.graph / "D/generation.json").write_bytes(canonical(edge))
        (self.graph / "D/resources.json").write_bytes(canonical(edge["resources"]))
        with self.assertRaisesRegex(ValueError, "generation D"):
            self.verify()

    def test_b_payload_cannot_be_distributed(self):
        with self.assertRaisesRegex(ValueError, "verified C payload"):
            prerelease.verify_rc(self.graph, self.graph / "payloads/B", self.identity)

    def test_raw_mode_rejected(self):
        (self.graph / "D/compiler").chmod(0o755)
        with self.assertRaisesRegex(ValueError, "generation D"):
            self.verify()

    def test_distribution_directory_mode_rejected(self):
        (self.graph / "payloads/C/runtime").chmod(0o700)
        with self.assertRaisesRegex(ValueError, "generation C"):
            self.verify()

    def test_two_chain_initial_generation_mismatch_rejected(self):
        self.first_bytes = b"different-old-codegen"
        second, payload = self.root / "graph2", self.root / "payload2"
        build(self.seed, second, payload, "rc", True)
        with self.assertRaisesRegex(ValueError, "chain mismatch: B"):
            prerelease.verify_rc_chains(self.graph, self.payload, second, payload)

    def test_same_graph_rejected(self):
        with self.assertRaisesRegex(ValueError, "separate independent"):
            prerelease.verify_rc_chains(self.graph, self.payload, self.graph, self.payload)


class PackageVerification(unittest.TestCase):
    def test_unexpected_archive_modes_are_not_normalized_away(self):
        package = runpy.run_path(str(ROOT / "scripts/package-toolchain.py"))
        with tempfile.TemporaryDirectory() as temp:
            for kind, mode in ((tarfile.DIRTYPE, 0o775), (tarfile.REGTYPE, 0o664),
                               (tarfile.REGTYPE, 0o4755)):
                member = tarfile.TarInfo("mognitio/payload/member")
                member.type, member.mode = kind, mode
                with self.assertRaisesRegex(ValueError, "permissions"):
                    package["verified_member"](member, temp)

    def test_both_extracted_formats_match_selected_c(self):
        package = runpy.run_path(str(ROOT / "scripts/package-toolchain.py"))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            payload = root / "payload"
            payload.mkdir()
            ident = dict(schema=2, build="fixture-build", version="2.0.0-rc.2", inputs=dict(mode="rc"))
            (payload / "identity.json").write_bytes(canonical(ident))
            inventory = []
            for member in ("packaging/install.py", "packaging/install.sh", "scripts/package-toolchain.py"):
                inventory.append(dict(path=member, sha256=package["sha"](ROOT / member)))
            (payload / "inventory.json").write_bytes(canonical(inventory))
            compiler = payload / COMPILER
            compiler.parent.mkdir()
            compiler.write_bytes(b"selected-C")
            compiler.chmod(0o755)
            package["normalize_permissions"](payload)
            args = argparse.Namespace(payload=payload, output=root / "packages", rc_graph=root / "g1",
                                      rc_compare_graph=root / "g2", rc_compare_payload=root / "p2")
            from tools.selfhost import payload as payload_module
            with patch.object(payload_module, "payload_identity", return_value=ident) as identify, \
                    patch.object(prerelease, "verify_rc_chains") as compare:
                for mask in (0o002, 0o022, 0o077):
                    with self.subTest(umask=mask):
                        identify.reset_mock()
                        compare.reset_mock()
                        previous = os.umask(mask)
                        try:
                            package["run"](args)
                        finally:
                            os.umask(previous)
                        compare.assert_called_once_with(args.rc_graph, payload, args.rc_compare_graph, args.rc_compare_payload)
                        self.assertEqual(identify.call_count, 3)
            manifest = json.loads((args.output / "manifest.json").read_bytes())
            self.assertEqual(len(manifest["artifacts"]), 2)
            self.assertEqual(manifest["identity"], ident)


class IsolatedGeneration(unittest.TestCase):
    def test_namespace_exit_and_persistent_child(self):
        pending = {(37, b"1234")}
        with patch.object(prerelease, "observed_processes", side_effect=[pending, set()]):
            self.assertEqual(prerelease.finish_reaping(pending), ([37], []))
        with patch.object(prerelease, "observed_processes", return_value=pending):
            self.assertEqual(prerelease.finish_reaping(pending), ([37], [37]))
        self.assertFalse(prerelease.observed_processes({(os.getpid(), b"not-the-current-start")}))


    def test_isolation_and_resource_record(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            producer, work = root / "producer", root / "generation"
            (producer / "bin").mkdir(parents=True)
            (work / "inputs").mkdir(parents=True)
            script = producer / "bin/mgn"
            script.write_text("""#!/usr/bin/python3 -IS
from pathlib import Path
import time
data = bytearray(32 * 1024 * 1024)
time.sleep(0.35)
image = Path("../compiler")
image.write_bytes(b"image")
image.chmod(0o700)
""")
            script.chmod(0o755)
            usage = prerelease.generate(producer, work, [], True, producer)
            self.assertEqual((work / "compiler").read_bytes(), b"image")
            self.assertEqual(usage["exitCode"], 0)
            self.assertGreater(usage["kernelMaxRssKiB"], 32 * 1024)
            self.assertGreater(usage["sampledTreeRssKiB"], 32 * 1024)
            self.assertEqual(usage["maxRssKiB"], max(usage["sampledTreeRssKiB"], usage["kernelMaxRssKiB"]))
            self.assertEqual(usage["remainingProcesses"], [])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rc1-payload", required=True, type=Path)
    rc1 = parser.parse_args().rc1_payload.resolve()
    unittest.main(argv=[sys.argv[0]])
