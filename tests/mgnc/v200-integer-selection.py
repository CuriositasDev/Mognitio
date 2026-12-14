#!/usr/bin/env python3
"""Run the full machine verifier on valid IR with forged integer selection."""
import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mgn-integer-selection-') as temporary:
        project = Path(temporary) / 'compiler'
        shutil.copytree(ROOT / 'compiler/mgnc', project)
        shutil.copyfile(ROOT / 'tests/mgnc/harnesses/v200-integer-selection.mgn',
                        project / 'src/mgnc.mgn')
        image = Path(temporary) / 'probe'
        subprocess.run([args.seed.resolve(), 'build', project / 'mognitio.toml',
                        '-o', image], check=True, timeout=2400)
        result = subprocess.run([image], capture_output=True, timeout=180)
        expected = b'INTEGER_SELECTION_OK rejected=9\n'
        if (result.returncode, result.stdout, result.stderr) != (0, expected, b''):
            raise RuntimeError((result.returncode, result.stdout, result.stderr))
        print(result.stdout.decode(), end='')


if __name__ == '__main__':
    main()
