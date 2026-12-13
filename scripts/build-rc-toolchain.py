#!/usr/bin/env python3
"""Build RC.2 from the pinned RC.1, or verify two independent RC.2 chains."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.selfhost.prerelease import build, verify_rc_chains


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rc1-payload", type=Path)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare-graph", type=Path)
    parser.add_argument("--compare-payload", type=Path)
    args = parser.parse_args()
    if args.compare_graph is not None or args.compare_payload is not None:
        if args.compare_graph is None or args.compare_payload is None or args.rc1_payload is not None:
            parser.error("Comparison requires both comparison paths and no producer")
        verify_rc_chains(args.graph.resolve(), args.output.resolve(),
                         args.compare_graph.resolve(), args.compare_payload.resolve())
    elif args.rc1_payload is None:
        parser.error("--rc1-payload is required for generation")
    else:
        build(args.rc1_payload.resolve(), args.graph.resolve(), args.output.resolve(), "rc", isolate=True)
