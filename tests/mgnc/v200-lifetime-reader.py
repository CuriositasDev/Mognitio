#!/usr/bin/env python3
"""Check both lifetime layouts, malformed edges, and live native integers."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

OBSERVER = Path(__file__).with_name('v170-lifetime-observe.py')
spec = importlib.util.spec_from_file_location('lifetime', OBSERVER)
lifetime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifetime)

# No collector code is involved in this independent, byte-addressed oracle.
def sample(typed=True, changes=()):
    memory = bytearray(16384)
    ctx, table, arena = 256, 512, 4096
    base, stack, frame, rbp = 1600, 1920, 2048, 3400
    start = arena + 1024
    fixed, variant, buffer, leaf, tail = (start + x for x in (0, 48, 88, 152, 208))

    def put(at, *values):
        struct.pack_into('<' + 'Q' * len(values), memory, at, *values)

    put(ctx, frame, arena, 0, 4096, 4)
    put(ctx + 96, table, 4, 0, 0, base, 2, 1800)
    put(table, 640, 768, 896, 1024)
    put(640, *( (4, 40, 0, 0, 0) if typed else (3, 0, 0, 0, 0) ))
    put(768, 0, 48, 3, 0, 0, 24, 32 + typed, 40 + typed)
    put(896, 1, 40, 0, 1, 0, 1152)
    put(1152, 1, 32)
    put(1024, 2, 0, 0, 0, 2 if typed else 1)
    put(arena, 0, 4096, start, tail + 32)
    put(fixed, 48, 1, 1, variant, 7 if typed else leaf, 0)
    put(variant, 40, 1, 2, 0, buffer)
    # The last pointer is outside the initialized prefix. It must not be read.
    put(buffer, 64, 1, 3, 2, 3, leaf, 9 if typed else 0, tail)
    put(leaf, 56, 1, 0, 2**64 - 1 if typed else 24, 3, tail, 7)
    put(tail, 32, 0, 0, 0)
    flag = 1 << 32 if typed else 0
    put(base, fixed, 3 if typed else 0)
    put(1800, flag | 2, 3, 2)
    put(frame, 0, rbp, stack)
    put(stack, flag | 66, 0, 3, 0, 3)
    put(rbp - 72 - 64 * 8, leaf)
    put(rbp - 72 - 65 * 8, 2**64 - 1 if typed else 0)
    for address, value in changes:
        put(address, value)
    return lifetime.snapshot(ctx, lambda p, n: memory[p:p+n], lambda p: False, 4, os.getpid())


def check_reader():
    for typed in (False, True):
        observed = sample(typed)
        assert observed['typed'] is typed
        assert observed['decoded_immediates'] == (4 if typed else 0)
        assert observed['reachable_bytes'] == 208
        assert observed['reachable_objects'] == 4
        assert observed['roots'] == [5120, 5272]
        assert observed['nodes']['5272']['refs'] == []
        assert observed['nodes']['5208']['refs'] == [5272]
    # Wrong header, mask, alignment, bounds, sign, count, kind or object base.
    failures = [
        (True, 640, 5), (True, 648, 32), (True, 1024 + 32, 3),
        (True, 1800, (1 << 32) | 3), (True, 1920, (2 << 32) | 66),
        (True, 1920 + 32, 0), (True, 768 + 40, 26), (True, 768 + 40, 48),
        (True, 5120 + 24, 1), (True, 5208 + 24, 4), (True, 5208 + 40, 5120),
        (True, 5272 + 24, 0), (True, 5272 + 32, 0), (True, 5272 + 32, 5),
        (True, 1600, 5128), (True, 1608, 5120), (False, 1608, 5),
        (False, 1920, (1 << 32) | 66), (False, 768 + 40, 25),
    ]
    for typed, address, value in failures:
        try:
            sample(typed, [(address, value)])
        except AssertionError:
            continue
        raise AssertionError(('bad observation admitted', typed, address, value))
    print('LIFETIME_READER_OK layouts=2 rejected=' + str(len(failures)))


SOURCE = r'''namespace App;
use Std\Io\{writeStdout};
type Mixed=product{big:Int;small:Int;};
let large:Int=340282366920938463463374607431768211457;
let main:Function(List<String>):Int=function(args:List<String>):Int{
 let value:Mixed=Mixed{big:0-large,small:7};
 let kept:List<Int>=List<Int>[value->big,7,large+42];
 var index:Int=0;
 loop while(index<4){
  discard writeStdout("checkpoint\n");
  assert value->big+large==0;assert value->small==7;
  branch on kept->at(2){Result<Int,IndexError>::Ok(item:Int)=>{assert item-large==42;},Result<Int,IndexError>::Err(error:IndexError)=>{assert false;}};
  index=index+1;
 };0
};
'''


def check_native(compiler, root):
    root.mkdir(parents=True, exist_ok=False)
    source, binary = root / 'mixed.mgn', root / 'program'
    source.write_text(SOURCE)
    subprocess.run([compiler, 'build', source, '-o', binary], check=True, timeout=240)
    for mode in ('normal', 'stress'):
        report = root / (mode + '.json')
        cmd = [sys.executable, '-IB', OBSERVER, '--report', report]
        if mode == 'stress':
            cmd += ['--stress']
        result = subprocess.run(cmd + ['--', binary], capture_output=True, timeout=90)
        assert (result.returncode, result.stdout, result.stderr) == (0, b'checkpoint\n' * 4, b''), result
        raw = json.loads(report.read_bytes())
        assert raw['error'] is None and raw['armed'] == (mode == 'stress')
        assert len(raw['snapshots']) == 4
        for item in raw['snapshots']:
            leaves = [b for b in item['nodes'].values() if b['descriptor'] == 0]
            assert item['typed'] and item['decoded_immediates'] > 0
            assert len(leaves) >= 3 and all(not b['refs'] and b['bytes'] >= 48 for b in leaves)
    print('LIFETIME_NATIVE_OK checkpoints=8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    check_reader()
    check_native(args.compiler.resolve(), args.output.resolve())
