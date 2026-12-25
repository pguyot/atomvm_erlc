#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare how many times each C function of the runtime was called by the
# variants of the A/B experiment while they compiled the same files.
#
# Usage: ab_runtime_calls.py NAME=FILE [NAME=FILE ...] [--top N] [--tsv FILE]
#
# The files are those ab_count_calls.sh writes, the first one is the
# reference's. Functions are ranked by the variant that calls them most, so
# that one an experiment stopped calling stays in the table. --tsv has all of
# them.
#
# These are counts, not samples: apart from what depends on the scheduling
# (signals, wakeups), two runs of one variant give the same numbers.

import argparse
import re
import sys
from pathlib import Path

import ab_variants

SOURCE = re.compile(r"(\S+): +\d+ functions ran, \d+ calls in all")
CALLS = re.compile(r"\s*(\d+)  (\S+)")


def read(path):
    """({(source, function): calls}, {source}, [comment]) of a file."""
    calls, sources, comments = {}, set(), []
    source = None
    for line in Path(path).read_text().splitlines():
        if line.startswith("# "):
            comments.append(line[2:])
            continue
        match = SOURCE.fullmatch(line)
        if match:
            source = match.group(1)
            sources.add(source)
            continue
        match = CALLS.fullmatch(line)
        if match and source:
            calls[(source, match.group(2))] = int(match.group(1))
    return calls, sources, comments


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("counts", nargs="+", metavar="NAME=FILE")
    ap.add_argument("--top", type=int, default=60)
    ap.add_argument("--tsv", help="write the count of every function to this file")
    args = ap.parse_args()

    names, calls, sources = [], {}, {}
    notes, compiled = [], {}
    for spec in args.counts:
        name, _, path = spec.partition("=")
        names.append(name)
        try:
            calls[name], sources[name], comments = read(path)
        except OSError as exc:
            calls[name], sources[name], comments = {}, set(), []
            notes.append(f"{name}: no counts ({exc.strerror})")
            continue
        notes += [f"{name}: {comment}" for comment in comments]
        compiled[name] = [comment for comment in comments if comment.startswith("compiled:")]
        if any(comment.startswith("instrumentation: single (") or
               comment.startswith("instrumentation: single-edges (") for comment in comments):
            notes.append(f"{name}: these counters are not atomic, the counts are too low "
                         "by an unknown amount")
    for name, files in compiled.items():
        if files != compiled.get(names[0], files):
            notes.append(f"NOT COMPARABLE: {name} did not compile as many files as {names[0]}")

    known = sorted(set().union(*sources.values()))
    if not known:
        print("\n".join(notes + ["", "no variant was counted"]))
        return 1

    def row(keys):
        """Calls of a set of functions, None for a variant that has no count."""
        keys = list(keys)
        return {name: sum(calls[name].get(key, 0) for key in keys)
                if all(key[0] in sources[name] for key in keys) else None
                for name in names}

    functions = {key: row([key]) for key in set().union(*calls.values())}
    ranked = sorted(functions.items(), key=lambda item: (
        -max(value or 0 for value in item[1].values()), item[0]))

    print("\n".join(notes))
    print()
    rows = [(f"all of {source}", row(key for key in functions if key[0] == source))
            for source in known]
    rows += [(f"{function} ({source})", values)
             for (source, function), values in ranked[:args.top]]
    print("\n".join(ab_variants.table("calls", names, names[0], rows, "{:,}".format)))
    if len(ranked) > args.top:
        print(f"\nthe {args.top} most called of {len(ranked)} functions")

    if args.tsv:
        with open(args.tsv, "w") as f:
            print("source", "function", *names, sep="\t", file=f)
            for (source, function), values in ranked:
                print(source, function,
                      *("" if values[name] is None else values[name] for name in names),
                      sep="\t", file=f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
