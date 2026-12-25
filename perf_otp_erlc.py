#!/usr/bin/env python3
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Profile BEAM's erlc and builds of the AtomVM erlc with Linux perf, on the
# file lists bench_otp_ab.py timed (its --save-json output), so both compilers
# do exactly the work the benchmark measured.
#
# Two things are collected per application:
#
#   perf stat    instructions, cycles and branch misses of the whole run. A
#                virtual machine without a PMU reports these as "not
#                supported"; the table then only has the task clock.
#   perf record  a flat profile by symbol, without call graphs: the AtomVM
#                binary is static and built without frame pointers, so a call
#                graph would be wrong more often than not. Where there is a
#                PMU, a second profile samples instructions instead of time,
#                to tell how many of them are in generated code, and where.
#
# Both virtual machines run Erlang functions as native code in anonymous
# memory, which perf cannot name by itself. BEAM is started with +JPperf map,
# which makes it write the map perf reads. For AtomVM the map is written here,
# from the archive of precompiled modules (--archive, see native_symbols.py)
# and the addresses the runtime prints under AVM_DEBUG_NATIVE_MAP=1. With both,
# generated-APP.txt compares the two compilers function by function, and
# functions-APP.tsv has every function that was sampled.
#
# That table is about where AtomVM is behind BEAM. With --ab it is about where
# the variants differ instead: the tables give every variant's difference from
# the first one, and have a row for the fallbacks the JIT compiler emits out of
# line. Variants that do not share an archive need one --archive NAME=PATH each.
#
# Usage: perf_otp_erlc.py --results FILE --variant NAME=PATH [...]
#                         [--archive [NAME=]erlc.avm ... --arch x86_64|aarch64]
#                         [--perf PATH] [--beam-erlc PATH] [--out DIR] [--ab]
#                         [--stat-apps "a b"] [--record-apps "a b"]

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import ab_variants
import native_symbols

EVENTS = ["task-clock", "cycles", "instructions", "branches", "branch-misses",
          "cache-references", "cache-misses"]


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", required=True, help="bench_otp_ab.py --save-json output")
    ap.add_argument("--perf", default=shutil.which("perf") or "perf")
    ap.add_argument("--beam-erlc", default=shutil.which("erlc"))
    ap.add_argument("--variant", action="append", default=[], metavar="NAME=PATH")
    ap.add_argument("--archive", action="append", default=[], metavar="[NAME=]PATH",
                    help="erlc.avm, to name AtomVM's generated code: the one all the "
                         "variants were built with, or with NAME= that of one variant")
    ap.add_argument("--arch", choices=sorted(native_symbols.ARCHITECTURES))
    ap.add_argument("--out", default="perf")
    ap.add_argument("--stat-apps", default="kernel stdlib")
    ap.add_argument("--record-apps", default="stdlib")
    ap.add_argument("--frequency", type=int, default=999)
    ap.add_argument("--period", type=int, default=5000000,
                    help="instructions between two samples of the instruction profile")
    ap.add_argument("--top", type=int, default=40, help="rows per table")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--ab", action="store_true",
                    help="compare the variants with the first one instead of with BEAM")
    args = ap.parse_args()
    args.compilers = [("beam", args.beam_erlc)]
    for spec in args.variant:
        name, _, path = spec.partition("=")
        args.compilers.append((name, os.path.abspath(path)))
    variants = [name for name, _ in args.compilers[1:]]
    args.archives = {}
    for spec in args.archive:
        name, _, path = spec.partition("=")
        if path and name in variants:
            args.archives[name] = path
        else:
            args.archives.update(dict.fromkeys(variants, spec))
    return args


def run(cmd, timeout, env=None, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
    """Run cmd; return its exit status, or None if it could not finish."""
    try:
        return subprocess.run(cmd, stdout=stdout, stderr=stderr,
                              timeout=timeout, env=env).returncode
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"  could not run {cmd[0]} {cmd[1]}: {exc}", flush=True)
        return None


def number(text):
    try:
        return float(text)
    except ValueError:
        return None


def perf_stat(args, name, erlc, app, spec):
    """Counters of one batched compile, as {event: value}."""
    csv = Path(args.out) / f"stat-{app}-{name}.csv"
    with tempfile.TemporaryDirectory() as out:
        cmd = [args.perf, "stat", "-x", ",", "-o", str(csv), "-e", ",".join(EVENTS),
               "--", erlc, "-o", out] + spec["inc"] + spec["files"]
        run(cmd, args.timeout)
    counters = {}
    if not csv.is_file():
        return counters
    for line in csv.read_text().splitlines():
        fields = line.split(",")
        if len(fields) < 3 or line.startswith("#"):
            continue
        event = fields[2].split(":")[0]
        if event in EVENTS:
            counters[event] = number(fields[0])
    return counters


def report(args, data, sort, limit, path):
    with open(path, "w") as f:
        run([args.perf, "report", "-i", str(data), "--stdio", "--no-children", "-n",
             "--sort", sort, "--percent-limit", limit], 600, stdout=f)


def profile(args, name, erlc, app, spec, symbols, kind, sampling):
    """Record one batched compile and report it by mapping and by symbol.

    sampling is the list of perf record options that say what is sampled.
    Return (report by mapping, report by symbol with every row), or None.
    """
    stem = f"{app}-{name}-{kind}"
    data = Path(args.out) / f"{stem}.data"
    native_map = Path(args.out) / f"{stem}.native-map"
    if name == "beam":
        env = dict(os.environ, ERL_FLAGS="+JPperf map")
    else:
        env = dict(os.environ, AVM_DEBUG_NATIVE_MAP="1")
    with tempfile.TemporaryDirectory() as out:
        cmd = [args.perf, "record"] + sampling + ["-o", str(data),
               "--", erlc, "-o", out] + spec["inc"] + spec["files"]
        with open(native_map, "w") as stderr:
            status = run(cmd, args.timeout, env=env, stderr=stderr)
        compiled = len(list(Path(out).glob("*.beam")))
        if name == "beam" and compiled == 0:
            # An erl that does not know the flag refuses to start.
            print("  beam produced nothing with +JPperf map, profiling without it",
                  flush=True)
            status = run(cmd, args.timeout)
            compiled = len(list(Path(out).glob("*.beam")))
    print(f"  recorded {app} with {name} ({kind}): exit {status}, "
          f"{compiled}/{len(spec['files'])} files", flush=True)
    lines = native_map.read_text(errors="replace").splitlines()
    native_map.unlink()
    if not data.is_file():
        return None
    by_dso = Path(args.out) / f"{stem}.dso"
    report(args, data, "dso", "0", by_dso)
    maps = []
    if name != "beam" and symbols:
        # perf looks for the map of a process under its pid, which the report
        # by mapping shows for anonymous memory.
        named = native_symbols.perf_map(lines, symbols)
        for pid in sorted(set(re.findall(r"\[JIT\] tid (\d+)", by_dso.read_text()))):
            maps.append(Path(f"/tmp/perf-{pid}.map"))
            maps[-1].write_text("\n".join(named) + "\n")
        print(f"  {len(named)} functions named for {len(maps)} process(es)", flush=True)
    everything = Path(args.out) / f"{stem}.all"
    report(args, data, "dso,sym", "0", everything)
    if kind == "time":
        # The two reports meant to be read as they are.
        shutil.copy(by_dso, Path(args.out) / f"report-{app}-{name}-dso.txt")
        report(args, data, "dso,sym", "0.2",
               Path(args.out) / f"report-{app}-{name}-symbols.txt")
    data.unlink()
    for path in maps:
        path.unlink()
    return by_dso, everything


SAMPLE = re.compile(r"^\s*[\d.]+%\s+(\d+)\s+(.+?)\s+\[([.k])\]\s+(.*?)\s*$")


def read_samples(path):
    """[(samples, mapping, symbol)] of a report by symbol made with -n."""
    rows = []
    for line in Path(path).read_text(errors="replace").splitlines():
        match = SAMPLE.match(line)
        if match:
            rows.append((int(match.group(1)), match.group(2), match.group(4)))
    return rows


def erlang_function(mapping, symbol):
    """(module, function) of a sample in generated code, else None.

    BEAM quotes atoms that need it, AtomVM's names come unquoted from the
    module: the quotes are dropped so that both spell a function the same way.
    BEAM's shared fragments ($global::name) are generated code of no module.
    """
    if not mapping.startswith("[JIT]"):
        return None
    if not symbol.startswith("$"):
        return ("(unnamed)", symbol)
    module, _, function = symbol[1:].replace("'", "").partition(":")
    if module == "global":
        return ("(BEAM shared fragments)", function.lstrip(":"))
    return (module, function)


def category(mapping):
    if mapping.startswith("[JIT]"):
        return "generated code"
    if mapping.startswith("[kernel"):
        return "kernel"
    return "runtime"


class Breakdown:
    """What the compilers did, by region, Erlang module and Erlang function."""

    PARTS = ("generated code", "runtime", "kernel")

    def __init__(self, names):
        self.names = names
        self.parts = {name: dict.fromkeys(self.PARTS, 0.0) for name in names}
        self.modules = {}
        self.functions = {}
        self.runtime = {name: {} for name in names}

    def add(self, name, path, scale):
        """Add a report by symbol; one sample is worth scale."""
        for samples, mapping, symbol in read_samples(path):
            amount = samples * scale
            function = erlang_function(mapping, symbol)
            self.parts[name][category(mapping)] += amount
            if function:
                row = self.modules.setdefault(function[0], dict.fromkeys(self.names, 0.0))
                row[name] += amount
                row = self.functions.setdefault(function, dict.fromkeys(self.names, 0.0))
                row[name] += amount
            elif category(mapping) == "runtime":
                self.runtime[name][symbol] = self.runtime[name].get(symbol, 0.0) + amount

    def columns(self):
        return "".join(f"{name:>10}" for name in self.names)

    def split(self, title):
        lines = [title, "", f"{'':<24}{self.columns()}", "-" * (24 + 10 * len(self.names))]
        for part in self.PARTS:
            lines.append(f"{part:<24}" + "".join(
                f"{self.parts[name][part]:>10.2f}" for name in self.names))
        lines.append(f"{'total':<24}" + "".join(
            f"{sum(self.parts[name].values()):>10.2f}" for name in self.names))
        return lines

    def ratio(self, row, floor):
        beam, base = self.names[0], self.names[1]
        return f"{row[base] / row[beam]:>8.2f}x" if row[beam] >= floor else f"{'':>9}"

    def by_module(self, title, top, floor):
        beam, base = self.names[0], self.names[1]
        lines = ["", title, "", f"{'module':<34}{self.columns()}{base + '/' + beam:>12}",
                 "-" * (46 + 10 * len(self.names))]
        ranked = sorted(self.modules.items(), key=lambda item: -item[1][base])
        for module, row in ranked[:top]:
            lines.append(f"{module:<34}" + "".join(f"{row[name]:>10.2f}" for name in self.names)
                         + f"{self.ratio(row, floor):>12}")
        return lines

    def by_function(self, title, top, floor):
        beam, base = self.names[0], self.names[1]
        lines = ["", title, "", f"{'function':<58}{self.columns()}{base + '/' + beam:>12}",
                 "-" * (70 + 10 * len(self.names))]
        ranked = sorted(self.functions.items(), key=lambda item: item[1][beam] - item[1][base])
        for (module, function), row in ranked[:top]:
            label = f"{module}:{function}"
            lines.append(f"{label[:57]:<58}"
                         + "".join(f"{row[name]:>10.2f}" for name in self.names)
                         + f"{self.ratio(row, floor):>12}")
        return lines

    def by_runtime_function(self, title, top):
        lines = ["", title, ""]
        for name in self.names:
            ranked = sorted(self.runtime[name].items(), key=lambda item: -item[1])
            lines.append(f"{name}:")
            lines += [f"  {amount:>7.2f}  {symbol}" for symbol, amount in ranked[:top]]
            lines.append("")
        return lines


def every_function(names, seconds, instructions):
    """Every function that was sampled, as tab-separated values.

    One row per Erlang function of generated code and per function of the
    runtime, with its CPU seconds for each compiler and, where they were
    sampled, its instructions in billions.
    """
    measures = [("s", seconds)] + ([("Ginstr", instructions)] if instructions else [])
    header = ["where", "function"] + [f"{name}_{unit}" for unit, _ in measures
                                      for name in names]
    rows = {}
    for column, (_, breakdown) in enumerate(measures):
        for (module, function), row in breakdown.functions.items():
            cells = rows.setdefault(("generated", f"{module}:{function}"),
                                    [0.0] * (len(names) * len(measures)))
            for i, name in enumerate(names):
                cells[column * len(names) + i] = row[name]
        for i, name in enumerate(names):
            for symbol, amount in breakdown.runtime[name].items():
                cells = rows.setdefault(("runtime", symbol),
                                        [0.0] * (len(names) * len(measures)))
                cells[column * len(names) + i] = amount
    lines = ["\t".join(header)]
    for (where, function), cells in sorted(rows.items(), key=lambda item: -max(item[1])):
        lines.append("\t".join([where, function] + [f"{cell:.4f}" for cell in cells]))
    return "\n".join(lines) + "\n"


def comparison(args, app, time_reports, instruction_reports):
    """The tables of generated-APP.txt, and the rows of functions-APP.tsv.

    The first compiler is BEAM, the second the build of AtomVM as shipped.
    """
    names = [name for name, _ in time_reports]
    seconds = Breakdown(names)
    for name, path in time_reports:
        seconds.add(name, path, 1.0 / args.frequency)
    lines = seconds.split(f"CPU seconds by where they are spent, {app} (one batched "
                          f"compile, sampled at {args.frequency} Hz)")
    instructions = None
    if len(instruction_reports) == len(names):
        instructions = Breakdown(names)
        for name, path in instruction_reports:
            instructions.add(name, path, args.period / 1e9)
        lines += [""] + instructions.split(
            f"Instructions (billions) by where they are executed, {app}")
    functions = every_function(names, seconds, instructions)
    if len(names) < 2:
        return "\n".join(lines) + "\n", functions
    base, beam = names[1], names[0]
    lines += seconds.by_module(
        f"Generated code by module, CPU seconds, the {args.top} heaviest for {base}",
        args.top, 0.02)
    if instructions:
        lines += instructions.by_module(
            f"Generated code by module, instructions (billions), the {args.top} "
            f"heaviest for {base}", args.top, 0.1)
    lines += seconds.by_function(
        f"Generated code by function, CPU seconds, the {args.top} where {base} loses "
        f"most to {beam}", args.top, 0.02)
    lines += seconds.by_runtime_function(
        f"Runtime (C) functions, CPU seconds, the {args.top} heaviest of each compiler",
        args.top)
    return "\n".join(lines) + "\n", functions


def plain_symbol(symbol):
    """The name a C function has in its source.

    GCC numbers the copies it makes of a function, and two builds do not get
    the same copies nor the same numbers.
    """
    return re.sub(r"\.(constprop|isra|part|lto_priv|cold|localalias)(\.\d+)*", "", symbol)


def ab_comparison(args, app, time_reports, instruction_reports):
    """The tables of generated-APP.txt with --ab, and the rows of functions-APP.tsv."""
    names = [name for name, _ in time_reports]
    variants = [name for name in names if name != "beam"]
    measures = [("CPU seconds", f"sampled at {args.frequency} Hz", 1.0 / args.frequency,
                 time_reports)]
    if len(instruction_reports) == len(names):
        measures.append(("instructions, billions", f"one sample every {args.period:,}",
                         args.period / 1e9, instruction_reports))

    def compare(label, rows):
        return ab_variants.table(label, names, variants[0], rows, "{:.2f}".format, 1,
                                 without=("beam",))

    def heaviest(table):
        ranked = sorted(table.items(), key=lambda item: -max(
            item[1][name] for name in variants))
        return ranked[:args.top]

    breakdowns = []
    lines = ["Samples, not counts: a figure that stands for N samples is only good to about",
             "1/sqrt(N) of itself, so 10% for the 100 samples of "
             + ", or ".join(f"{100 * scale:.2f} ({unit})" for unit, _, scale, _ in measures), ""]
    for unit, sampling, scale, reports in measures:
        breakdown = Breakdown(names)
        for name, path in reports:
            breakdown.add(name, path, scale)
        breakdowns.append(breakdown)
        if not variants:
            lines.append(f"{app}: no variant could be profiled")
            break

        outlined = dict.fromkeys(variants, 0.0)
        for (_, function), row in breakdown.functions.items():
            if function == "(outlined fallbacks)":
                for name in variants:
                    outlined[name] += row[name]
        rows = []
        for part in Breakdown.PARTS:
            rows.append((part, {name: breakdown.parts[name][part] for name in names}))
            if part == "generated code":
                rows.append(("  (outlined fallbacks)", outlined))
        rows.append(("total", {name: sum(breakdown.parts[name].values()) for name in names}))

        lines += [f"{app}, {unit} ({sampling}), by where they are spent", ""]
        lines += compare("", rows)
        lines += ["", f"{app}, {unit}, generated code by module", ""]
        lines += compare("module", heaviest(breakdown.modules)
                         + [("(outlined fallbacks), all modules", outlined)])
        lines += ["", f"{app}, {unit}, generated code by function", ""]
        lines += compare("function", [(f"{module}:{function}"[:57], row) for (module, function), row
                                      in heaviest(breakdown.functions)])
        runtime = {}
        for name in names:
            for symbol, amount in breakdown.runtime[name].items():
                row = runtime.setdefault(plain_symbol(symbol), dict.fromkeys(names, 0.0))
                row[name] += amount
        lines += ["", f"{app}, {unit}, functions of the C runtime", ""]
        lines += compare("function", [(symbol[:57], row) for symbol, row in heaviest(runtime)])
        lines.append("")
    functions = every_function(names, *(breakdowns + [None])[:2])
    return "\n".join(lines) + "\n", functions


def load_symbols(archives, arch):
    """{variant: native modules} of the archives, each one read once."""
    loaded = {}
    for path in sorted(set(archives.values())):
        try:
            loaded[path] = native_symbols.load(path, arch)
        except Exception as exc:  # pylint: disable=broad-except
            # An experiment may change the layout. Its profile is worth having
            # without the names.
            print(f"cannot read the native code of {path}: {exc!r}")
            continue
        print(f"{path}: {len(loaded[path])} native modules for {arch}")
    return {name: loaded.get(path, {}) for name, path in archives.items()}


def stat_table(app, rows):
    lines = [f"perf stat, {app} (one batched compile)", ""]
    hdr = (f"{'compiler':<10} {'task-clock (s)':>14} {'instructions':>14} {'cycles':>14} "
           f"{'IPC':>5} {'branch-miss':>11} {'cache-miss':>12}")
    lines += [hdr, "-" * len(hdr)]

    def count(value):
        return f"{value / 1e9:>12.2f} G" if value is not None else f"{'n/a':>14}"

    for name, c in rows:
        clock = c.get("task-clock")
        instructions, cycles = c.get("instructions"), c.get("cycles")
        branches, misses = c.get("branches"), c.get("branch-misses")
        ipc = f"{instructions / cycles:>5.2f}" if instructions and cycles else f"{'n/a':>5}"
        miss = f"{100 * misses / branches:>10.2f}%" if misses is not None and branches else f"{'n/a':>11}"
        cache = c.get("cache-misses")
        cache = f"{cache / 1e6:>10.1f} M" if cache is not None else f"{'n/a':>12}"
        clock = f"{clock / 1000:>14.2f}" if clock is not None else f"{'n/a':>14}"
        lines.append(f"{name:<10} {clock} {count(instructions)} {count(cycles)} "
                     f"{ipc} {miss} {cache}")
    return "\n".join(lines) + "\n"


def main():
    args = parse_args()
    with open(args.results) as f:
        apps = json.load(f)["apps"]
    os.makedirs(args.out, exist_ok=True)

    status = run([args.perf, "--version"], 60)
    if status != 0:
        print(f"{args.perf} does not run here (exit {status}), nothing to profile")
        return 0

    tables = []
    for app in args.stat_apps.split():
        if app not in apps:
            print(f"{app} was not timed, no perf stat for it")
            continue
        rows = []
        for name, erlc in args.compilers:
            print(f"perf stat: {app} with {name}", flush=True)
            rows.append((name, perf_stat(args, name, erlc, app, apps[app])))
        tables.append(stat_table(app, rows))
    if args.stat_apps.split():
        summary = "\n".join(tables)
        (Path(args.out) / "stat.txt").write_text(summary)
        print()
        print(summary)

    symbols = load_symbols(args.archives, args.arch) if args.arch else {}

    for app in args.record_apps.split():
        if app not in apps:
            print(f"{app} was not timed, no profile for it")
            continue
        time_reports, instruction_reports = [], []
        for name, erlc in args.compilers:
            print(f"perf record: {app} with {name}", flush=True)
            reports = profile(args, name, erlc, app, apps[app], symbols.get(name), "time",
                              ["-F", str(args.frequency)])
            if not reports:
                continue
            time_reports.append((name, reports[1]))
            # Sampling instructions needs a PMU: no report where there is none.
            reports = profile(args, name, erlc, app, apps[app], symbols.get(name),
                              "instructions", ["-e", "instructions", "-c", str(args.period)])
            if reports and read_samples(reports[1]):
                instruction_reports.append((name, reports[1]))
        if time_reports:
            compare = ab_comparison if args.ab else comparison
            table, functions = compare(args, app, time_reports, instruction_reports)
            (Path(args.out) / f"generated-{app}.txt").write_text(table)
            (Path(args.out) / f"functions-{app}.tsv").write_text(functions)
        for path in Path(args.out).glob(f"{app}-*"):
            path.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
