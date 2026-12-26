#!/usr/bin/env python3
"""Release graph, frozen input and packaging controls. Requires a clean checkout."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost import payload, prerelease
from tools.selfhost.freeze import freeze
from tools.selfhost.payload import canonical, file_info, payload_identity

original_read_text = Path.read_text
PACKAGE = runpy.run_path(str(ROOT / "scripts/package-toolchain.py"))["run"]


class Release(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)

    def test_producer_profiles_are_explicit(self):
        prerelease.check_verification(proof)
        receipt, producer = prerelease.qualified_producer(seed, "release")
        self.assertEqual(producer["version"], "2.0.0")
        with self.assertRaisesRegex(ValueError, "closure"):
            payload_identity(seed, rc_seed=True)
        with self.assertRaises(ValueError):
            prerelease.qualified_producer(seed, "rc")
        with self.assertRaises(ValueError):
            prerelease.build(seed, self.root / "graph", self.root / "out", "release", False,
                             series="E1", verification=proof)
        bad = self.root / "bad.json"
        bad = self.root / "manifest.json"
        bad.write_bytes(proof.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            prerelease.check_verification(bad)
        bad.write_bytes(canonical(dict(receipt, sha256="0" * 64)))
        with self.assertRaises(ValueError):
            freeze(ROOT, self.root / "wrong", bad, mode="release")
        self.assertFalse((self.root / "wrong").exists())

    def test_signed_producer_archive_and_tampering(self):
        prerelease.verify_producer_archive(seed, proof)
        bad = self.root / "manifest.json"
        bad.write_bytes(proof.read_bytes())
        bad.with_suffix(".json.asc").write_bytes(proof.with_suffix(".json.asc").read_bytes() + b" ")
        with self.assertRaises(ValueError):
            prerelease.check_verification(bad)
        lock = json.loads((ROOT / "packaging/release-seed.json").read_bytes())
        # Historical locks and same-version substitute builds are never accepted.
        for changes in (dict(version="2.0.0-rc.2"), dict(candidate="2.0.0"),
                        dict(build="0" * 64), dict(manifestSha256="0" * 64)):
            original = prerelease.json.loads
            def loads(data, *args, **kwargs):
                parsed = original(data, *args, **kwargs)
                return dict(parsed, **changes) if parsed == lock else parsed
            with self.subTest(changes=changes), patch.object(prerelease.json, "loads", loads):
                with self.assertRaises(ValueError):
                    prerelease.check_verification(proof)

    def test_freeze_requires_generated_integer_parity(self):
        receipt = self.root / "receipt.json"
        lock = json.loads((ROOT / "packaging/release-seed.json").read_bytes())
        receipt.write_bytes(canonical(lock["receipt"]))
        original = subprocess.run
        def run(command, *args, **kwargs):
            if command == ["python3", "-IB", "tools/selfhost/emit_integer.py", "--check"]:
                raise subprocess.CalledProcessError(1, command)
            return original(command, *args, **kwargs)
        with patch.object(subprocess, "run", run), self.assertRaises(subprocess.CalledProcessError):
            freeze(ROOT, self.root / "stale", receipt, mode="release")
        self.assertFalse((self.root / "stale").exists())

    def test_versioned_draft_notices(self):
        checker = runpy.run_path(str(ROOT / "scripts/verify-release-notices.py"))
        body = ("[MIT License](https://github.com/CuriositasDev/Mognitio/blob/v2.0.1/LICENSE) "
                "Copyright (c) 2026 CuriositasDev.")
        record = dict(isDraft=True, tagName="v2.0.1", body=body)
        checker["verify_release"](ROOT, record)
        for changes in (dict(isDraft=False), dict(tagName="v2.0.0"),
                        dict(body=body.replace("v2.0.1", "v2.0.0")),
                        dict(body=body.replace("CuriositasDev.", "AnotherOwner."))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                checker["verify_release"](ROOT, dict(record, **changes))

    def test_session_guard_requires_the_already_verified_build(self):
        identity = payload_identity(seed)
        with patch.object(payload, "request", wraps=payload.request) as request:
            with self.assertRaisesRegex(ValueError, "generation changed"):
                payload_identity(seed, expected_build="0" * 64)
            request.assert_not_called()
            self.assertEqual(payload_identity(seed, expected_build=identity["build"]), identity)
            self.assertEqual(request.call_args.kwargs["guard"], seed / "tools/lsp/worker_exec.py")

    def test_control_graph_and_packaging(self):
        # Exercise the real producer lock, freeze, manifests, graph verifier
        # and both archive writers. Substitute only compiler execution and its
        # observations. These control images cannot serve as a release build.
        original_request = payload.request
        original_run = subprocess.run

        def request(image, build, operation, **kwargs):
            if image.read_bytes() == b"test image":
                identity = json.loads((image.parents[1] / "identity.json").read_bytes())
                self.assertEqual(identity["build"], build)
                return SimpleNamespace(status="ok", fields=("2.0.1", identity["inputs"]["source"]))
            return original_request(image, build, operation, **kwargs)

        def run(command, *args, **kwargs):
            if len(command) == 2 and command[1] == "--version" and Path(command[0]).name in ("mgn", "mognitio-lsp"):
                title = "Mognitio" if Path(command[0]).name == "mgn" else "mognitio-lsp"
                return subprocess.CompletedProcess(command, 0, (title + " 2.0.1\n").encode(), b"")
            return original_run(command, *args, **kwargs)

        def generate(producer, work, command, isolate, original, forbidden):
            self.assertTrue(isolate)
            (work / "compiler").write_bytes(b"test image")
            (work / "compiler").chmod(0o700)
            (work / "start-ns").write_text("1")
            usage = dict(wallSeconds=1, maxRssKiB=100, sampledTreeRssKiB=100, samples=2,
                         kernelMaxRssKiB=90, exitCode=0, elapsedSeconds=1, remainingProcesses=[],
                         commandStartNs=1, reapedNs=2, commandElapsedNs=1)
            (work / "resources.json").write_bytes(canonical(usage))
            return usage

        with patch.object(payload, "request", request), patch.object(subprocess, "run", run), \
                patch.object(prerelease, "generate", generate):
            self.check_distribution()

    def check_distribution(self):
        first, second, left, right = (self.root / name for name in ("first", "second", "left", "right"))
        for series, graph, dest in (("E1", first, left), ("E2", second, right)):
            prerelease.build(seed, graph, dest, "release", True, series=series, verification=proof)
        args = dict(payload=left, release_graph=first, release_compare_graph=second,
                    release_compare_payload=right, output=self.root / "packages",
                    rc_graph=None, rc_compare_graph=None, rc_compare_payload=None)
        for changes in (dict(release_compare_graph=None), dict(release_compare_payload=None),
                        dict(release_graph=second), dict(rc_graph=first),
                        dict(payload=first / "payloads/B"), dict(payload=right)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                PACKAGE(argparse.Namespace(**{**args, **changes}))
            self.assertFalse((args["output"] / "manifest.json").exists())
        version_file = ROOT / "VERSION"
        with patch.object(Path, "read_text", autospec=True, side_effect=lambda p, *a, **k:
                          "2.0.0" if p == version_file else original_read_text(p, *a, **k)):
            with self.assertRaises(ValueError):
                PACKAGE(argparse.Namespace(**args))
        for victim in ("LICENSE", "ASMJIT-LICENSE.txt", "NOTICES.txt"):
            path = left / victim
            saved = path.read_bytes()
            path.unlink()
            with self.assertRaises(ValueError):
                payload_identity(left)
            path.write_bytes(saved)
            path.chmod(0o755)
            with self.assertRaises(ValueError):
                payload_identity(left)
            path.chmod(0o644)
            path.write_bytes(b" ")
            with self.assertRaises(ValueError):
                payload_identity(left)
            path.write_bytes(saved)
        edges = second / "generations.json"
        saved = edges.read_bytes()
        for change in ("missing", "parent", "series", "receipt"):
            data = json.loads(saved)
            if change == "missing":
                del data["D"]
            else:
                data["C"][{"parent":"parent", "series":"series", "receipt":"producerManifest"}[change]] = "invalid"
                (second / "C/generation.json").write_bytes(canonical(data["C"]))
            edges.write_bytes(canonical(data))
            with self.assertRaises(ValueError):
                prerelease.verify_release_chains(first, left, second, right)
            edges.write_bytes(saved)
            (second / "C/generation.json").write_bytes(canonical(json.loads(saved)["C"]) + b"\n")
        os.umask(0o077)
        PACKAGE(argparse.Namespace(**args))
        manifest = json.loads((args["output"] / "manifest.json").read_bytes())
        self.assertEqual(manifest["identity"], payload_identity(left))
        self.assertEqual(len(manifest["artifacts"]), 2)
        for item in manifest["artifacts"]:
            info = file_info(args["output"] / item["filename"])
            self.assertEqual((info["sha256"], info["size"]), (item["sha256"], item["size"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--producer-payload", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    options = parser.parse_args()
    seed, proof = options.producer_payload.resolve(), options.manifest.resolve()
    unittest.main(argv=[sys.argv[0]])
