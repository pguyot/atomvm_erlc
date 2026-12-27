#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare what each BEAM opcode costs in the generated code of one build of the
# AtomVM erlc on two processors: how many machine instructions, exactly, and for
# how many executions. ab_census.py compares AtomVM with BEAM, on aarch64.
#
#   ab_opcodes.py attribute --arch ARCH --archive erlc-NAME.avm --beams DIR
#                           --tables DIR --blocks NAME.blocks.tsv.gz --out FILE
#   ab_opcodes.py join FILE FILE [--top N] [--families FILE] [--tsv FILE]
#
# attribute gives the instructions that ab_instructions.py counted (--save-blocks)
# to the opcodes they were generated for, with the tables that
# ab_opcode_tables.sh makes. It is checked that these describe the code that ran.
#
# A block that was counted goes on until an instruction that branches, so it can
# have the code of several opcodes. To divide it, one has to know where each
# instruction begins. On aarch64 they all have 4 bytes. On x86_64 the code is
# disassembled for that, with $OBJDUMP (default: objdump) from GNU binutils.
# "lost" are the instructions of blocks that do not fit the disassembled code.
#
# join compares both processors place by place: an occurrence of an opcode in a
# module is known by where it is in the bytecode, which is the same for both. A
# backend can translate several opcodes as one, and the other one translate them
# separately. They are taken together then, on both sides, and have the names of
# all: allocate&move&move.

import argparse
import array
import bisect
import csv
import gzip
import json
import os
import struct
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import ab_census
import native_symbols

GIGA = 1e9
MEGA = 1e6
MACHINES = {"x86_64": "i386:x86-64"}
# As long as the longest instruction of x86_64
PADDING = 15
FIELDS = ("module", "kind", "name", "position", "offset", "size", "instructions", "executions")


# -- attribute -----------------------------------------------------------------


def instruction_starts(code, arch, known):
    """([offset of every machine instruction of some code], {offsets that have no
    valid one}). known: offsets where an instruction begins for sure.

    On x86_64 there are also data in the code, the word after a tail call for
    example, and what follows them would not be read right. But that does not
    follow in the execution: it is known. So the disassembler gets the code with
    enough one byte instructions before each known offset to be in step there."""
    if arch == "aarch64":
        return list(range(0, len(code), 4)), set()
    pieces = sorted({0, *known})
    ends = pieces[1:] + [len(code)]
    moved = [start + PADDING * i for i, start in enumerate(pieces)]
    with tempfile.NamedTemporaryFile(suffix=".bin") as f:
        for start, end in zip(pieces, ends):
            f.write(code[start:end] + b"\x90" * PADDING)
        f.flush()
        listing = subprocess.run(
            [os.environ.get("OBJDUMP", "objdump"), "-D", "-b", "binary", "-m", MACHINES[arch],
             "--no-show-raw-insn", "-w", "-z", f.name],
            stdout=subprocess.PIPE, text=True, check=True).stdout
    starts, invalid, piece = [], set(), 0
    for line in listing.splitlines():
        text, colon, rest = line.partition(":\t")
        if not colon:
            continue
        at = int(text, 16)
        while piece + 1 < len(moved) and moved[piece + 1] <= at:
            piece += 1
        offset = at - PADDING * piece
        if offset < ends[piece]:
            starts.append(offset)
            if "(bad)" in rest:
                invalid.add(offset)
    return starts, invalid


def branch_target(code, starts, end, arch):
    """Where the unconditional branch that ends at an offset goes, or None."""
    at = bisect.bisect_left(starts, end) - 1
    if at < 0:
        return None, None
    start = starts[at]
    if arch == "aarch64":
        return at, ab_census.branch_target(code, start)
    if code[start] == 0xE9 and end == start + 5:
        return at, end + struct.unpack_from("<i", code, start + 1)[0]
    if code[start] == 0xEB and end == start + 2:
        return at, end + struct.unpack_from("<b", code, start + 1)[0]
    return at, None


def read_blocks(path):
    """{module: [(offset, instructions, executions)]}"""
    blocks = defaultdict(list)
    with gzip.open(path, "rt") as f:
        next(f)
        for line in f:
            module, *numbers = line.rstrip("\n").split("\t")
            blocks[module].append(tuple(map(int, numbers)))
    return blocks


def executions_of(blocks, starts, invalid):
    """How often each instruction was executed, and how many instructions are in
    blocks that do not fit the code."""
    changes = array.array("q", bytes(8 * (len(starts) + 1)))
    lost = 0
    for offset, instructions, executions in blocks:
        first = bisect.bisect_left(starts, offset)
        last = first + instructions
        if (first == len(starts) or starts[first] != offset or last > len(starts)
                or not invalid.isdisjoint(starts[first:last])):
            lost += instructions * executions
            continue
        changes[first] += executions
        changes[last] -= executions
    count, counts = 0, []
    for change in changes[:-1]:
        count += change
        counts.append(count)
    return counts, lost


def read_table(path):
    """([(offset, kind, name, position or offset of the owner)], [(end of a
    branch, target)])"""
    regions, reused = [], []
    for line in Path(path).read_text().splitlines()[1:]:
        kind, offset, *rest = line.split(" ")
        if kind == "reuse":
            reused.append((int(offset), int(rest[0])))
        elif kind == "table":
            regions.append((int(offset), "frame", "(jump table)", None))
        elif kind == "end":
            regions.append((int(offset), "frame", "(end)", None))
        else:
            regions.append((int(offset), kind, rest[0], int(rest[1]) if len(rest) > 1 else None))
    return regions, reused


def attribute_module(module, args, code, blocks):
    """[row of the output], and the number of instructions that are lost."""
    regions, reused = read_table(Path(args.tables) / f"{module}.txt")
    starts, invalid = instruction_starts(
        code, args.arch, [offset for offset, *_ in regions + blocks if offset < len(code)])
    counts, lost = executions_of(blocks, starts, invalid)

    branches = defaultdict(int)
    for branch_end, target in reused:
        # The backend may have reasons to branch elsewhere, or not at all.
        at, goes_to = branch_target(code, starts, branch_end, args.arch)
        if goes_to == target:
            branches[target] += counts[at]

    rows, position_at = [], {}
    for (offset, kind, name, extra), (stop, *_) in zip(regions, regions[1:] + [(len(code),)]):
        first, last = bisect.bisect_left(starts, offset), bisect.bisect_left(starts, stop)
        instructions = sum(counts[first:last])
        executions, position = "", ""
        if kind == "op":
            # An instruction without code has the offset of the one after it.
            position_at[offset, name] = position = extra
            if last > first:
                # Code the compiler emitted once for several instructions is
                # also entered by a branch from the others.
                executions = counts[first] - branches[offset]
        elif kind == "cold":
            position = position_at[extra, name]
        if kind == "op" or instructions:
            rows.append((module, kind, name, position, offset, stop - offset, instructions,
                         executions))
    return rows, lost


def attribute(args):
    archived = ab_census.archived_code(args.archive)
    blocks = read_blocks(args.blocks)
    total = {"arch": args.arch, "modules": len(blocks), "generated": 0, "lost": 0,
             "modules without a table": []}
    everything = []
    for module in sorted(blocks):
        executed = sum(n * executions for _, n, executions in blocks[module])
        total["generated"] += executed
        table, beam = Path(args.tables) / f"{module}.txt", Path(args.beams) / f"{module}.beam"
        if not table.is_file() or ab_census.native_code(beam) != archived.get(module):
            total["modules without a table"].append(module)
            everything.append((module, "frame", "(unattributed)", "", 0, 0, executed, ""))
            continue
        code = native_symbols._native_code(archived[module], args.arch)[1]
        rows, lost = attribute_module(module, args, code, blocks[module])
        total["lost"] += lost
        everything += rows
        if lost:
            everything.append((module, "frame", "(unattributed)", "", 0, 0, lost, ""))
    attributed = sum(row[6] for row in everything)
    if attributed != total["generated"]:
        sys.exit(f"FAIL: {attributed:,} instructions were attributed, but {total['generated']:,} "
                 "were counted")
    with gzip.open(args.out, "wt", newline="") as f:
        f.write("# " + json.dumps(total) + "\n")
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(everything)
    without = total.pop("modules without a table")
    for key, value in total.items():
        print(f"  {key}: {value:,}" if isinstance(value, int) else f"  {key}: {value}")
    print(f"  modules without a table: {' '.join(without) or 'none'}")


# -- join ----------------------------------------------------------------------


class Cost:
    """What an opcode costs on both processors."""

    def __init__(self):
        self.instructions = [0, 0]
        self.apart = [0, 0]
        self.executions = [0, 0]
        self.sites = 0

    def add(self, other):
        for side in (0, 1):
            self.instructions[side] += other.instructions[side]
            self.apart[side] += other.apart[side]
            self.executions[side] += other.executions[side]
        self.sites += other.sites

    def difference(self):
        return self.instructions[0] - self.instructions[1]

    def each(self, side):
        return self.instructions[side] / self.executions[side] if self.executions[side] else None


def read_rows(path):
    """(what is known about all of it, {module: [row]})"""
    modules = defaultdict(list)
    with gzip.open(path, "rt", newline="") as f:
        total = json.loads(f.readline()[2:])
        for row in csv.DictReader(f, delimiter="\t"):
            for field in ("position", "instructions", "executions"):
                row[field] = int(row[field]) if row[field] else None
            modules[row["module"]].append(row)
    return total, modules


def join_module(sides, costs):
    """Add the costs of a module to {(kind, name): Cost}."""
    opcodes = [{row["position"]: row for row in rows if row["kind"] == "op"} for rows in sides]
    # The size of what is left of the bytecode decreases.
    common = sorted(opcodes[0].keys() & opcodes[1].keys())
    names = [defaultdict(list), defaultdict(list)]
    places = defaultdict(Cost)

    def place_of(position):
        """The last place at or before a position where both have an opcode."""
        at = bisect.bisect_left(common, position)
        return common[at] if at < len(common) else None

    for side, rows in enumerate(sides):
        for position in sorted(opcodes[side], reverse=True):
            row, place = opcodes[side][position], place_of(position)
            cost = places[place]
            # Those of the first opcode that has code.
            if row["executions"] is not None and not names[side][place, "ran"]:
                names[side][place, "ran"].append(True)
                cost.executions[side] = row["executions"]
            names[side][place].append(row["name"])
        for row in rows:
            if row["kind"] in ("op", "cold"):
                cost = places[place_of(row["position"])]
                cost.instructions[side] += row["instructions"]
                if row["kind"] == "cold":
                    cost.apart[side] += row["instructions"]
            elif row["instructions"]:
                kind = "shared" if row["kind"] == "shared" else "frame"
                name = f"shared:{row['name']}" if kind == "shared" else row["name"]
                costs[kind, name].instructions[side] += row["instructions"]
    differ = 0
    for place, cost in places.items():
        both = ["&".join(names[side][place]) for side in (0, 1)]
        if both[0] != both[1]:
            differ += 1
        if any(cost.instructions):
            cost.sites = 1
            costs["op", both[0]].add(cost)
    return differ


def table(costs, arches, label, top=None):
    """Lines of a table. costs is [(name, Cost)]."""
    ordered = sorted(costs, key=lambda item: -abs(item[1].difference()))
    shown = ordered[:top]
    width = max([len(name) for name, _ in shown] + [len(label), 20])
    above = (f"{'':<{width}}  {'instructions, G':^31}  {'executions, M':^20}  "
             f"{'per execution':^27}  {'apart, G':^15}")
    header = (f"{label:<{width}}  {arches[0]:>9}  {arches[1]:>9}  {'more':>9}  "
              f"{arches[0]:>9}  {arches[1]:>9}  {arches[0]:>8}  {arches[1]:>8}  {'more':>7}  "
              f"{arches[0]:>7} {arches[1]:>7}  {'sites':>7}")
    lines = [above.rstrip(), header, "-" * len(header)]

    def line(name, cost):
        each = [cost.each(0), cost.each(1)]
        text = [f"{value:.2f}" if value is not None else "-" for value in each]
        more = f"{each[0] - each[1]:+.2f}" if None not in each else "-"
        return (f"{name:<{width}}  {cost.instructions[0] / GIGA:9.3f}  "
                f"{cost.instructions[1] / GIGA:9.3f}  {cost.difference() / GIGA:+9.3f}  "
                f"{cost.executions[0] / MEGA:9.2f}  {cost.executions[1] / MEGA:9.2f}  "
                f"{text[0]:>8}  {text[1]:>8}  {more:>7}  "
                f"{cost.apart[0] / GIGA:7.3f} {cost.apart[1] / GIGA:7.3f}  {cost.sites:7}")

    lines += [line(name, cost) for name, cost in shown]
    rest = Cost()
    for _, cost in ordered[len(shown):]:
        rest.add(cost)
    if ordered[len(shown):]:
        lines.append(line(f"({len(ordered) - len(shown)} more)", rest))
    whole = Cost()
    for _, cost in ordered:
        whole.add(cost)
    lines += ["-" * len(header), line("total", whole)]
    return lines, whole


def join(args):
    try:
        (first, x), (second, y) = (read_rows(path) for path in args.files)
    except (OSError, ValueError, LookupError) as error:
        sys.exit(f"there is nothing to compare: {error}")
    arches = [first["arch"], second["arch"]]
    families = ab_census.Families(args.families)
    costs, notes = defaultdict(Cost), []
    for module in sorted(x.keys() | y.keys()):
        sides = [x.get(module, []), y.get(module, [])]
        if not all(any(row["kind"] == "op" for row in rows) for rows in sides):
            for side, rows in enumerate(sides):
                instructions = sum(row["instructions"] for row in rows)
                costs["frame", "(only on one side)"].instructions[side] += instructions
            notes.append(f"{module}: known on one side only")
            continue
        differ = join_module(sides, costs)
        if differ:
            notes.append(f"{module}: {differ} places with other opcodes: not the same bytecode")

    print(f"Machine instructions executed in generated code, by BEAM opcode, on {arches[0]} and "
          f"{arches[1]}")
    for total in (first, second):
        print(f"{total['arch']}: {total['generated']:,} instructions in {total['modules']} "
              f"modules, {total['lost']:,} in blocks that do not fit the code, modules without a "
              f"table: {' '.join(total['modules without a table']) or 'none'}")
    print("\n".join(notes))
    print("Executions are those of the opcode, instructions those of its code and of its blocks "
          "out of\nline, which are in \"apart\" too. What generated code calls in C is not in "
          "them.\nopcode&opcode: translated together by one of the backends, compared together.\n")

    named = [(name, cost) for (_, name), cost in costs.items()]
    by_family, by_first = defaultdict(Cost), defaultdict(Cost)
    for name, cost in named:
        by_family[families.of("atomvm", name) or name].add(cost)
        by_first[name.partition("&")[0]].add(cost)
    lines, whole = table(list(by_family.items()), arches, "family")
    print("\n".join(lines))
    for side, total in enumerate((first, second)):
        if whole.instructions[side] != total["generated"]:
            print(f"FAIL: {arches[side]}: the rows add up to {whole.instructions[side]:,}")
    print("\nBY THE FIRST OPCODE\n")
    print("\n".join(table(list(by_first.items()), arches, "opcode", args.top)[0]))
    print("\nBY ALL OPCODES THAT ARE TRANSLATED TOGETHER\n")
    print("\n".join(table([(ab_census.short(name), cost) for name, cost in named], arches,
                          "opcodes", args.top)[0]))

    if args.tsv:
        with open(args.tsv, "w") as f:
            f.write("family\topcodes\t" + "\t".join(
                f"{what}_{arch}" for what in ("instructions", "apart", "executions")
                for arch in arches) + "\tsites\n")
            for name, cost in sorted(named, key=lambda item: -abs(item[1].difference())):
                f.write("\t".join(str(field) for field in (
                    families.of("atomvm", name) or "", name, *cost.instructions, *cost.apart,
                    *cost.executions, cost.sites)) + "\n")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("attribute", help="give the instructions of a count to the opcodes")
    p.add_argument("--arch", required=True, choices=sorted(native_symbols.ARCHITECTURES))
    p.add_argument("--archive", required=True, help="the archive that ran")
    p.add_argument("--beams", required=True, help="modules precompiled by census_recorder")
    p.add_argument("--tables", required=True, help="tables written by census_recorder")
    p.add_argument("--blocks", required=True, help="written by ab_instructions.py --save-blocks")
    p.add_argument("--out", required=True)
    p = sub.add_parser("join", help="compare two outputs of attribute")
    p.add_argument("files", nargs=2, metavar="FILE")
    p.add_argument("--top", type=int, default=60)
    p.add_argument("--families", default=ab_census.HERE / "census" / "families.txt")
    p.add_argument("--tsv", help="write every row to this file")
    args = ap.parse_args()
    {"attribute": attribute, "join": join}[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
