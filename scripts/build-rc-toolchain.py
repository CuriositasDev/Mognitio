#!/usr/bin/env python3
"""Build the first 2.0 release candidate from the verified native beta."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--beta-payload", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.beta_payload.resolve(), args.graph.resolve(), args.output.resolve(), "rc", isolate=True)
