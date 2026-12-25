#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Tell for which instructions of the Erlang virtual machine the native code of
# AtomVM and of BEAM was executed: how many machine instructions each opcode
# costs in total, and how many per execution.
#
# Input is how often every block of machine code was executed while a compiler
# compiled an application (census/count_blocks.c), and a table that says for
# which opcode every byte of the native code was generated:
#
#   AtomVM  census/census_recorder.erl writes the table when it precompiles the
#           modules again. It is checked here that this gave the code that ran.
#   BEAM    `+JDdump true` makes the JIT compiler write what it assembles, with
#           the name of every BEAM instruction. `+JPperf map` gives the address
#           of every function. The listing has no addresses: they are found by
#           adding up the sizes of what is listed, and that is checked against
#           the address of every function. This needs machine instructions of
#           one size, so it works on aarch64 only.
#
# BEAM's loader turns the generic opcodes of a .beam file into instructions of
# its own, often several into one. They are counted under their own names;
# census/families.txt groups the names of both sides so that they compare.
#
# Usage:
#   ab_census.py atomvm --archive erlc.avm --beams DIR --tables DIR
#                       --native-map FILE --blocks FILE --out PREFIX
#   ab_census.py beam   --listings DIR --perf-map FILE --blocks FILE
#                       --out PREFIX
#   ab_census.py report --atomvm PREFIX --beam PREFIX [--families FILE]
#                       [--profile generated-APP.txt --variant NAME] [--top N]
#
# The first two write PREFIX.regions.tsv.gz, one line for every region of code
# (an occurrence of an opcode in a module, for example) that was executed, and
# PREFIX.offsets.tsv.gz, how often each machine instruction was executed. The
# report needs only the first of them, so that it can be repeated with other
# families without running anything again.

import argparse
import array
import bisect
import csv
import fnmatch
import gzip
import json
import re
import struct
import sys
from collections import defaultdict
from pathlib import Path

import native_symbols

HERE = Path(__file__).resolve().parent
WORD = 4

# What a region is. Only an "op" is executed once per execution of its opcode.
#   op      the code of an instruction of the module
#   cold    a block out of line that belongs to one instruction
#   shared  code that several instructions call: a block at the end of a module
#           of AtomVM, a fragment all modules of BEAM share
#   frame   what is not code of an instruction: jump tables, veneers
KINDS = ("op", "cold", "shared", "frame")


class Code:
    """How often every machine instruction in some ranges was executed."""

    def __init__(self, ranges):
        """ranges: {name: (first address, size in bytes)}, not overlapping."""
        self.ranges = sorted((start, size, name) for name, (start, size) in ranges.items())
        self.starts = [start for start, _, _ in self.ranges]
        self.counts = {name: array.array("Q", bytes(8 * (size // WORD + 1)))
                       for _, size, name in self.ranges}
        self.outside = 0
        self.sampled = False

    def load(self, path):
        opener = gzip.open if str(path).endswith(".gz") else open
        complete = False
        with opener(path, "rt") as f:
            for line in f:
                fields = line.split()
                if len(fields) != 3:
                    complete = fields == ["end"]
                    continue
                address = int(fields[0], 16)
                instructions, executions = int(fields[1]), int(fields[2])
                at = bisect.bisect_right(self.starts, address) - 1
                if at < 0 or address >= self.ranges[at][0] + self.ranges[at][1]:
                    self.outside += instructions * executions
                    continue
                start, size, name = self.ranges[at]
                counts = self.counts[name]
                first = (address - start) // WORD
                last = min(first + instructions, size // WORD)
                for i in range(first, last):
                    counts[i] += executions
                self.outside += (first + instructions - last) * executions
        if not complete:
            sys.exit(f"FAIL: {path} is not complete: the program did not end normally")

    def inside(self):
        return sum(sum(counts) for counts in self.counts.values())


class Regions:
    """The regions of code that were executed, with what they cost."""

    FIELDS = ("module", "function", "offset", "kind", "name", "size",
              "instructions", "executions")

    def __init__(self):
        self.rows = []

    def add(self, module, function, offset, kind, name, counts, first, last, executions=None):
        """Add the code from word first up to last of a range, if it was executed."""
        instructions = sum(counts[first:last])
        if instructions or executions:
            self.rows.append((module, function, offset, kind, name, WORD * (last - first),
                              instructions, executions or 0))

    def write(self, path, total):
        with gzip.open(path, "wt", newline="") as f:
            f.write("# " + json.dumps(total) + "\n")
            writer = csv.writer(f, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_NONE,
                                escapechar="\\")
            writer.writerow(self.FIELDS)
            writer.writerows(self.rows)


def write_offsets(path, code):
    """MODULE OFFSET INSTRUCTIONS EXECUTIONS for every run of equal counts."""
    with gzip.open(path, "wt") as f:
        f.write("module\toffset\tinstructions\texecutions\n")
        for _, _, name in code.ranges:
            counts = code.counts[name]
            first = 0
            for i in range(1, len(counts) + 1):
                if i == len(counts) or counts[i] != counts[first]:
                    if counts[first]:
                        f.write(f"{name}\t{WORD * first}\t{i - first}\t{counts[first]}\n")
                    first = i


def save(prefix, regions, code, total):
    total["outside"] = code.outside
    total["generated"] = code.inside()
    regions.write(f"{prefix}.regions.tsv.gz", total)
    write_offsets(f"{prefix}.offsets.tsv.gz", code)
    for key, value in total.items():
        print(f"  {key}: {value:,}" if isinstance(value, int) else f"  {key}: {value}")


# -- AtomVM --------------------------------------------------------------------


def native_code(path):
    """The native code chunk of a .beam file."""
    return native_symbols._chunks(Path(path).read_bytes()).get("avmN")


def archived_code(path):
    """{module: native code chunk} of an archive. The first module of a name
    is the one that is loaded."""
    modules = {}
    for module, beam in native_symbols._beams(Path(path).read_bytes()):
        modules.setdefault(module, native_symbols._chunks(beam).get("avmN"))
    return modules


def branch_target(code, offset):
    """Where the branch instruction at an offset goes, or None."""
    instruction = struct.unpack_from("<I", code, offset)[0]
    if instruction >> 26 != 0b000101:
        return None
    displacement = instruction & 0x3FFFFFF
    return offset + 4 * (displacement - ((displacement & 0x2000000) << 1))


def read_table(path, code):
    """([(offset, kind, name, offset of the owner)], {offset: [branches there]})"""
    regions, reused = [], defaultdict(list)
    for line in Path(path).read_text().splitlines()[1:]:
        fields = line.split(" ")
        kind, offset = fields[0], int(fields[1])
        if kind == "reuse":
            # The backend may have reasons to branch elsewhere, or not at all.
            if branch_target(code, offset - WORD) == int(fields[2]):
                reused[int(fields[2])].append(offset - WORD)
        elif kind == "table":
            regions.append((offset, "frame", "(jump table)", None))
        elif kind == "end":
            regions.append((offset, "frame", "(end)", None))
        elif kind == "cold":
            regions.append((offset, "cold", fields[2], int(fields[3])))
        else:
            regions.append((offset, kind, fields[2], None))
    return regions, reused


def attribute_atomvm(args):
    symbols = native_symbols.load(args.archive, "aarch64")
    archived = archived_code(args.archive)
    bases = {}
    for line in Path(args.native_map).read_text(errors="replace").splitlines():
        match = re.match(r"native-map: (\S+) base=0x([0-9a-f]+) ", line)
        if match:
            bases[match.group(1)] = int(match.group(2), 16)
    loaded = {module: (base, symbols[module][0]) for module, base in bases.items()
              if module in symbols}
    code = Code(loaded)
    code.load(args.blocks)

    regions, unknown = Regions(), []
    for module in sorted(loaded):
        counts = code.counts[module]
        table = Path(args.tables) / f"{module}.txt"
        beam = Path(args.beams) / f"{module}.beam"
        functions = symbols[module][1]
        starts = [offset for offset, _, _ in functions]

        def function(offset):
            return functions[bisect.bisect_right(starts, offset) - 1][2]

        if not table.is_file() or native_code(beam) != archived[module]:
            unknown.append(module)
            for offset, size, name in functions:
                regions.add(module, name, offset, "frame", "(unattributed)", counts,
                            offset // WORD, (offset + size) // WORD)
            continue
        entries, reused = read_table(
            table, native_symbols._native_code(archived[module], "aarch64")[1])
        ends = [offset for offset, _, _, _ in entries[1:]] + [loaded[module][1]]
        for (offset, kind, name, owner), end in zip(entries, ends):
            executions = None
            if kind == "op" and end > offset:
                # Code the compiler emitted once for several instructions is
                # also entered by a branch from the others.
                executions = counts[offset // WORD] - sum(
                    counts[branch // WORD] for branch in reused[offset])
            regions.add(module, function(offset if owner is None else owner), offset, kind, name,
                        counts, offset // WORD, end // WORD, executions)
    save(args.out, regions, code, {
        "modules": len(loaded),
        "modules without a table": len(unknown),
        "names of modules without a table": " ".join(unknown),
    })


# -- BEAM ----------------------------------------------------------------------


def is_logical_immediate(value):
    """Whether a 64 bit value is an immediate of the logical instructions: a
    rotated run of ones, repeated in elements of 2, 4, ... 64 bits."""
    if value in (0, (1 << 64) - 1):
        return False
    size = 64
    while size > 2:
        half = size // 2
        if value & ((1 << half) - 1) != (value >> half) & ((1 << half) - 1):
            break
        size = half
    mask = (1 << size) - 1
    element = value & mask
    # A rotated run of ones has exactly one bit that differs from the next one
    # in either direction.
    rotated = (element >> 1) | ((element & 1) << (size - 1))
    return bin(element ^ rotated).count("1") == 2


def move_size(register, text):
    """Number of machine instructions the assembler makes of a mov."""
    if not re.fullmatch(r"-?\d+", text):
        return 1
    if register[0] == "w":
        value = int(text) & 0xFFFFFFFF
        logical = is_logical_immediate(value | (value << 32))
    else:
        value = int(text) & 0xFFFFFFFFFFFFFFFF
        logical = is_logical_immediate(value)
    # An instruction on a 32 bit register clears the upper half of the register.
    shifts = (0, 16) if value <= 0xFFFFFFFF else (0, 16, 32, 48)
    halves = [(value >> shift) & 0xFFFF for shift in shifts]
    count = min(sum(1 for half in halves if half != 0), sum(1 for half in halves if half != 0xFFFF))
    return 1 if logical else max(count, 1)


class Listing:
    """What the JIT compiler assembled for one module, with offsets."""

    DATA = {".byte": 1, ".short": 2, ".word": 4, ".xword": 8}

    def __init__(self, path, instructions):
        # [(offset, kind, name)], in the order of the code
        self.regions = [(0, "frame", "(module header)")]
        self.labels = {}
        self.order = []
        self.unknown = set()
        offset, text, current, stub = 0, True, None, False
        with open(path, errors="replace") as f:
            for line in f:
                if line.startswith(".section"):
                    text = line.split()[1] == ".text"
                elif not text:
                    continue
                elif line.startswith("# "):
                    name = line[2:].strip()
                    if name in instructions:
                        current = name
                        self.regions.append((offset, "op", name))
                    elif name == "Begin stub section":
                        stub = True
                        self.regions.append((offset, "frame", "(veneers and constants)"))
                    elif name == "End stub section" and stub:
                        stub = False
                        # The instruction that was interrupted goes on.
                        self.regions.append((offset, "rest", current))
                elif line.startswith("    "):
                    fields = line.split(None, 2)
                    if fields[0] == "align":
                        size = int(fields[1])
                        offset = (offset + size - 1) // size * size
                    elif fields[0] == "mov":
                        register, value = line.split(None, 1)[1].split(",")[:2]
                        if current == "int_code_end" and not stub:
                            # After the last function comes a table of branches
                            # to the shared fragments: mov x14, ADDRESS; br x14
                            self.regions.append((offset, "shared", value.strip()))
                        offset += WORD * move_size(register.strip(), value.strip())
                    else:
                        offset += WORD
                elif line.startswith("."):
                    directive = line.split(None, 1)[0]
                    if directive in self.DATA:
                        offset += self.DATA[directive] * (line.count(",") + 1)
                    else:
                        self.unknown.add(directive)
                elif line.rstrip().endswith(":"):
                    label = line.rstrip()[:-1]
                    if label.startswith("label_"):
                        self.order.append((label, offset))
                    self.labels[label] = offset
        self.size = offset


def read_perf_map(path):
    """{module: [(address, size, name)]} in the order of the addresses. The
    fragments all modules share are in the module "global"."""
    modules = defaultdict(list)
    for line in Path(path).read_text(errors="replace").splitlines():
        address, size, symbol = line.split(" ", 2)
        symbol = symbol[1:]
        quoted = re.match(r"'(?:[^'\\]|\\.)*'(?=:)", symbol)
        module = quoted.group(0) if quoted else symbol.partition(":")[0]
        name = symbol[len(module) + 1:]
        if module == "global" and name.startswith(":") and name != ":codeHeader":
            module, name = "(shared)", name[1:]
        modules[module.strip("'")].append((int(address, 16), int(size, 16), name))
    return {module: sorted(ranges) for module, ranges in modules.items()}


def attribute_beam(args):
    instructions = set(Path(args.instructions).read_text().split())
    perf_map = read_perf_map(args.perf_map)
    loaded = {}
    for module, ranges in perf_map.items():
        start = ranges[0][0]
        loaded[module] = (start, ranges[-1][0] + ranges[-1][1] - start)
    code = Code(loaded)
    code.load(args.blocks)

    fragments = {str(address): "shared:" + name for address, _, name in perf_map["(shared)"]}
    regions, checked, wrong, unknown = Regions(), 0, 0, []
    for module, ranges in sorted(perf_map.items()):
        counts = code.counts[module]
        base = loaded[module][0]
        if module == "(shared)":
            for address, size, name in ranges:
                first = (address - base) // WORD
                regions.add(module, name, address - base, "shared", "shared:" + name, counts,
                            first, first + size // WORD)
            continue
        listing = None
        path = Path(args.listings) / f"{module}.asm"
        if path.is_file():
            listing = Listing(path, instructions)
            if listing.unknown:
                print(f"  {module}: unknown directives {listing.unknown}")
        # Between two functions the listing is trusted if both begin where the
        # perf map says, the offsets of the listing being moved by the same
        # distance as those of the first function.
        prologues = [(address - base, name[:-len("-CodeInfoPrologue")])
                     for address, _, name in ranges if name.endswith("-CodeInfoPrologue")]
        if listing is None or not prologues:
            unknown.append(module)
            regions.add(module, "", 0, "frame", "(unattributed)", counts, 0, len(counts))
            continue
        listed = functions_of(listing)
        if len(listed) != len(prologues):
            unknown.append(module)
            regions.add(module, "", 0, "frame", "(unattributed)", counts, 0, len(counts))
            continue
        ends = [offset for offset, _ in prologues[1:]] + [WORD * len(counts)]
        listed_ends = [offset for offset, _ in listed[1:]] + [None]
        starts = [offset for offset, _, _ in listing.regions]
        regions.add(module, "", 0, "frame", "(module header)", counts, 0, prologues[0][0] // WORD)
        for (start, name), end, (at, _), at_end in zip(prologues, ends, listed, listed_ends):
            checked += 1
            if at_end is not None and at_end - at != end - start:
                wrong += 1
                regions.add(module, name, start, "frame", "(unattributed)", counts,
                            start // WORD, end // WORD)
                continue
            first = bisect.bisect_left(starts, at)
            last = len(starts) if at_end is None else bisect.bisect_left(starts, at_end)
            # The label of the function comes after the start of i_func_label.
            while first > 0 and starts[first] > at:
                first -= 1
            part = listing.regions[first:last]
            stops = [offset for offset, _, _ in part[1:]] + [at_end if at_end is not None
                                                            else listing.size]
            for (offset, kind, op), stop in zip(part, stops):
                offset, stop = max(offset, at), max(stop, at)
                low, high = (offset - at + start) // WORD, (stop - at + start) // WORD
                executions = counts[low] if kind == "op" and high > low else None
                if kind == "shared":
                    op = fragments.get(op, "shared:(C function)")
                regions.add(module, name, WORD * low, "cold" if kind == "rest" else kind, op,
                            counts, low, min(high, len(counts)), executions)
    save(args.out, regions, code, {
        "modules": len(loaded),
        "modules without a listing": len(unknown),
        "names of modules without a listing": " ".join(unknown),
        "functions": checked,
        "functions that do not match the listing": wrong,
    })


def functions_of(listing):
    """[(offset, label)] of the functions of a listing: the labels that come
    right before i_func_info."""
    offsets = sorted(offset for offset, kind, name in listing.regions
                     if kind == "op" and name.startswith("i_func_info_"))
    by_offset = {}
    for label, offset in listing.order:
        by_offset.setdefault(offset, label)
    return [(offset, by_offset.get(offset)) for offset in offsets]


# -- the report ----------------------------------------------------------------


class Families:
    """The groups of census/families.txt."""

    def __init__(self, path):
        self.names = []
        self.exact = {}
        self.patterns = []
        family = None
        for number, line in enumerate(Path(path).read_text().splitlines(), 1):
            line = line.partition("#")[0].strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]"):
                family = line[1:-1]
                self.names.append(family)
                continue
            side, *names = line.split()
            if family is None or side not in ("atomvm", "beam"):
                sys.exit(f"{path}:{number}: not a [family], and no names of atomvm or beam")
            for name in names:
                if any(c in name for c in "*?["):
                    self.patterns.append((side, name, family))
                elif self.exact.setdefault((side, name), family) != family:
                    sys.exit(f"{path}:{number}: {name} is in two families")
        self.cache = {}

    def of(self, side, name):
        """The family of an instruction, or None. Instructions that were
        compiled as one belong to the family of the first."""
        name = name.partition("&")[0]
        key = (side, name)
        if key not in self.cache:
            family = self.exact.get(key)
            if family is None:
                family = next((family for where, pattern, family in self.patterns
                               if where == side and fnmatch.fnmatchcase(name, pattern)), None)
            self.cache[key] = family
        return self.cache[key]


# Opcodes that BEAM's loader hardly ever turns into anything else. Both sides
# load the same .beam files of the compiler, which start with these letters, and
# compile the same files, so they should execute these equally often. That does
# not hold for the inference of types, which is left out: the two sides take a
# slightly different number of steps, probably because they go through the
# elements of a map in a different order.
SAME_MODULES = ("beam_", "cerl", "core_", "erl_lint", "sys_core_", "v3_core")
TYPE_MODULES = ("beam_bounds", "beam_call_types", "beam_ssa", "beam_ssa_type", "beam_types")
SAME_OPCODES = (
    ("call", ("i_call_f",)),
    ("call_only", ("i_call_only_f",)),
    ("call_last", ("i_call_last_ft", "move_call_last_ydft")),
    ("get_list", ("get_list_Sdd",)),
    ("is_map", ("is_map_fs",)),
    ("is_nonempty_list", ("is_nonempty_list_fS",)),
    ("put_tuple2", ("put_tuple2_SA",)),
    ("test_heap", ("test_heap_It",)),
    ("update_record", ("update_record_aIsdI", "update_record_in_place_IsdI")),
)


class Totals:
    def __init__(self):
        self.instructions = 0
        self.apart = 0
        self.executions = 0
        self.sites = 0

    def add(self, kind, instructions, executions):
        self.instructions += instructions
        if kind in ("cold", "shared"):
            self.apart += instructions
        if kind == "op":
            self.executions += executions
            self.sites += 1


class Side:
    """One of the two virtual machines in the report."""

    def __init__(self, side, prefix, families):
        self.names = defaultdict(Totals)
        self.families = defaultdict(Totals)
        self.unattributed = 0
        self.ungrouped = set()
        self.same = defaultdict(int)
        with gzip.open(f"{prefix}.regions.tsv.gz", "rt", newline="") as f:
            self.total = json.loads(f.readline()[2:])
            self.sampled = self.total.get("sampled", False)
            for row in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE, escapechar="\\"):
                name, kind = row["name"], row["kind"]
                instructions, executions = int(row["instructions"]), int(row["executions"])
                if name == "(unattributed)":
                    self.unattributed += instructions
                    continue
                if kind == "shared" and not name.startswith("shared:"):
                    name = "shared:" + name
                self.names[name].add(kind, instructions, executions)
                if (kind == "op" and row["module"].startswith(SAME_MODULES)
                        and row["module"] not in TYPE_MODULES):
                    self.same[name] += executions
                family = families.of(side, name)
                if family is None:
                    self.ungrouped.add(name)
                    family = "other"
                self.families[family].add(kind, instructions, executions)
        self.generated = self.total["generated"]


def short(name):
    """a&b&b&b as a&b*3"""
    parts = []
    for part in name.split("&"):
        if parts and parts[-1][0] == part:
            parts[-1][1] += 1
        else:
            parts.append([part, 1])
    return "&".join(part if count == 1 else f"{part}*{count}" for part, count in parts)


def per_execution(totals):
    return f"{totals.instructions / totals.executions:.1f}" if totals.executions else "-"


def billions(value):
    return f"{value / 1e9:.3f}"


def share(value, total):
    return f"{100 * value / total:.1f}%" if total else "-"


def family_table(atomvm, beam, families):
    gap = atomvm.generated - beam.generated
    names = [name for name in families.names if name != "other"]
    names.sort(key=lambda name: -atomvm.families[name].instructions)
    lines = [f"{'':<24}|{'AtomVM':^38} |{'BEAM':^38} |{'AtomVM/BEAM':^22}",
             f"{'family':<24}|{'instr. G':>10} {'share':>7} {'exec. M':>10} {'per ex.':>8} |"
             f"{'instr. G':>10} {'share':>7} {'exec. M':>10} {'per ex.':>8} |"
             f"{'ratio':>7} {'of the gap':>13}"]
    lines.append("-" * len(lines[1]))

    def side(totals, whole):
        return (f"{billions(totals.instructions):>10} {share(totals.instructions, whole):>7} "
                f"{totals.executions / 1e6:>10.2f} {per_execution(totals):>8}")

    def row(name, ours, theirs):
        ratio = f"{ours.instructions / theirs.instructions:.2f}x" if theirs.instructions else "-"
        lines.append(f"{name:<24}|{side(ours, atomvm.generated)} |{side(theirs, beam.generated)} |"
                     f"{ratio:>7} {share(ours.instructions - theirs.instructions, gap):>13}")

    for name in names + ["other"]:
        row(name, atomvm.families[name], beam.families[name])
    ours, theirs = Totals(), Totals()
    ours.instructions, theirs.instructions = atomvm.unattributed, beam.unattributed
    row("(unattributed)", ours, theirs)
    lines.append("-" * len(lines[1]))
    for totals, whole in ((ours, atomvm), (theirs, beam)):
        totals.instructions += sum(family.instructions for family in whole.families.values())
        totals.executions = sum(family.executions for family in whole.families.values())
    row("total", ours, theirs)
    for name, totals, whole in (("AtomVM", ours, atomvm), ("BEAM", theirs, beam)):
        if totals.instructions != whole.generated:
            lines.append(f"FAIL: {name}: the rows add up to {totals.instructions:,}, "
                         f"but {whole.generated:,} instructions were counted")
    return lines


def name_table(side, side_name, families, top):
    ordered = sorted(side.names.items(), key=lambda item: -item[1].instructions)
    width = max([len(short(name)) for name, _ in ordered[:top]] + [11])
    lines = [f"{'instruction':<{width}} {'instr. G':>10} {'share':>7} {'sum':>7} {'exec. M':>10} "
             f"{'per ex.':>8} {'apart':>7} {'sites':>8}  family"]
    lines.append("-" * len(lines[0]))
    running = 0
    for name, totals in ordered[:top]:
        running += totals.instructions
        family = families.of(side_name, name)
        lines.append(f"{short(name):<{width}} {billions(totals.instructions):>10} "
                     f"{share(totals.instructions, side.generated):>7} "
                     f"{share(running, side.generated):>7} {totals.executions / 1e6:>10.2f} "
                     f"{per_execution(totals):>8} {share(totals.apart, totals.instructions):>7} "
                     f"{totals.sites:>8}  {family or 'other (not in the file)'}")
    if len(ordered) > top:
        rest = side.generated - side.unattributed - running
        lines.append(f"{f'({len(ordered) - top} more)':<{width}} {billions(rest):>10} "
                     f"{share(rest, side.generated):>7}")
    return lines


def check_table(atomvm, beam):
    lines = [f"{'opcode':<18}{'AtomVM':>16}{'BEAM':>16}{'difference':>12}"]
    lines.append("-" * len(lines[0]))
    for opcode, names in SAME_OPCODES:
        ours, theirs = atomvm.same[opcode], sum(beam.same[name] for name in names)
        lines.append(f"{opcode:<18}{ours:>16,}{theirs:>16,}"
                     + (f"{100 * (ours / theirs - 1):>+11.2f}%" if theirs else f"{'-':>12}"))
    return lines


def profiled(path, column):
    """Billions of instructions in generated code of a column of the report of
    the profile step (perf_otp_erlc.py), or None."""
    lines = Path(path).read_text().splitlines()
    for i, line in enumerate(lines):
        if re.search(r"instructions[ ,(]+billions.*by where they are", line, re.IGNORECASE):
            # The difference from a variant is a column named "vs NAME".
            header = re.sub(r"\bvs \S+", "vs", lines[i + 2]).split()
            row = next(line for line in lines[i + 3:] if line.startswith("generated code"))
            values = row[len("generated code"):].split()
            return float(values[header.index(column)]) if column in header else None
    return None


def report(args):
    families = Families(args.families)
    if "other" not in families.names:
        families.names.append("other")
    atomvm = Side("atomvm", args.atomvm, families)
    beam = Side("beam", args.beam, families)
    sides = (("AtomVM", atomvm, args.variant), ("BEAM", beam, "beam"))

    print(f"Machine instructions executed in generated code, by BEAM opcode: {args.title}\n")
    print(f"{'billions':<24}{'AtomVM':>12}{'BEAM':>12}{'ratio':>9}")
    for label, ours, theirs in (
            ("generated code", atomvm.generated, beam.generated),
            ("all other code (1)", atomvm.total["outside"], beam.total["outside"])):
        print(f"{label:<24}{billions(ours):>12}{billions(theirs):>12}{ours / theirs:>8.2f}x")
    if args.profile and Path(args.profile).is_file():
        measured = [profiled(args.profile, column) for _, _, column in sides]
        if None not in measured:
            print(f"{'  by the profile step':<24}{measured[0]:>12.2f}{measured[1]:>12.2f}"
                  f"{measured[0] / measured[1]:>8.2f}x   (generated code, sampled)")
            for (name, side, _), value in zip(sides, measured):
                print(f"  {name}: {100 * (side.generated / 1e9 / value - 1):+.1f}% "
                      f"from what the profile step measured")
    print("(1) the C runtime and its libraries, without the kernel; that of BEAM also wrote the\n"
          "    listings this report is made from, so the two do not compare\n")
    for name, side, _ in sides:
        print(f"{name}: {share(side.unattributed, side.generated)} not attributed, "
              + ", ".join(f"{key}: {value}" for key, value in side.total.items()
                          if key not in ("generated", "outside", "sampled")
                          and value not in ("", 0)))
    print("\nBy family (census/families.txt). exec.: how often the opcodes were executed, without "
          "those\nthat needed no code of their own; per ex.: machine instructions for each, with "
          "the code\nout of line and the shared code that the opcodes used\n")
    print("\n".join(family_table(atomvm, beam, families)))
    print("\nCheck: executions in modules of the compiler that are the same .beam files on both "
          "sides\n")
    print("\n".join(check_table(atomvm, beam)))
    print("\nThe tables below have the shared code in rows of its own. apart: the part of the "
          "machine\ninstructions that is out of line or shared; sites: how many occurrences of "
          "the opcode were\nexecuted; a&b*2: opcodes a, b and b, compiled as one")
    for name, side, _ in sides:
        print(f"\n{name}, by instruction\n")
        print("\n".join(name_table(side, name.lower(), families, args.top)))
    for name, side, _ in sides:
        if side.ungrouped:
            print(f"\n{name}: not in census/families.txt, counted as other: "
                  + " ".join(sorted(side.ungrouped)))
    if args.tsv:
        with open(args.tsv, "w") as f:
            f.write("side\tfamily\tname\tinstructions\tinstructions_apart\texecutions\tsites\n")
            for name, side, _ in sides:
                for op, totals in sorted(side.names.items()):
                    family = families.of(name.lower(), op) or "other"
                    f.write(f"{name}\t{family}\t{op}\t{totals.instructions}\t{totals.apart}\t"
                            f"{totals.executions}\t{totals.sites}\n")


def print_modules(args):
    for module, chunk in archived_code(args.archive).items():
        if chunk is not None:
            print(module)


def print_arguments(args):
    app = json.loads(Path(args.results).read_text())["apps"][args.app]
    for argument in app["inc"] + app["files"]:
        print(Path(argument).resolve() if Path(argument).exists() else argument)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("modules", help="list the modules with native code of an archive")
    p.add_argument("--archive", required=True)
    p = sub.add_parser("arguments", help="list the options and files of a benchmark for erlc")
    p.add_argument("--results", required=True, help="bench_otp_ab.py --save-json output")
    p.add_argument("--app", required=True)
    p = sub.add_parser("atomvm", help="attribute what AtomVM executed")
    p.add_argument("--archive", required=True, help="the archive that ran")
    p.add_argument("--beams", required=True, help="modules precompiled by census_recorder")
    p.add_argument("--tables", required=True, help="tables written by census_recorder")
    p.add_argument("--native-map", required=True, help="what AVM_DEBUG_NATIVE_MAP=1 printed")
    p.add_argument("--blocks", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("beam", help="attribute what BEAM executed")
    p.add_argument("--listings", required=True, help="directory of the +JDdump listings")
    p.add_argument("--instructions", required=True, help="names given by erts_debug:instructions()")
    p.add_argument("--perf-map", required=True)
    p.add_argument("--blocks", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("report", help="compare both")
    p.add_argument("--atomvm", required=True)
    p.add_argument("--beam", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--families", default=HERE / "census" / "families.txt")
    p.add_argument("--profile", help="generated-APP.txt of the profile step")
    p.add_argument("--variant", default="", help="its column that has this AtomVM")
    p.add_argument("--top", type=int, default=80)
    p.add_argument("--tsv", help="write every instruction to this file")
    args = ap.parse_args()
    {"modules": print_modules, "arguments": print_arguments, "atomvm": attribute_atomvm,
     "beam": attribute_beam, "report": report}[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
