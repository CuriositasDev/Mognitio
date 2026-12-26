#!/usr/bin/env python3
"""Execute actual seed-compiled integer emitter bytes against Python integers.

The module fixture compiles the checked-in Mognitio emitter, serializes its
Machine records, applies native helper relocations and executes that byte stream.
Allocator callbacks provide leaf storage; product GC/failure tests are separate.
No C compiler, assembler, or external bigint library is used by this test.
"""
import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import random
import re
import shutil
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PROBE = r'''namespace Mgnc;
use Mgnc\Data\{empty,number};
use Mgnc\Machine\{Code,Record,flush};
use Mgnc\WholeInteger\{emit};
use Std\Io\{writeStdout};
let main:Function(List<String>):Int=function(args:List<String>):Int{
 let code:Code=flush(emit(Code{records:empty<Record>(),nextLabel:256,pending:List<Int>[]}));
 loop over(code->records->pages->append(code->records->tail) as page:List<Record>){loop over(page as record:Record){
  var line:String=number(record->kind)+" "+number(record->value)+" "+number(record->target);
  loop over(record->bytes as byte:Int){line=line+" "+number(byte);};discard writeStdout(line+"\n");
 };};0
};
'''


class Emitted:
    """Native helper execution with a private, ABI-sized runtime context.

    Optional syscall probes replace only fixed syscall sequences with calls to
    observing stubs. The ordinary arithmetic corpus also runs without probes.
    """
    def __init__(self, records, observe=False):
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
        self.libc.calloc.restype = ctypes.c_void_p
        self.libc.free.argtypes = [ctypes.c_void_p]
        self.libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_long]
        self.libc.mmap.restype = ctypes.c_void_p
        self.libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        self.libc.munmap.restype = ctypes.c_int
        self.context = (ctypes.c_uint64 * 34)()
        self.allocations = {}
        self.maps = {}
        self.events = []
        self.generation = 0
        self.callback_error = None
        self.on_allocate = None
        self.allocation_failure = False
        self.failure_snapshot = None
        self.map_failure = False
        self.unmap_failure = 0
        self.unmap_skip = 0
        self.failure_pipe = None
        allocator = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_uint64,
                                     ctypes.c_uint64, ctypes.c_void_p)
        self.allocate = allocator(self._allocate)
        self.failures = {target: ctypes.CFUNCTYPE(None)(
            lambda target=target: self._failure(target)) for target in (1, 2, 5)}
        mapper = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_uint64, ctypes.c_void_p)
        unmapper = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_uint64,
                                    ctypes.c_uint64, ctypes.c_void_p)
        self.map_callback = mapper(self._map)
        self.unmap_callback = unmapper(self._unmap)
        data = bytearray()
        labels, relocations = {}, []
        for line in records.decode().splitlines():
            kind, value, target, *octets = map(int, line.split())
            data.extend(octets)
            if kind == 1:
                assert target not in labels
                labels[target] = len(data)
            elif kind == 2:
                relocations.append((len(data), target))
                data.extend(b'\0'*4)
            else:
                assert kind == 0
        # Find the existing cleanup path through its allocation-failure edge.
        resource_paths = [offset-6 for offset, target in relocations
                          if target == 1 and data[offset-1] == 0xe9
                          and data[offset-6] == 0xe8]
        ready = bytes(data).find(b'\x48\x89\x45\x98\x49\x89\xc4\x48\x89\xc7')
        assert len(resource_paths) == 1 and ready >= 0
        self.force_offset = ready+4
        self.force_bytes = b'\xe9'+struct.pack('<i', resource_paths[0]-self.force_offset-5)+b'\x90'
        if observe:
            # Linux syscall preserves the argument registers. Probe stubs do too.
            patterns = [(b'\x45\x31\xc9\x0f\x05', self.map_callback, True),
                        (b'\xb8\x0b\x00\x00\x00\x0f\x05', self.unmap_callback, False)]
            original = bytes(data)
            for pattern, callback, mapping in patterns:
                sites = []
                start = 0
                while (start := original.find(pattern, start)) >= 0:
                    sites.append(start)
                    start += len(pattern)
                assert sites, ('missing syscall probe sequence', pattern.hex())
                stub = len(data)
                # Save syscall arguments and align independently of helper nesting.
                data.extend(b'\x57\x56\x52\x41\x50\x41\x51\x41\x52\x41\x54\x49\x89\xe4\x48\x83\xe4\xf0')
                data.extend(b'\x48\x89\xf7\x48\x89\xee' if mapping else b'\x48\x89\xea')
                address = ctypes.cast(callback, ctypes.c_void_p).value
                data.extend(b'\x48\xb8'+struct.pack('<Q', address)+b'\xff\xd0')
                data.extend(b'\x4c\x89\xe4\x41\x5c\x41\x5a\x41\x59\x41\x58\x5a\x5e\x5f\xc3')
                for site in sites:
                    data[site:site+len(pattern)] = b'\xe8'+struct.pack('<i', stub-site-5)+b'\x90'*(len(pattern)-5)
        # Near trampolines keep external rel32 targets in range of the image.
        for target, callback in [*self.failures.items(), (10, self.allocate)]:
            labels[target] = len(data)
            if target == 10:
                data.extend(b'\x48\x89\xea')  # RDX = construct frame for probes.
            address = ctypes.cast(callback, ctypes.c_void_p).value
            data.extend(b'\x49\xbb'+struct.pack('<Q', address))
            if target == 10:
                # Allocation arrives via call; tail-jump with its return address.
                data.extend(b'\x41\xff\xe3')
            else:
                # Failure edges jump from different stack depths. Establish a
                # SysV call frame for libffi and trap if the callback returns.
                data.extend(b'\x48\x83\xe4\xf0\x41\xff\xd3\x0f\x0b')
        wrappers = []
        context = struct.pack('<Q', ctypes.addressof(self.context))
        for target in range(200, 209):
            wrappers.append(len(data))
            data.extend(b'\x41\x57\x49\xbf'+context)
            data.extend(b'\x48\x89\xf8\x48\x89\xf1\xe8')
            relocations.append((len(data), target))
            data.extend(b'\0'*4+b'\x41\x5f\xc3')
        word_offset = len(data)
        data.extend(b'\x53\x41\x57\x48\x83\xec\x08\x49\xbf'+context)
        data.extend(b'\x48\x89\xf3\x48\x89\xf8\xe8')
        relocations.append((len(data), 209))
        data.extend(b'\0'*4)
        data.extend(b'\x48\x89\x03\x48\x89\x53\x08\x48\x89\x4b\x10')
        data.extend(b'\x48\x83\xc4\x08\x41\x5f\x5b\xc3')
        for offset, target in relocations:
            struct.pack_into('<i', data, offset, labels[target]-offset-4)
        self.size = len(data)
        self.memory = self.libc.mmap(None, self.size, 7, 0x22, -1, 0)
        assert self.memory not in (None, (1 << 64)-1)
        ctypes.memmove(self.memory, bytes(data), self.size)
        binary = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64)
        self.operations = [binary(self.memory+offset) for offset in wrappers[:7]]
        unary = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_uint64)
        self.signed = unary(self.memory+wrappers[7])
        self.unsigned = unary(self.memory+wrappers[8])
        self.word = ctypes.CFUNCTYPE(None, ctypes.c_uint64, ctypes.c_void_p)(self.memory+word_offset)

    def force_resource_failure(self):
        # Ownership and the base are established; run the real cleanup code.
        ctypes.memmove(self.memory+self.force_offset, self.force_bytes, len(self.force_bytes))

    def _allocate(self, size, descriptor, frame):
        if self.allocation_failure:
            self._failure(1)
        if self.on_allocate:
            try:
                self.on_allocate(frame)
            except BaseException as error:
                self.callback_error = error
        pointer = self.libc.calloc(1, size)
        assert pointer
        self.allocations[pointer] = size
        return pointer

    def _failure(self, target):
        if self.failure_pipe is not None:
            payload = {'target': target, 'events': self.events,
                       'state': list(self.context)[32:34],
                       'outer_unchanged': self.failure_snapshot is None or
                       frame_snapshot(self, self.failure_snapshot[0]) == self.failure_snapshot[1]}
            os.write(self.failure_pipe, json.dumps(payload).encode())
            os._exit(100+target)
        self.libc.abort()

    def _map(self, length, frame):
        if self.map_failure:
            self.events.append(['map-failed', length])
            return (-errno.ENOMEM) & ((1 << 64)-1)
        pointer = self.libc.mmap(None, length, 3, 0x22, -1, 0)
        if pointer == (1 << 64)-1:
            return (-ctypes.get_errno()) & ((1 << 64)-1)
        self.generation += 1
        self.maps[pointer] = (length, self.generation)
        self.events.append(['map', pointer, length, self.generation])
        return pointer

    def _unmap(self, pointer, length, frame):
        if self.unmap_skip:
            self.unmap_skip -= 1
        elif self.unmap_failure:
            self.events.append(['unmap-failed', pointer, length, self.unmap_failure])
            return (-self.unmap_failure) & ((1 << 64)-1)
        assert self.maps.get(pointer, (None,))[0] == length, (pointer, length, self.maps)
        generation = self.maps[pointer][1]
        assert self.libc.munmap(pointer, length) == 0
        del self.maps[pointer]
        self.events.append(['unmap', pointer, length, generation])
        return 0

    def decode(self, word, expected=None):
        if word & 1:
            return ctypes.c_int64(word).value >> 1
        # Never trust an emitted count before checking the actual allocation.
        assert word in self.allocations, ('unknown result allocation', word)
        size = self.allocations.pop(word)
        sign = ctypes.c_int64.from_address(word+24).value
        count = ctypes.c_uint64.from_address(word+32).value
        assert sign in (-1, 1) and 0 < count <= (size-40)//4
        assert size == 40+4*count, ('allocation size', size, count)
        if expected is not None:
            assert count == (abs(expected).bit_length()+29)//30
        limbs = [ctypes.c_uint32.from_address(word+40+index*4).value for index in range(count)]
        assert limbs[-1] != 0 and all(limb < (1 << 30) for limb in limbs)
        number = sign*sum(limb << (30*index) for index, limb in enumerate(limbs))
        assert number < -(1 << 62) or number >= (1 << 62), ('noncanonical result', count)
        self.libc.free(word)
        return number

    def close(self):
        assert not self.allocations, ('unreleased results', len(self.allocations))
        base, state = self.context[32:34]
        assert state in (0, 1), ('scratch still borrowed', state)
        if state == 1:
            assert base and base % 4096 == 0
            assert self.libc.munmap(base, 4096) == 0
            self.maps.pop(base, None)
            self.context[32] = self.context[33] = 0
        else:
            assert base == 0
        assert not self.maps, ('unreleased dedicated mappings', self.maps)
        assert self.libc.munmap(self.memory, self.size) == 0


def encode(number):
    if -(1 << 62) <= number < (1 << 62):
        return (number*2+1) & ((1 << 64)-1), None
    magnitude, limbs = abs(number), []
    while magnitude:
        limbs.append(magnitude & ((1 << 30)-1))
        magnitude >>= 30
    buffer = ctypes.create_string_buffer(40+4*len(limbs))
    ctypes.c_int64.from_buffer(buffer, 24).value = -1 if number < 0 else 1
    ctypes.c_uint64.from_buffer(buffer, 32).value = len(limbs)
    for index, limb in enumerate(limbs):
        ctypes.c_uint32.from_buffer(buffer, 40+index*4).value = limb
    return ctypes.addressof(buffer), buffer


def verify(emitted):
    rng = random.Random(20261124)
    edge = [0, 1, -1, (1 << 62)-1, -(1 << 62), 1 << 62, -(1 << 62)-1,
            (1 << 63)-1, -(1 << 63), (1 << 64)-1, 1 << 64,
            (1 << 150)+31, -(1 << 300)+13]
    pairs = [(left, right) for left in edge for right in edge]
    # Both sides of the tagged, signed and unsigned boundaries, followed
    # by carries, cancellation and truncating division on large operands.
    boundaries = sorted({0, -1, 1} | {sign*(1 << bits)+offset
                        for bits in (62, 63, 64) for sign in (-1, 1) for offset in (-1, 0, 1)})
    pairs += [(x, y) for x in boundaries for y in boundaries]
    wide, large, huge = 1 << 64, 1 << 4096, 1 << 16384
    magnitudes = [(huge+1, wide-1), (3*large+2, 3), (0, huge)]
    for n in (wide, large, huge):
        magnitudes.extend([(n-1, 1), (n, 1), (n-1, n+1)])
    for x, y in magnitudes:
        for a in (x, -x):
            for b in (y, -y):
                pairs.extend([(a, b), (b, a)])
    pairs += [(rng.getrandbits(rng.randrange(1, 1001))*rng.choice([-1, 1]),
               rng.getrandbits(rng.randrange(1, 1001))*rng.choice([-1, 1])) for _ in range(1000)]
    pairs += [(rng.randrange(-(1 << 62), 1 << 62), rng.randrange(-(1 << 62), 1 << 62))
              for _ in range(3000)]
    checks = 0
    for left, right in pairs:
        lhs, keep_left = encode(left)
        rhs, keep_right = encode(right)
        quotient = (abs(left)//abs(right)*(-1 if (left < 0) != (right < 0) else 1)) if right else 0
        expected = [left+right, left-right, left*right, quotient, left-quotient*right,
                    (left > right)-(left < right), -left]
        for operation, wanted in enumerate(expected):
            if right == 0 and operation in (3, 4):
                continue
            result = emitted.operations[operation](lhs, rhs)
            actual = ctypes.c_int64(result).value if operation == 5 else emitted.decode(result, wanted)
            assert actual == wanted, (operation, left, right, actual, wanted)
            checks += 1
        for number, word in [(left, lhs), (right, rhs)]:
            out = (ctypes.c_uint64*3)()
            emitted.word(word, out)
            assert out[1] == int(-(1 << 63) <= number < (1 << 63)), (number, list(out))
            assert out[2] == int(0 <= number < (1 << 64)), (number, list(out))
            if out[1] or out[2]:
                assert out[0] == number & ((1 << 64)-1)
            checks += 1
    for number in edge[:11]+[rng.randrange(-(1 << 63), 1 << 63) for _ in range(1000)]:
        if -(1 << 63) <= number < (1 << 63):
            assert emitted.decode(emitted.signed(number & ((1 << 64)-1))) == number
            checks += 1
    for number in [0, 1, (1 << 62)-1, 1 << 62, 1 << 63, (1 << 64)-1]+[rng.getrandbits(64) for _ in range(1000)]:
        assert emitted.decode(emitted.unsigned(number)) == number
        checks += 1
    return checks


def calculate(emitted, operation, left, right):
    lhs, keep_left = encode(left)
    rhs, keep_right = encode(right)
    quotient = abs(left)//abs(right)*(-1 if (left < 0) != (right < 0) else 1) if right else 0
    expected = [left+right, left-right, left*right, quotient,
                left-quotient*right, (left > right)-(left < right), -left][operation]
    result = emitted.operations[operation](lhs, rhs)
    actual = ctypes.c_int64(result).value if operation == 5 else emitted.decode(result, expected)
    if emitted.callback_error:
        raise emitted.callback_error
    assert actual == expected, ('scratch arithmetic', operation, left.bit_length(), right.bit_length())
    return actual


def limb_value(count, tail=1):
    return (1 << (30*(count-1)))+tail


def frame_snapshot(emitted, frame):
    base = ctypes.c_uint64.from_address(frame-104).value
    length = ctypes.c_uint64.from_address(frame-112).value
    kind = ctypes.c_uint64.from_address(frame-232).value
    assert emitted.maps.get(base, (None,))[0] == length
    return (base, length, kind, emitted.maps[base][1], ctypes.string_at(base, length))


def verify_scratch(records):
    checks = 0
    emitted = Emitted(records, observe=True)
    try:
        # The first page remains the same allocation generation across reuse.
        for iteration in range(80):
            left = limb_value(126 if iteration % 2 == 0 else 4, iteration+1)
            right = limb_value(126 if iteration % 2 == 0 else 3, iteration+3)
            calculate(emitted, iteration % 5, left, -right if iteration % 3 else right)
            base, state = emitted.context[32:34]
            assert state == 1 and emitted.maps[base] == (4096, 1)
            # Dirty every byte, including padding, before the next operation.
            ctypes.memset(base, 0xa5, 4096)
            checks += 1
        assert [event[0] for event in emitted.events] == ['map']
        for count in (125, 126, 127):
            for operation in range(5):
                for sign in (-1, 1):
                    left, right = limb_value(126, 9), sign*limb_value(count, 17)
                    for lhs, rhs in ((left, right), (right, left)):
                        start = len(emitted.events)
                        calculate(emitted, operation, lhs, rhs)
                        events = emitted.events[start:]
                        if count == 127:
                            assert [event[2] for event in events if event[0] == 'map'] == [8192]
                            assert emitted.context[32:34] == [0, 0]
                            assert not emitted.maps
                        else:
                            assert emitted.context[33] == 1
                        checks += 1
        # More than 1,000 result limbs, with independent size and allocation checks.
        for operation, left, right in [
                (0, limb_value(1201, 31), -limb_value(1103, 17)),
                (2, limb_value(601, 23), -limb_value(503, 19)),
                (3, -limb_value(1201, 5), limb_value(3, 29)),
                (4, -limb_value(1201, 5), limb_value(3, 29))]:
            calculate(emitted, operation, left, right)
            checks += 1
    finally:
        emitted.close()
    for outer_large, inner_large in ((False, False), (False, True), (True, False), (True, True)):
        emitted = Emitted(records, observe=True)
        seen = []
        try:
            outer = (limb_value(127 if outer_large else 31, 41), limb_value(126 if outer_large else 29, 43))
            inner = (-limb_value(128 if inner_large else 17, 47), limb_value(127 if inner_large else 13, 53))
            def reenter(construct_frame):
                if seen:
                    # The second callback is the inner managed result allocation.
                    inner_frame = ctypes.c_uint64.from_address(construct_frame).value
                    inner_snapshot = frame_snapshot(emitted, inner_frame)
                    outer_snapshot = seen[0]
                    a, n, *_ = outer_snapshot
                    b, m, *_ = inner_snapshot
                    assert a+n <= b or b+m <= a, ('overlapping live scratch', outer_large, inner_large)
                    seen.append(inner_snapshot)
                    return
                common_frame = ctypes.c_uint64.from_address(construct_frame).value
                snapshot = frame_snapshot(emitted, common_frame)
                assert snapshot[2] == (2 if outer_large else 1)
                seen.append(snapshot)
                calculate(emitted, 2, *inner)
                assert frame_snapshot(emitted, common_frame) == snapshot, 'outer scratch changed during re-entry'
                assert emitted.context[33] == (1 if outer_large and not inner_large else 0 if outer_large else 2)
            emitted.on_allocate = reenter
            calculate(emitted, 2, *outer)
            emitted.on_allocate = None
            assert len(seen) == 2
            assert seen[1][2] == (1 if outer_large and not inner_large else 2)
            expected_state = 0 if outer_large and inner_large else 1
            assert emitted.context[33] == expected_state
            retained = emitted.maps.get(emitted.context[32])
            previous_generation = emitted.generation
            start = len(emitted.events)
            calculate(emitted, 0, limb_value(5, 61), limb_value(4, 67))
            if expected_state:
                assert not emitted.events[start:]
                assert emitted.maps[emitted.context[32]] == retained
            else:
                assert emitted.generation == previous_generation+1
            unmaps = [event for event in emitted.events if event[0] == 'unmap']
            expected_unmaps = 2 if outer_large and inner_large else 1
            assert len(unmaps) == expected_unmaps
            assert len({event[3] for event in unmaps}) == expected_unmaps
            checks += 1
        finally:
            emitted.close()
    return checks


def verify_failures(records):
    checks = 0
    cases = [('small-map', 1), ('large-map', 1), ('busy-map', 1), ('invalid-state', 2),
             ('misaligned-held', 2), ('fast-zero', 5), ('wide-zero', 5)]
    cases += [(f'{point}-{error}', 1 if error == errno.ENOMEM else 2)
              for point in ('discard', 'release') for error in (errno.ENOMEM, errno.EINVAL)]
    for case, target in cases:
        reader, writer = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(reader)
            emitted = Emitted(records, observe=True)
            emitted.failure_pipe = writer
            large = (limb_value(127, 71), limb_value(126, 73))
            small = (limb_value(5, 79), limb_value(4, 83))
            if case.startswith('discard') or case in ('busy-map', 'misaligned-held'):
                calculate(emitted, 0, *small)
                emitted.events.clear()
            if case.endswith('zero'):
                # Enter the same failure stub both before and after the common prologue.
                left, buffer = encode(1 if case == 'fast-zero' else small[0])
                emitted.operations[3](left, encode(0)[0])
                os._exit(99)
            if case.endswith('map'):
                emitted.map_failure = True
                if case == 'busy-map':
                    emitted.context[33] = 2
            elif case == 'invalid-state':
                emitted.context[33] = 3
            elif case == 'misaligned-held':
                emitted.context[32] += 1
            else:
                emitted.unmap_failure = int(case.rsplit('-', 1)[1])
            calculate(emitted, 2, *(large if case.startswith(('large', 'discard', 'release')) or case == 'misaligned-held' else small))
            os._exit(99)
        os.close(writer)
        payload = os.read(reader, 65536)
        os.close(reader)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 100+target, (case, status, payload)
        result = json.loads(payload)
        assert result['target'] == target
        events = result['events']
        assert not any(event[0] == 'unmap' for event in events), (case, events)
        if case.endswith('map'):
            assert len(events) == 1 and events[0][0] == 'map-failed', (case, events)
            if case == 'busy-map':
                assert result['state'][1] == 2
        elif case.startswith('discard'):
            assert len(events) == 1 and events[0][0] == 'unmap-failed'
            assert result['state'][1] == 1
        elif case.startswith('release'):
            assert [event[0] for event in events] == ['map', 'unmap-failed']
        else:
            assert not events, (case, events)
        checks += 1
    return checks


def verify_cleanup_failures(records):
    cases = []
    for ownership in ('first', 'reused', 'large', 'discarded', 'reentry'):
        for error in ((0,) if ownership in ('first', 'reused') else (0, errno.ENOMEM, errno.EINVAL)):
            cases.append((ownership, error))
    cases += [(kind, 0) for kind in ('result-small', 'result-large', 'bad-kind', 'bad-length',
                                    'bad-base', 'bad-state', 'bad-reclassified',
                                    'bad-overlap-held', 'bad-overlap-busy')]
    for case, error in cases:
        reader, writer = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(reader)
            emitted = Emitted(records, observe=True)
            emitted.failure_pipe = writer
            small = (limb_value(7, 89), limb_value(6, 97))
            large = (limb_value(128, 101), limb_value(127, 103))
            if case in ('reused', 'discarded'):
                calculate(emitted, 0, *small)
                emitted.events.clear()
            if case == 'reentry':
                def fail_inner(construct_frame):
                    common_frame = ctypes.c_uint64.from_address(construct_frame).value
                    emitted.failure_snapshot = (common_frame, frame_snapshot(emitted, common_frame))
                    emitted.force_resource_failure()
                    emitted.unmap_failure = error
                    calculate(emitted, 2, *small)
                emitted.on_allocate = fail_inner
            elif case.startswith('result'):
                emitted.allocation_failure = True
            elif case.startswith('bad'):
                def corrupt(construct_frame):
                    common_frame = ctypes.c_uint64.from_address(construct_frame).value
                    if case == 'bad-kind':
                        ctypes.c_uint64.from_address(common_frame-232).value = 3
                    elif case == 'bad-reclassified':
                        # The base and mapped length still look valid for a private page.
                        ctypes.c_uint64.from_address(common_frame-232).value = 2
                    elif case.startswith('bad-overlap'):
                        # A registered page inside a multi-page mapping is also protected.
                        base = ctypes.c_uint64.from_address(common_frame-104).value
                        emitted.context[32] = base + 4096
                        emitted.context[33] = 1 if case == 'bad-overlap-held' else 2
                    elif case == 'bad-length':
                        ctypes.c_uint64.from_address(common_frame-112).value += 4096
                    elif case == 'bad-base':
                        ctypes.c_uint64.from_address(common_frame-104).value += 1
                    else:
                        emitted.context[33] = 1
                emitted.on_allocate = corrupt
            else:
                emitted.force_resource_failure()
                emitted.unmap_failure = error
                emitted.unmap_skip = int(case == 'discarded')
            use_large = case in ('large', 'discarded', 'result-large', 'bad-kind', 'bad-length',
                                 'bad-base', 'bad-overlap-held', 'bad-overlap-busy')
            calculate(emitted, 2, *(large if use_large else small))
            os.write(writer, json.dumps(dict(events=emitted.events, state=emitted.context[32:34])).encode())
            os._exit(99)
        os.close(writer)
        payload = os.read(reader, 65536)
        os.close(reader)
        _, status = os.waitpid(child, 0)
        target = 2 if case.startswith('bad') else 1
        assert os.waitstatus_to_exitcode(status) == 100+target, (case, error, status, payload)
        result = json.loads(payload)
        assert result['target'] == target and result['outer_unchanged'], (case, error, result)
        events = result['events']
        attempts = [event for event in events if event[0].startswith('unmap')]
        if case in ('first', 'reused'):
            assert not attempts and result['state'][1] == 1
        elif case == 'bad-reclassified' or case.startswith('bad-overlap'):
            assert [event[0] for event in events] == ['map'], events
            offset = 0 if case == 'bad-reclassified' else 4096
            assert events[0][2] == 4096 + offset
            assert result['state'] == [events[0][1] + offset, 1 if case == 'bad-overlap-held' else 2]
        elif case.startswith(('result', 'bad')):
            assert not attempts
        else:
            assert len(attempts) == (2 if case == 'discarded' else 1), (case, error, events)
            # For discarded, the first successful return is the old held page.
            assert attempts[-1][0] == ('unmap-failed' if error else 'unmap')
            if case == 'reentry':
                assert result['state'][1] == 2
    return len(cases)


def copy_probe_modules(source):
    pending, copied = ['Data', 'Machine', 'WholeX64', 'WholeABI', 'WholeInteger'], set()
    while pending:
        module = pending.pop()
        if module in copied:
            continue
        copied.add(module)
        directory = ROOT/'compiler/mgnc/src'/module
        shutil.copytree(directory, source/module)
        for path in directory.glob('*.mgn'):
            pending.extend(re.findall(r'use Mgnc\\([A-Za-z0-9_]+)\\', path.read_text()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mgn-integer-runtime-') as temporary:
        project = Path(temporary)/'project'
        source = project/'src'
        source.mkdir(parents=True)
        copy_probe_modules(source)
        (project/'mognitio.toml').write_text('[project]\nname = "integerprobe"\nroot_namespace = "Mgnc"\n')
        (source/'integerprobe.mgn').write_text(PROBE)
        image = Path(temporary)/'probe'
        built = subprocess.run([args.seed.resolve(), 'build', project/'mognitio.toml', '-o', image],
                               capture_output=True, timeout=180)
        assert (built.returncode, built.stdout, built.stderr) == (0, b'', b''), built.stderr
        result = subprocess.run([image], capture_output=True, timeout=30)
        assert result.returncode == 0 and not result.stderr, result.stderr
        emitted = Emitted(result.stdout)
        try:
            checks = verify(emitted)
        finally:
            emitted.close()
        checks += verify_scratch(result.stdout)
        failure_checks = verify_failures(result.stdout)+verify_cleanup_failures(result.stdout)
    print(f'INTEGER_RUNTIME_OK checks={checks} failure_checks={failure_checks}')


if __name__ == '__main__':
    main()
