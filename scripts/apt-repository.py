#!/usr/bin/env python3
"""Prepare a signed static APT tree. Does not upload or publish it."""
import argparse
from datetime import timedelta
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
import re
import shutil
import subprocess

def check_package(package, suite):
    # Read the control fields even if a file was renamed to look stable.
    def field(name):
        return subprocess.check_output(["dpkg-deb", "--field", package.resolve(), name], text=True).strip()

    number = r"(?:0|[1-9][0-9]*)"
    upstream = rf"{number}[.]{number}[.]{number}"
    if suite == "rc":
        upstream = r"2[.]0[.]0~rc[.][1-9][0-9]*"
    if (field("Package") != "mognitio" or field("Architecture") != "amd64"
            or not re.fullmatch(upstream + r"-[1-9][0-9]*", field("Version"))):
        raise ValueError(f"Unexpected package for the {suite} suite: {package.name}")


def run(args):
    if args.output.exists():
        raise ValueError("Use a new output directory for each repository staging tree")
    if len({p.name for p in args.packages}) != len(args.packages):
        raise ValueError("Duplicate package file name")
    for package in args.packages:
        check_package(package, args.suite)
    pool = args.output / "pool/main/m/mognitio"
    pool.mkdir(parents=True)
    for package in args.packages:
        shutil.copy2(package, pool / package.name)
    distribution = Path("dists") / args.suite
    binary = args.output / distribution / "main/binary-amd64"
    binary.mkdir(parents=True)
    index = subprocess.check_output(["dpkg-scanpackages", "--multiversion", "pool"], cwd=args.output)
    binary.joinpath("Packages").write_bytes(index)
    release = subprocess.check_output(["apt-ftparchive",
        "-o", "APT::FTPArchive::Release::Origin=ProjectCuriositas",
        "-o", "APT::FTPArchive::Release::Label=Mognitio",
        "-o", f"APT::FTPArchive::Release::Suite={args.suite}",
        "-o", f"APT::FTPArchive::Release::Codename={args.suite}",
        "-o", "APT::FTPArchive::Release::Architectures=amd64",
        "-o", "APT::FTPArchive::Release::Components=main",
        "release", distribution], cwd=args.output)
    path = args.output / distribution / "Release"
    date, = (line[6:] for line in release.splitlines() if line.startswith(b"Date: "))
    expires = parsedate_to_datetime(date.decode("ascii")) + timedelta(days=14)
    path.write_bytes(b"Valid-Until: " + format_datetime(expires, usegmt=True).encode("ascii") + b"\n" + release)
    for mode, target in [("--clearsign", "InRelease"), ("--detach-sign", "Release.gpg")]:
        subprocess.run(["gpg", "--batch", "--local-user", args.signing_key, "--output",
                        str(path.with_name(target)), mode, str(path)], check=True)
    print("Signed staging tree prepared. Verify the complete tree before publication.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--signing-key", required=True)
    parser.add_argument("--suite", choices=("stable", "rc"), default="stable")
    parser.add_argument("packages", nargs="+", type=Path)
    run(parser.parse_args())
