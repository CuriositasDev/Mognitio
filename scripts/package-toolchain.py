#!/usr/bin/env python3
"""Produce a Debian package and offline bundle from the identical payload."""
import argparse
import gzip
import hashlib
import importlib.util
import json
import os
import re
import runpy
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_frozen_file(path, row, *, checkout=False):
    """Check input attributes before copying and after distribution extraction."""
    attributes = path.lstat()
    mode = stat.S_IMODE(attributes.st_mode)
    if checkout:
        # freeze.py records Git's executable bit, independent of checkout umask.
        mode = 0o755 if mode & 0o111 else 0o644
    if (not stat.S_ISREG(attributes.st_mode) or mode != row["mode"]
            or attributes.st_size != row["bytes"] or sha(path) != row["sha256"]):
        raise ValueError("Distribution input differs from its frozen source: " + row["path"])


def verify_installers(directory, sources):
    for name in ("install.py", "install.sh"):
        verify_frozen_file(directory / name, sources["packaging/" + name])


def normalize_permissions(root):
    """Export readable data and traversable directories, independent of umask."""
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            raise ValueError("Distribution links are forbidden")
        if path.is_dir():
            path.chmod(0o755)
        elif path.is_file():
            path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        else:
            raise ValueError("Unsupported distribution member")


def write_bundle(bundle, target):
    # Suppress the output path, host owner and timestamps at both archive layers.
    def metadata(member):
        member.uid = member.gid = 0
        member.uname = member.gname = "root"
        member.mtime = 0
        return member

    with target.open("wb") as stream:
        with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0, compresslevel=9) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                archive.add(bundle, arcname="mognitio", filter=metadata)


def verified_member(member, destination):
    """Check the original mode before tarfile can discard or mask it."""
    safe = tarfile.data_filter(member, destination)
    if member.isdir() and member.mode == 0o755:
        # The data filter clears directory modes. Restore the validated
        # mode so the verification tree is independent of the caller's umask.
        return safe.replace(mode=member.mode)
    if member.isreg() and member.mode in (0o644, 0o755):
        return safe
    raise ValueError("Unexpected distribution member or permissions: " + member.name)


def write_deb(staging, target):
    # Use the same cutoff for control files, data members and the outer ar header.
    subprocess.run(["dpkg-deb", "--root-owner-group", "--threads-max=1", "-Zxz", "-z6",
                    "--build", str(staging), str(target)],
                   env={**os.environ, "SOURCE_DATE_EPOCH": "0"}, check=True)


def run(args):
    payload = args.payload.resolve()
    identity = json.loads((payload / "identity.json").read_bytes())
    schema = identity.get("schema")
    if schema == 2:
        sys.path.insert(0, str(ROOT))
        from tools.selfhost.payload import payload_identity
        identity = payload_identity(payload)
        sources = {r["path"]: r for r in json.loads((payload / "inventory.json").read_bytes())}
        for member in ("packaging/install.py", "packaging/install.sh", "scripts/package-toolchain.py"):
            verify_frozen_file(ROOT / member, sources[member], checkout=True)
        dependencies = "libc6 (>= 2.38), libstdc++6, python3 (>= 3.12), util-linux"
    elif schema == 1:
        version = identity["inputs"]["baseVersion"]
        if identity["version"] != version or tuple(map(int, version.split("."))) >= (1, 9, 0):
            raise ValueError("Legacy release packaging requires an upstream version before 1.9")
        spec = importlib.util.spec_from_file_location("legacy_payload", ROOT / "tools/lsp/payload.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        identity = module.payload_identity(payload)
        dependencies = "libc6 (>= 2.34), libzstd1, python3 (>= 3.12), util-linux"
    else:
        raise ValueError("Unsupported payload format")
    version = identity["version"]
    release = version in ("2.0.0", "2.0.1", "2.1.0")
    if release and version != (ROOT / "VERSION").read_text().strip():
        raise ValueError("Payload version differs from the frozen VERSION")
    graphs = tuple(getattr(args, key, None) for key in
                   ("release_graph", "release_compare_graph", "release_compare_payload"))
    rc_paths = (args.rc_graph, args.rc_compare_graph, args.rc_compare_payload)
    if release:
        if (schema != 2 or identity["inputs"]["mode"] != "release"
                or any(rc_paths) or not all(graphs)):
            raise ValueError("Formal releases require both release graphs and their selected payloads")
        from tools.selfhost.prerelease import verify_release_chains
        frozen = verify_release_chains(graphs[0].resolve(), payload, graphs[1].resolve(), graphs[2].resolve())
        if frozen["inputs"] != identity["inputs"]:
            raise ValueError("Release input identity mismatch")
        checker = "scripts/verify-release-notices.py"
        verify_frozen_file(ROOT / checker, sources[checker], checkout=True)
        notices = runpy.run_path(str(ROOT / checker))
        notices["verify_payload"](ROOT, payload)
        deb_version = version
        if args.output.exists() and any(args.output.iterdir()):
            raise ValueError("Use an empty output directory for a new release")
    elif any(graphs) or (any(rc_paths) and not all(rc_paths)):
        raise ValueError("Incompatible generation arguments")
    elif args.rc_graph is not None:
        if schema != 2 or not re.fullmatch(r"2[.]0[.]0-rc[.][1-9][0-9]*", version):
            raise ValueError("RC staging requires a native 2.0 release candidate")
        from tools.selfhost.prerelease import verify_rc_chains
        if args.rc_compare_graph is None or args.rc_compare_payload is None:
            raise ValueError("RC staging requires two independent verified chains")
        verify_rc_chains(args.rc_graph.resolve(), payload,
                         args.rc_compare_graph.resolve(), args.rc_compare_payload.resolve())
        deb_version = version.replace("-rc.", "~rc.")
    else:
        if identity["inputs"]["mode"] != "release" or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
            raise ValueError("Distribution packages require an explicit release-mode build")
        deb_version = version
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mognitio-package-") as directory:
        staging = Path(directory)
        bundle = staging / "mognitio"
        bundle.mkdir()
        shutil.copytree(payload, bundle / "payload")
        for name in ("install.py", "install.sh"):
            shutil.copy2(ROOT / "packaging" / name, bundle / name)
        normalize_permissions(bundle)
        if schema == 2:
            verify_installers(bundle, sources)
        bundle_file = args.output / ("mognitio-" + version + "-linux-amd64.tar.gz")
        write_bundle(bundle, bundle_file)
        deb = staging / "deb"
        control = deb / "DEBIAN"
        control.mkdir(parents=True)
        installed = deb / "usr/lib/mognitio" / identity["build"]
        shutil.copytree(payload, installed)
        binary = deb / "usr/bin"
        binary.mkdir()
        for name in ("mgn", "mognitio-lsp"):
            wrapper = binary / name
            wrapper.write_text("#!/bin/sh\nexec /usr/lib/mognitio/" + identity["build"] +
                               "/bin/" + name + ' "$@"\n')
            wrapper.chmod(0o755)
        control.joinpath("control").write_text(
            "Package: mognitio\nVersion: " + deb_version + "-1\nArchitecture: amd64\n"
            "Maintainer: ProjectCuriositas\nSection: devel\nPriority: optional\n"
            f"Depends: {dependencies}\n"
            "Description: Mognitio compiler and language server\n"
            " A fixed compiler, frontend, standard library, and stdio language server.\n")
        if release:
            copyright_file = deb / "usr/share/doc/mognitio/copyright"
            copyright_file.parent.mkdir(parents=True)
            copyright_file.write_bytes(
                b"Upstream: CuriositasDev\nSource: https://github.com/CuriositasDev/Mognitio\n\n"
                + b"\n".join((installed / name).read_bytes() for name in notices["NOTICES"]))
        normalize_permissions(deb)
        deb_file = args.output / ("mognitio_" + deb_version + "-1_amd64.deb")
        write_deb(deb, deb_file)
        if release or args.rc_graph is not None:
            from tools.selfhost.prerelease import payload_tree
            expected = payload_tree(payload)
            unpacked_bundle = staging / "unpacked-bundle"
            unpacked_bundle.mkdir()
            with tarfile.open(bundle_file, "r:gz") as archive:
                archive.extractall(unpacked_bundle, filter=verified_member)
            verify_installers(unpacked_bundle / "mognitio", sources)
            unpacked_deb = staging / "unpacked-deb"
            subprocess.run(["dpkg-deb", "--extract", deb_file, unpacked_deb], check=True)
            for extracted in (unpacked_bundle / "mognitio/payload",
                              unpacked_deb / "usr/lib/mognitio" / identity["build"]):
                if payload_tree(extracted) != expected or payload_identity(extracted) != identity:
                    raise ValueError("Packaged content differs from selected C")
                if release:
                    notices["verify_payload"](ROOT, extracted)
            if release:
                notices["verify_payload"](ROOT, unpacked_deb / "usr/lib/mognitio" / identity["build"],
                                          unpacked_deb / "usr/share/doc/mognitio/copyright")
                # Check the route-specific files and permissions as well.
                if payload_tree(unpacked_bundle / "mognitio") != payload_tree(bundle):
                    raise ValueError("Offline installer or payload changed during packaging")
                data = {path: item for path, item in payload_tree(deb).items()
                        if path.split("/")[0] != "DEBIAN"}
                if payload_tree(unpacked_deb) != data:
                    raise ValueError("Debian wrapper, documentation or payload mismatch")
                for field, value in (("Package", "mognitio"), ("Version", version + "-1"),
                                     ("Architecture", "amd64"), ("Depends", dependencies)):
                    actual = subprocess.check_output(["dpkg-deb", "-f", deb_file, field], text=True).strip()
                    if actual != value:
                        raise ValueError("Debian control field mismatch: " + field)
                for previous in (("1.9.0-1", "2.0.0-1", "2.0.1-1") if version == "2.1.0"
                                 else ("1.9.0-1", "2.0.0-1") if version == "2.0.1"
                                 else ("1.9.0-1", "2.0.0~rc.2-1")):
                    subprocess.run(["dpkg", "--compare-versions", previous, "lt", deb_version + "-1"], check=True)
        manifest = {"schema": 1, "identity": identity,
                    "artifacts": [{"filename": p.name, "size": p.stat().st_size, "sha256": sha(p)}
                                  for p in (bundle_file, deb_file)]}
        args.output.joinpath("manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    print("Artifacts created; signing, external verification, and publication are separate.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("payload", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rc-graph", type=Path, help="Stage only the matching isolated RC build")
    parser.add_argument("--rc-compare-graph", type=Path, help="Second independent RC generation graph")
    parser.add_argument("--rc-compare-payload", type=Path, help="Second independent verified C payload")
    parser.add_argument("--release-graph", type=Path, help="First isolated release generation graph")
    parser.add_argument("--release-compare-graph", type=Path, help="Independent second release graph")
    parser.add_argument("--release-compare-payload", type=Path, help="Selected second C payload")
    run(parser.parse_args())
