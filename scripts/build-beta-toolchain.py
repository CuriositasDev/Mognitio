#!/usr/bin/env python3
"""Bootstrap the native beta from a pinned alpha payload and check the B/C fixed point."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--alpha-payload", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--development", action="store_true", help="Allow dirty sources with a development identity")
    parser.add_argument("--isolate", action="store_true", help="Run each generation in its own bubblewrap sandbox")
    args = parser.parse_args()
    build(args.alpha_payload.resolve(), args.graph.resolve(), args.output.resolve(),
          "beta-development" if args.development else "beta", args.isolate)
