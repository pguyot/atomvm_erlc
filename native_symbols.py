#!/usr/bin/env python3
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Name the Erlang functions in the native code of an AtomVM archive, so that a
# profiler's samples in generated code can be read.
#
# A precompiled module carries its native code in an avmN chunk. That code
# starts with a jump table, one branch per label; the ExpT and LocT chunks
# give the entry label of every function. Decoding the branch of each entry
# label gives the offset of each function in the module's code, and a function
# runs up to the start of the next one. The table has one entry more than the
# module has labels: it marks the end of the last function. What follows is
# code the functions share, the fallbacks the backend emits out of line, and
# is named "(outlined fallbacks)".
#
# At run time the code is copied to anonymous executable memory. A runtime
# started with AVM_DEBUG_NATIVE_MAP=1 prints where:
#
#     native-map: beam_ssa base=0x7fed36a30008 labels=1234
#
# perf_map() combines both into the /tmp/perf-PID.map format perf reads.
#
# Usage: native_symbols.py ARCHIVE ARCH [MODULE]   (prints the offsets found)

import struct
import sys

ARCHITECTURES = {"x86_64": 1, "aarch64": 2}


def _beams(archive):
    """Yield (module name, IFF data) for every beam of an .avm archive."""
    offset = 24
    while offset + 12 <= len(archive):
        size, _flags, _reserved = struct.unpack(">III", archive[offset:offset + 12])
        if size == 0:
            break
        name_end = archive.index(b"\0", offset + 12)
        name = archive[offset + 12:name_end].decode("latin-1")
        header = (name_end + 1 - offset + 3) & ~3
        body = archive[offset + header:offset + size]
        if name.endswith(".beam") and body[:4] == b"FOR1":
            yield name[:-len(".beam")], body
        offset += size


def _chunks(beam):
    chunks = {}
    offset = 12
    while offset + 8 <= len(beam):
        name = beam[offset:offset + 4].decode("latin-1")
        size = struct.unpack(">I", beam[offset + 4:offset + 8])[0]
        chunks[name] = beam[offset + 8:offset + 8 + size]
        offset += 8 + ((size + 3) & ~3)
    return chunks


def _atoms(chunk):
    """Atom names of an AtU8 chunk, 1-based like atom indices."""
    count = struct.unpack(">i", chunk[:4])[0]
    atoms = [None]
    offset = 4
    if count < 0:
        # OTP 28 and later: a negative count, and lengths in the compact term
        # encoding (4 bits, or 11 bits over two bytes).
        for _ in range(-count):
            first = chunk[offset]
            if first & 0x8 == 0:
                length, offset = first >> 4, offset + 1
            else:
                length, offset = ((first >> 5) << 8) | chunk[offset + 1], offset + 2
            atoms.append(chunk[offset:offset + length].decode("utf-8", "replace"))
            offset += length
    else:
        for _ in range(count):
            length = chunk[offset]
            atoms.append(chunk[offset + 1:offset + 1 + length].decode("utf-8", "replace"))
            offset += 1 + length
    return atoms


def _functions(chunk, atoms):
    """(label, "name/arity") for every entry of an ExpT or LocT chunk."""
    count = struct.unpack(">I", chunk[:4])[0]
    for i in range(count):
        name, arity, label = struct.unpack(">III", chunk[4 + 12 * i:16 + 12 * i])
        yield label, f"{atoms[name]}/{arity}"


def _native_code(chunk, arch):
    """(labels count, code) of an avmN chunk for one architecture, or None."""
    info_size, labels, _version, count = struct.unpack(">IIHH", chunk[:12])
    code_section = chunk[4 + info_size:]
    entries = [struct.unpack(">HHI", chunk[12 + 8 * i:20 + 8 * i]) for i in range(count)]
    for i, (architecture, _variant, offset) in enumerate(entries):
        if architecture == ARCHITECTURES[arch]:
            end = entries[i + 1][2] if i + 1 < count else len(code_section)
            return labels, code_section[offset:end]
    return None


def _label_offset(code, label, arch):
    """Where the jump table sends a label, or None if its entry is no branch."""
    if arch == "x86_64":
        entry = 5 * label
        if code[entry] != 0xE9:
            return None
        return entry + 5 + struct.unpack("<i", code[entry + 1:entry + 5])[0]
    entry = 4 * label
    instruction = struct.unpack("<I", code[entry:entry + 4])[0]
    if instruction >> 26 != 0b000101:
        return None
    displacement = instruction & 0x3FFFFFF
    if displacement & 0x2000000:
        displacement -= 0x4000000
    return entry + 4 * displacement


def load(path, arch):
    """{module: (code size, [(offset, size, "name/arity")])} for an archive.

    The first range of a module is its jump table, named "(jump table)", and
    the last one the code after its last function, "(outlined fallbacks)".
    """
    with open(path, "rb") as f:
        archive = f.read()
    modules = {}
    for module, beam in _beams(archive):
        # The runtime loads the first module of a name, and erlc.avm has some
        # twice: OTP's string, for one, comes before that of atomvmlib.
        if module in modules:
            continue
        chunks = _chunks(beam)
        if "avmN" not in chunks or "AtU8" not in chunks:
            continue
        native = _native_code(chunks["avmN"], arch)
        if native is None:
            continue
        labels, code = native
        atoms = _atoms(chunks["AtU8"])
        starts = {}
        for name in ("ExpT", "LocT"):
            for label, function in _functions(chunks.get(name, b"\0\0\0\0"), atoms):
                offset = _label_offset(code, label, arch) if label <= labels else None
                if offset is not None and 0 <= offset < len(code):
                    starts.setdefault(offset, function)
        ordered = sorted(starts.items())
        tail = _label_offset(code, labels, arch)
        if tail is None or not (ordered and ordered[-1][0] < tail <= len(code)):
            tail = len(code)
        first = ordered[0][0] if ordered else tail
        ranges = [(0, first, "(jump table)")]
        for (offset, function), (end, _) in zip(ordered, ordered[1:] + [(tail, None)]):
            ranges.append((offset, end - offset, function))
        if tail < len(code):
            ranges.append((tail, len(code) - tail, "(outlined fallbacks)"))
        modules[module] = (len(code), ranges)
    return modules


def perf_map(native_map_lines, modules):
    """Lines of a perf map for the bases a runtime printed.

    Functions are named like BEAM's own perf map names them, $module:name/arity.
    """
    lines = []
    for line in native_map_lines:
        fields = line.split()
        if len(fields) < 3 or fields[0] != "native-map:" or not fields[2].startswith("base="):
            continue
        module = fields[1]
        if module not in modules:
            continue
        base = int(fields[2][len("base="):], 16)
        for offset, size, function in modules[module][1]:
            if size > 0:
                lines.append(f"{base + offset:x} {size:x} ${module}:{function}")
    return lines


def main():
    if len(sys.argv) < 3 or sys.argv[2] not in ARCHITECTURES:
        sys.exit("usage: native_symbols.py ARCHIVE x86_64|aarch64 [MODULE]")
    modules = load(sys.argv[1], sys.argv[2])
    only = sys.argv[3] if len(sys.argv) > 3 else None
    functions = sum(1 for _, ranges in modules.values()
                    for _, _, name in ranges if not name.startswith("("))
    code = sum(size for size, _ in modules.values())
    print(f"{len(modules)} native modules, {functions} functions, {code} bytes of code")
    if only:
        size, ranges = modules[only]
        for offset, length, function in ranges:
            print(f"{offset:8x} {length:7d}  {function}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
