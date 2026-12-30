#!/usr/bin/env python3
"""Exercise local dependencies through the native CLI and standalone artifacts."""
import argparse
import hashlib
import json
import os
import runpy
from pathlib import Path
import subprocess
import tempfile
import unittest

PROJECT = '[project]\nname="app"\nroot_namespace="Demo"\n'
MAIN = "let main:Function(List<String>):Int=function(args:List<String>):Int{19};\n"
PASS = "@test let later:Function():Unit=function():Unit{assert true;};\n"


def pin(owner, namespace, files, version="1.0.0"):
    lines = [f"[dependencies.{owner}]", f'version="{version}"',
             "root_namespace=" + json.dumps(namespace), f"[dependencies.{owner}.files]"]
    for name, data in files.items():
        lines.append(f'{json.dumps(name, ensure_ascii=False)}="{hashlib.sha256(data).hexdigest()}"')
    return "\n".join(lines) + "\n"


class Dependencies(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.config = self.root / "mognitio.toml"
        self.src = self.root / "src"
        self.lib = self.src / "Deps/lib"
        self.lib.mkdir(parents=True)
        self.app = self.src / "app.mgn"
        self.app.write_text("namespace Demo;\n" + MAIN)
        self.config.write_text(PROJECT)

    def library(self, text, filename="value.mgn", version="1.0.0"):
        data = text.encode() if isinstance(text, str) else text
        target = self.lib / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.config.write_text(PROJECT + pin("lib", "Lib", {filename: data}, version))
        return target

    def invoke(self, verb="run", status=19, *details):
        cmd = [CLI, verb, self.config]
        if verb == "build":
            cmd.extend(["-o", "product"])
        p = subprocess.run(cmd, cwd=self.root, timeout=60, capture_output=True)
        self.assertEqual(p.returncode, status, (cmd, p.stdout, p.stderr))
        if verb != "test" or status in (1, 2):
            self.assertEqual(p.stdout, b"")
        for detail in details:
            self.assertIn(detail.encode(), p.stderr, p.stderr)
        if status in (0, 19) and not details:
            self.assertEqual(p.stderr, b"")
        return p

    def test_contract_sites(self):
        # Exercise the same packaging and dispatch operations in both modes.
        fixtures = runpy.run_path(str(Path(__file__).with_name("v170-contract-native.py")))["fixtures"]
        self.config.write_text(PROJECT.replace("Demo", "App"))
        for name, (sources, status) in fixtures().items():
            with self.subTest(name=name):
                for relative, text in sources.items():
                    target = self.root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text)
                with self.app.open("a") as app:
                    app.write("\n@test let verifyContract:Function():Unit=function():Unit{"
                              f"assert main(List<String>[])=={status};" + "};\n")
                self.invoke("run", status)
                self.assertIn(b"tests: total=1 passed=1", self.invoke("test", 0).stdout)
                for relative in sources:
                    (self.root / relative).unlink()

    def test_mixed_keys(self):
        self.config.write_text('"project".name="app"\nproject.root_namespace="Demo"\n')
        self.invoke()
        self.library("namespace Lib;\npublic let n:Int=1;\n")
        self.config.write_text(self.config.read_text().replace("dependencies.", "'dependencies'."))
        self.invoke()

    def test_duplicate_public_location(self):
        self.library("namespace Lib;\npublic let x:Int=1;\npublic let x:Int=2;\n")
        self.invoke("run", 1, "src/Deps/lib/value.mgn:3:12", "src/Deps/lib/value.mgn:2:12",
                    "Previous declaration")
        self.library("namespace Lib;\nlet x:Int=1;\npublic let x:Int=2;\n")
        p = self.invoke("run", 1, "duplicate declaration name")
        self.assertNotIn(b"Previous declaration", p.stderr)

    def test_root_ownership(self):
        dep = pin("project", "Demo", {"value.mgn": b""})
        for config, owners in ((PROJECT + dep, "dependency project and application"),
                               (dep + PROJECT, "application and dependency project")):
            self.config.write_text(config)
            self.invoke("run", 2, owners, "earlier root namespace")

    def test_legacy_layout(self):
        (self.lib / "mognitio.toml").write_text("invalid")
        (self.lib / "probe.mgn").write_text("namespace Demo\\Deps\\lib;\n" + PASS)
        self.assertIn(b"tests: total=1 passed=1", self.invoke("test", 0).stdout)

    def test_byte_boundaries(self):
        for n in (0, 55, 56, 63, 64, 65):
            # Empty source and whitespace pass the pin and reach syntax analysis.
            self.library(b" " * n)
            self.invoke("test", 1, "src/Deps/lib/value.mgn")
        for s in ("a" * 45 + "😀", "é", "e\u0301", "🦉", "\ufeff", "\U0010ffff"):
            self.library("namespace Lib; //" + s + "\r\n")
            self.invoke()

    def test_membership_and_precedence(self):
        data = b"namespace Lib;\n"
        path = self.library(data, "CoreName.mgn")
        path.unlink()
        self.invoke("run", 2, "manifest", "missing", "CoreName.mgn")
        path.write_bytes(data)
        path.rename(self.lib / "new.mgn")
        self.invoke("test", 2, "missing", "CoreName.mgn", "unlisted", "new.mgn")
        (self.lib / "new.mgn").rename(path)
        for unexpected in ("Deps/direct.mgn", "Deps/other/x.mgn", "Deps/lib/.mgn"):
            extra = self.src / unexpected
            extra.parent.mkdir(exist_ok=True)
            extra.write_bytes(b"")
            self.invoke("run", 2, "manifest", "unlisted", unexpected)
            extra.unlink()
        product = self.root / "product"
        product.write_bytes(b"old")
        for replacement in (data.replace(b"\n", b"\r\n"), data + b"//", b"invalid"):
            path.write_bytes(replacement)
            self.invoke("build", 2, "manifest", "SHA-256", "lib", "1.0.0", "CoreName.mgn")
            self.assertEqual(product.read_bytes(), b"old")
        path.write_bytes(b"\xff")
        self.invoke("test", 1, "source", "CoreName.mgn")
        os.link(path, self.src / "copy.mgn")
        self.invoke("test", 2, "io", "CoreName.mgn", "copy.mgn")
        (self.src / "copy.mgn").unlink()
        path.write_bytes(data)
        extra = self.lib / "README"
        extra.symlink_to("missing")
        self.invoke("test", 2, "symlink")
        extra.unlink()
        fifo = self.lib / "fifo.mgn"
        os.mkfifo(fifo)
        self.invoke("test", 2, "regular")
        fifo.unlink()
        self.invoke()

    def test_filenames(self):
        for name in (".mgn", "é.mgn", "e\u0301.mgn", "あ.mgn"):
            path = self.library("namespace Lib;", name)
            self.invoke()
            path.unlink()
        self.library("namespace Lib;")
        (self.src / "DepsExtra").mkdir()
        (self.src / "DepsExtra/other.mgn").write_text("namespace Demo\\DepsExtra;")
        (self.lib / "ignored.MGN").write_bytes(b"\xff")
        self.invoke()

    def test_import_direction_and_unused_files(self):
        self.app.write_text("namespace Demo;\npublic let value:Int=3;\n" + MAIN)
        self.library("namespace Lib;\nuse Demo\\{value};")
        self.invoke("run", 1, "semantic", "lib", "application")
        self.library("namespace Lib;\nuse Other\\{value};")
        other = b"namespace Other;\npublic let value:Int=1;"
        (self.src / "Deps/other").mkdir()
        (self.src / "Deps/other/value.mgn").write_bytes(other)
        self.config.write_text(self.config.read_text() + pin("other", "Other", {"value.mgn": other}))
        self.invoke("test", 1, "semantic", "lib", "other")
        (self.src / "Deps/other/value.mgn").unlink()
        self.library("namespace Wrong;", "Nested/wrong.mgn")
        (self.lib / "value.mgn").unlink()
        self.invoke("run", 1, "semantic", "Lib")
        self.library("namespace Lib\\Nested;\n@test let invalid:Int=1;", "Nested/wrong.mgn")
        self.invoke("run", 1, "Nested/wrong.mgn")

    def test_update_and_restore(self):
        self.app.write_text("namespace Demo;\nuse Lib\\{revision};\n" + MAIN.replace("19", "revision"))
        first = "namespace Lib;\npublic let revision:Int=19;\n"
        path = self.library(first)
        self.invoke("build", 0)
        product = self.root / "product"
        original = product.read_bytes()
        second = first.replace("19", "20")
        path.write_text(second)
        self.invoke("build", 2, "SHA-256")
        self.assertEqual(product.read_bytes(), original)
        self.library(second, version="1.0.1")
        self.invoke("run", 20)
        self.config.write_text(PROJECT + pin("lib", "Lib", {"value.mgn": first.encode()}))
        self.invoke("run", 2, "SHA-256")
        path.write_text(first)
        self.invoke("build", 0)
        self.assertEqual(product.read_bytes(), original)
        path.unlink()
        self.assertEqual(subprocess.run([product], timeout=5).returncode, 19)

    def test_pooled_integer_reference(self):
        self.library("namespace Lib;\npublic let value:Int=18446744073709551616;\n")
        self.app.write_text("namespace Demo;\nuse Lib\\{value};\n" + MAIN +
                            "@test let wide:Function():Unit=function():Unit{assert value==18446744073709551616;};\n")
        self.invoke()
        self.invoke("build", 0)
        self.assertIn(b"tests: total=1 passed=1", self.invoke("test", 0).stdout)

    def test_explicit_public_test(self):
        probe = ("namespace Lib;\n@test\npublic let probe:Function():Unit=function():Unit{\n"
                 "    assert true;\n};\n")
        self.library(probe)
        app = "namespace Demo;\nuse Lib\\{probe};\n" + MAIN.replace("{19}", "{probe();19}")
        self.app.write_text(app)
        self.invoke()
        self.assertIn(b"tests: total=0", self.invoke("test", 0).stdout)
        self.app.write_text(app + "@test let localProbe:Function():Unit=probe;\n")
        self.assertIn(b"tests: total=1 passed=1", self.invoke("test", 0).stdout)
        self.library(probe.replace("true", "false"))
        self.invoke("run", 5, "src/Deps/lib/value.mgn:4:5")
        result = self.invoke("test", 5, "localProbe", "stage=body", "src/Deps/lib/value.mgn:4:5")
        self.assertNotIn(b"::probe", result.stdout)

    def test_operation_and_terminal_sites(self):
        (self.src / "z.mgn").write_text("namespace Demo;\n" + PASS)
        self.app.write_text("namespace Demo;\nuse Lib\\{check};\n"
                            "@test let local:Function():Unit=function():Unit{check(0);};\n")
        header = "namespace Lib;\npublic let check:Function(Int):Unit=function(d:Int):Unit{\n"
        self.library(header + "    assert 1 / d == 1;\n};\n")
        p = self.invoke("test", 4, "kind=division-by-zero", "stage=body", "src/Deps/lib/value.mgn:3:")
        self.assertIn(b"tests: total=2 passed=1 failed=0 errors=1", p.stdout)
        self.app.write_text(self.app.read_text().replace("check(0)", "check(2)"))
        self.invoke("test", 5, "kind=assertion", "src/Deps/lib/value.mgn:3:5")
        self.app.write_text(self.app.read_text().replace("check(2)", "check(1)"))
        self.assertIn(b"tests: total=2 passed=2", self.invoke("test", 0).stdout)
        self.library(header + '    branch when{d==0=>panic{"same"},else=>unit};\n    panic{"same"}\n};\n')
        self.invoke("test", 4, "kind=panic", "stage=body", "src/Deps/lib/value.mgn:4:5")
        self.library(header.replace("public let", "let zero:Int=0;\nlet init:Int=1 / zero;\npublic let") +
                     "    assert true;\n};\n")
        p = self.invoke("test", 4, "kind=division-by-zero", "stage=initialization", "src/Deps/lib/value.mgn:3:")
        self.assertIn(b"tests: total=2 passed=1 failed=0 errors=1", p.stdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cli", type=Path, required=True)
    args = parser.parse_args()
    CLI = args.cli.resolve()
    unittest.main(argv=[__file__], verbosity=2)
