#!/usr/bin/env python3
"""Generate one isolated 2.0.1 series from the signed formal 2.0.0 payload."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", required=True, choices=("E1", "E2"))
    for name in ("producer-payload", "manifest", "graph", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    build(args.producer_payload.resolve(), args.graph.resolve(), args.output.resolve(), "release",
          isolate=True, series=args.series, verification=args.manifest.resolve())
