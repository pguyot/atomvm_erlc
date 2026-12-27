#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare where one build of the AtomVM erlc executes its instructions on two
# processors, from the counts that ab_instructions.py made on each of them while
# it compiled the same application.
#
# Usage: ab_join_functions.py DIR DIR [--variant NAME] [--top N] [--tsv FILE]
#
# A DIR has the instructions.json and the instructions/ that a job of the A/B
# experiment wrote. The difference is what the first one, x86_64, executes more
# than the second one, aarch64.
#
# The C functions are joined by the names they have in the source. The compiler
# makes clones of some, foo.constprop.0 or foo.part.0: they are one function
# here. So are functions of which the compiler has seen that they are the same,
# and the versions of memcpy() and the like for different processors.
#
# For each function the difference has two parts, that add up to it:
#
#   more entries      the additional entries, with the instructions that an entry
#                     takes on the first processor. This is what an inline path in
#                     generated code can save, when the function is a primitive and
#                     the other processor has this path
#   more per entry    the entries of the second processor, with the additional
#                     instructions of each. This is how the compiler translates the
#                     function for each processor, and what it inlines in it
#
# "-" is a function that does not exist: the compiler has inlined it everywhere,
# so what it does is in the counts of its callers. Its row says nothing about how
# often it is used on each processor. This never happens to a primitive.

import argparse
import gzip
import json
import sys
from pathlib import Path

import ab_instructions
import runtime_symbols

GIGA = 1e9
MEGA = 1e6


class Side:
    """What was counted on one processor."""

    def __init__(self, directory, variant):
        directory = Path(directory)
        results = json.loads((directory / "instructions.json").read_text())
        self.arch = results["arch"]
        self.variant = variant or results["reference"]
        self.work = (results["app"], [Path(file).name for file in results["files"]],
                     results["schedulers"])
        runs = [run for run in results["runs"]
                if run["variant"] == self.variant and run["run"] == 1]
        if not runs:
            raise ValueError(f"{directory}: {self.variant} was not counted")
        self.counts = runs[0]["counts"]
        self.functions = []
        path = directory / "instructions" / f"{self.variant}.functions.tsv.gz"
        with gzip.open(path, "rt") as f:
            next(f)
            for line in f:
                names, primitive, instructions, entries = line.rstrip("\n").split("\t")
                self.functions.append((names.split(" "), primitive == "1", int(instructions),
                                       int(entries)))
        if not self.functions:
            raise ValueError(f"{path} has no functions")


class Row:
    """A function of the source on both processors."""

    def __init__(self):
        self.name = None
        self.most = -1
        self.primitive = False
        self.exists = [False, False]
        self.instructions = [0, 0]
        # Entries of the function and of what is only a part of it.
        self.whole = [0, 0]
        self.partial = [0, 0]

    def add(self, side, names, primitive, instructions, entries):
        partial = all(runtime_symbols.is_partial(name) for name in names)
        self.exists[side] = True
        self.primitive = self.primitive or primitive
        self.instructions[side] += instructions
        if partial:
            self.partial[side] += entries
        else:
            self.whole[side] += entries
        if instructions > self.most:
            self.most = instructions
            self.name = runtime_symbols.main_name(
                [runtime_symbols.source_name(name) for name in names])

    def entries(self, side):
        # The entries of foo.part.0 come from foo, unless foo was inlined.
        return self.whole[side] or self.partial[side]

    def each(self, side):
        return self.instructions[side] / self.entries(side) if self.entries(side) else 0.0

    def difference(self):
        return self.instructions[0] - self.instructions[1]

    def more_entries(self):
        if not self.entries(0) or not self.entries(1):
            # Without entries on one side, all is because of the entries.
            return self.difference()
        return (self.entries(0) - self.entries(1)) * self.each(0)

    def more_each(self):
        return self.difference() - self.more_entries()


def join(sides):
    """[Row], one for each set of functions that share a name in the source."""
    parent = {}

    def find(name):
        while parent.setdefault(name, name) != name:
            name = parent[name]
        return name

    for side in sides:
        for names, *_ in side.functions:
            first = find(runtime_symbols.source_name(names[0]))
            for name in names[1:]:
                parent[find(runtime_symbols.source_name(name))] = first
    rows = {}
    for at, side in enumerate(sides):
        for names, *counts in side.functions:
            row = rows.setdefault(find(runtime_symbols.source_name(names[0])), Row())
            row.add(at, names, *counts)
    return list(rows.values())


def parts_table(sides):
    names = [side.arch for side in sides]
    header = f"{'instructions, G':<{28}}" + "".join(f"  {name:>9}" for name in names)
    header += f"  {'difference':>10}  {'':>8}"
    lines = [header.rstrip(), "-" * len(header.rstrip())]
    for part, text in ab_instructions.PARTS:
        a, b = (side.counts.get(part) for side in sides)
        if a is None or b is None:
            continue
        percent = f"{100 * (a / b - 1):+.1f}%" if b else "new"
        lines.append(f"{text:<28}  {a / GIGA:9.3f}  {b / GIGA:9.3f}  {(a - b) / GIGA:+10.3f}"
                     f"  {percent:>8}")
    return lines


def functions_table(sides, rows):
    names = [side.arch for side in sides]
    head = [("instructions, G", 31), ("entries, M", 33), ("per entry", 20),
            ("difference, G", 25)]
    above = "  ".join(f"{text:^{width}}" for text, width in head).rstrip()
    header = (f"{names[0]:>9}  {names[1]:>9}  {'more':>9}  "
              f"{names[0]:>10}  {names[1]:>10}  {'more':>9}  "
              f"{names[0]:>9}  {names[1]:>9}  "
              f"{'more entries':>12}  {'per entry':>11}  function, * is a primitive")
    lines = [above, header, "-" * len(header)]

    def cell(row, side, value, width):
        return f"{value:{width}}" if row.exists[side] else f"{'-':>{width.split('.')[0]}}"

    for row in rows:
        entries = [row.entries(0), row.entries(1)]
        lines.append(
            f"{cell(row, 0, row.instructions[0] / GIGA, '9.3f')}  "
            f"{cell(row, 1, row.instructions[1] / GIGA, '9.3f')}  "
            f"{row.difference() / GIGA:+9.3f}  "
            f"{cell(row, 0, entries[0] / MEGA, '10.3f')}  "
            f"{cell(row, 1, entries[1] / MEGA, '10.3f')}  "
            f"{(entries[0] - entries[1]) / MEGA:+9.3f}  "
            f"{cell(row, 0, row.each(0), '9.1f')}  {cell(row, 1, row.each(1), '9.1f')}  "
            f"{row.more_entries() / GIGA:+12.3f}  {row.more_each() / GIGA:+11.3f}  "
            f"{row.name}{' *' if row.primitive else ''}")
    return lines


def sums(sides, rows):
    """What the rows say together, by kind of function."""
    kinds = [("primitives", [row for row in rows if row.primitive]),
             ("others that exist on both", [row for row in rows
                                            if not row.primitive and all(row.exists)]),
             ("others that exist on one", [row for row in rows
                                           if not row.primitive and not all(row.exists)])]
    header = (f"{'C functions':<27}  {sides[0].arch + ', G':>12}  {sides[1].arch + ', G':>12}  "
              f"{'difference':>10}  {'more entries':>12}  {'per entry':>9}  entries, M")
    lines = [header, "-" * (len(header) + 10)]
    for text, some in kinds:
        lines.append(f"{text:<27}  {sum(row.instructions[0] for row in some) / GIGA:12.3f}  "
                     f"{sum(row.instructions[1] for row in some) / GIGA:12.3f}  "
                     f"{sum(row.difference() for row in some) / GIGA:+10.3f}  "
                     f"{sum(row.more_entries() for row in some) / GIGA:+12.3f}  "
                     f"{sum(row.more_each() for row in some) / GIGA:+9.3f}  "
                     f"{sum(row.entries(0) for row in some) / MEGA:.1f} and "
                     f"{sum(row.entries(1) for row in some) / MEGA:.1f}")
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("directories", nargs=2, metavar="DIR")
    ap.add_argument("--variant", help="default: the reference")
    ap.add_argument("--top", type=int, default=60, help="rows of each table (default: 60)")
    ap.add_argument("--tsv", help="write the row of every function to this file")
    args = ap.parse_args()
    try:
        sides = [Side(directory, args.variant) for directory in args.directories]
    except (OSError, ValueError, LookupError) as error:
        sys.exit(f"there is nothing to compare: {error}")

    rows = join(sides)
    x, y = sides
    print(f"{x.variant}, {x.work[0]}: one batched compile of {len(x.work[1])} files, "
          f"schedulers: {x.work[2]}")
    if x.work != y.work:
        print(f"NOT THE SAME WORK: on {y.arch}, {len(y.work[1])} files of {y.work[0]}, "
              f"schedulers: {y.work[2]}")
    print()
    print("\n".join(parts_table(sides)))
    print()
    print("\n".join(sums(sides, rows)))

    ran = [row for row in rows if any(row.instructions)]
    by_size = sorted(ran, key=lambda row: -abs(row.difference()))
    print(f"\nTHE LARGEST DIFFERENCES, {min(args.top, len(ran))} of {len(ran)} functions\n")
    print("\n".join(functions_table(sides, by_size[:args.top])))
    by_entries = sorted((row for row in ran if row.primitive),
                        key=lambda row: -abs(row.more_entries()))
    print("\nPRIMITIVES, by the instructions of the additional entries (what they call is not "
          "in it)\n")
    print("\n".join(functions_table(sides, by_entries[:args.top])))

    if args.tsv:
        with open(args.tsv, "w") as f:
            f.write("function\tprimitive\t" + "\t".join(
                f"{what}_{side.arch}" for what in ("exists", "instructions", "entries")
                for side in sides) + "\tmore_entries\tmore_per_entry\n")
            for row in by_size:
                f.write("\t".join(str(field) for field in (
                    row.name, int(row.primitive), int(row.exists[0]), int(row.exists[1]),
                    *row.instructions, row.entries(0), row.entries(1),
                    round(row.more_entries()), round(row.more_each()))) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
