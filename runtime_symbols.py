#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Name the C functions in the executable of an AtomVM erlc, so that counts of
# its instructions can be given by function, and so that the functions of two
# builds, for two processors, can be recognized as the same.
#
# The executable is static and is not stripped, so its symbol table has every
# function of the runtime and of the C library, at the address where it runs.
#
# A primitive is a function that generated code calls: its address is in the
# table module_native_interface, which is read from the executable, too.
#
# Usage: runtime_symbols.py EXECUTABLE [ADDRESS...]
#
# Prints how many functions and primitives there are, and the function at each
# address (hexadecimal).

import bisect
import re
import struct
import sys

ET_EXEC = 2
SHT_SYMTAB = 2
SHT_NOBITS = 8
SHF_EXECINSTR = 4
STT_NOTYPE = 0
STT_OBJECT = 1
STT_FUNC = 2
STT_GNU_IFUNC = 10

PRIMITIVES = "module_native_interface"

# The C library has a version of these for each generation of the processor.
LIBRARY_VERSION = re.compile(
    r"_*((?:raw)?mem[a-z]+|w?mem[a-z]+|str[a-z]+|wcs[a-z]+)_"
    r"(?:generic|sse|ssse|avx|evex|erms|sve|mops|asimd|nosimd|mte|zva|aarch64|neoverse|oryon|"
    r"falkor|thunderx|kunpeng|emag|a64fx)\w*")
# Functions that are one piece of code in the C library on one processor or both.
SAME_CODE = {"memmove": "memcpy", "mempcpy": "memcpy", "memcmpeq": "memcmp", "bcmp": "memcmp",
             "__memcmpeq": "memcmp", "__memcpy_chk": "memcpy", "__memmove_chk": "memcpy",
             "__mempcpy": "memcpy", "__memset_chk": "memset"}


class Function:
    """A function of an executable, or a clone or a part of one."""

    def __init__(self, start, end, names, primitive):
        self.start = start
        self.end = end
        self.names = names
        self.primitive = primitive


def source_name(name):
    """What a function is called in its source, for the name of any clone.

    The compiler makes foo.constprop.0 and foo.isra.0, versions of foo for some
    of its callers, foo.part.0, what is left of foo when its beginning was
    inlined, and foo.cold, the code of foo that is not expected to run.
    """
    base = name.split(".")[0] or name
    match = LIBRARY_VERSION.fullmatch(base)
    if match:
        base = match.group(1)
    return SAME_CODE.get(base, base)


def main_name(names):
    """The one to show, of all names of a function."""
    return min(names, key=lambda name: (name.startswith("_"), len(name), name))


def is_partial(name):
    """Is it only a part of a function, that the rest of it enters?"""
    return re.search(r"\.(part|cold)\b", name) is not None


class Executable:
    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        if self.data[:6] != b"\x7fELF\x02\x01":
            raise ValueError(f"{path} is not a 64-bit little endian ELF file")
        kind, _, _, _, _, sections, _, _, _, _, size, count, names = struct.unpack_from(
            "<HHIQQQIHHHHHH", self.data, 16)
        if kind != ET_EXEC:
            raise ValueError(f"{path} is position independent: where it runs is not known")
        # name, type, flags, address, offset, size, link, info, alignment, entry size
        self.sections = [struct.unpack_from("<IIQQQQIIQQ", self.data, sections + i * size)
                         for i in range(count)]
        self.section_names = [self._string(self.sections[names], s[0]) for s in self.sections]
        symbols = [s for s in self.sections if s[1] == SHT_SYMTAB]
        if not symbols:
            raise ValueError(f"{path} has no symbol table")
        self._load(symbols[0])

    def _string(self, section, offset):
        start = section[4] + offset
        return self.data[start:self.data.index(b"\0", start)].decode("utf-8", "replace")

    def _load(self, table):
        strings = self.sections[table[6]]
        sized, unsized, primitives = {}, {}, set()
        for at in range(table[4], table[4] + table[5], table[9]):
            name, info, _, index, value, size = struct.unpack_from("<IBBHQQ", self.data, at)
            if not 0 < index < len(self.sections):
                continue
            section, name, kind = self.sections[index], self._string(strings, name), info & 15
            if kind == STT_OBJECT and name.split(".")[0] == PRIMITIVES:
                primitives.update(self._words(section, value, size))
            # A name with $ is a mark between code and data, on ARM.
            if (not section[2] & SHF_EXECINSTR or not name or name.startswith("$")
                    or kind not in (STT_NOTYPE, STT_FUNC, STT_GNU_IFUNC)):
                continue
            if kind != STT_NOTYPE and size > 0:
                end, names = sized.get(value, (0, []))
                sized[value] = (max(end, value + size), names + [name])
            else:
                unsized.setdefault(value, (index, []))[1].append(name)
        self._name(sized, unsized, primitives)
        self.has_primitives = bool(primitives)

    def _words(self, section, address, size):
        """The addresses in an array of pointers."""
        if section[1] == SHT_NOBITS:
            return []
        start = section[4] + address - section[3]
        return [word for (word,) in struct.iter_unpack("<Q", self.data[start:start + size & ~7])
                if word]

    def _name(self, sized, unsized, primitives):
        """Sort the functions by address, and give an end to those without one."""
        ordered = sorted(sized)
        reach, inside = 0, []
        for start in ordered:
            reach = max(reach, sized[start][0])
            inside.append(reach)
        ranges = dict(sized)
        starts = sorted(set(sized) | set(unsized))
        for value, (index, names) in unsized.items():
            before = bisect.bisect_right(ordered, value) - 1
            if value in sized or (before >= 0 and inside[before] > value):
                # Another name of a function, or a label in one.
                continue
            after = bisect.bisect_right(starts, value)
            end = self.sections[index][3] + self.sections[index][5]
            if after < len(starts):
                end = min(end, starts[after])
            ranges[value] = (end, names)
        self.functions = [
            Function(start, end, sorted(set(names)), start in primitives)
            for start, (end, names) in sorted(ranges.items())]
        self.starts = [function.start for function in self.functions]

    def function_at(self, address):
        """The innermost function that has the address, or None."""
        at = bisect.bisect_right(self.starts, address) - 1
        # A function can have another one inside, but not many.
        for i in range(at, max(at - 8, -1), -1):
            if address < self.functions[i].end:
                return self.functions[i]
        return None

    def section_at(self, address):
        """The name of the section of code that has the address, or None."""
        for section, name in zip(self.sections, self.section_names):
            if section[2] & SHF_EXECINSTR and section[3] <= address < section[3] + section[5]:
                return name
        return None


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: runtime_symbols.py EXECUTABLE [ADDRESS...]")
    executable = Executable(sys.argv[1])
    primitives = sum(1 for function in executable.functions if function.primitive)
    print(f"{len(executable.functions)} functions, {primitives} of them primitives")
    for argument in sys.argv[2:]:
        address = int(argument, 16)
        function = executable.function_at(address)
        if function is None:
            print(f"{address:x}  no function, section {executable.section_at(address)}")
        else:
            print(f"{address:x}  {' '.join(function.names)} + {address - function.start}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
