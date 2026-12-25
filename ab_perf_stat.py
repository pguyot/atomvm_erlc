#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare builds of the AtomVM erlc by what the hardware counts (perf stat)
# while each compiles an OTP application, on the file lists bench_otp_ab.py
# timed (its --save-json output).
#
# Where there is a PMU this is the most precise comparison there is: from one
# run to the next the instruction count of a build moves by much less than its
# time does. How much is shown rather than assumed: every build runs several
# times, the runs are all printed, and "spread" is the distance between the
# lowest and the highest one, in percent of their median. A difference between
# builds that is not well above the spreads of both is noise.
#
# The builds take turns, and the turn starts with another one in every run.
#
# A virtual machine often has no PMU. That is detected, said, and only the CPU
# time (task-clock, which the kernel measures) is compared then.
#
# Usage: ab_perf_stat.py --results FILE --variant NAME=PATH [...]
#                        [--perf PATH] [--runs N] [--apps "a b"]
#                        [--out FILE] [--save-json FILE]
#
# The first variant is the reference. The status is 1 when a run did not
# produce every file, since its counts are then those of less work.

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
from pathlib import Path

import ab_variants
from perf_otp_erlc import number, run

# What is printed, in which order, and in which unit.
UNITS = {
    "instructions": ("G", 1e9),
    "cycles": ("G", 1e9),
    "branches": ("G", 1e9),
    "branch-misses": ("M", 1e6),
    "cache-references": ("G", 1e9),
    "cache-misses": ("M", 1e6),
    "task-clock": ("s", 1e3),
}
SOFTWARE = ["task-clock"]


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", required=True, help="bench_otp_ab.py --save-json output")
    ap.add_argument("--perf", default=shutil.which("perf") or "perf")
    ap.add_argument("--variant", action="append", required=True, metavar="NAME=PATH",
                    help="an AtomVM erlc build; the first one is the reference")
    ap.add_argument("--apps", default="compiler stdlib kernel")
    ap.add_argument("--runs", type=int, default=2, help="runs of each variant (default: 2)")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--out", help="write the tables to this file too")
    ap.add_argument("--save-json", help="write every count to this file")
    args = ap.parse_args()
    args.variants = []
    for spec in args.variant:
        name, _, path = spec.partition("=")
        args.variants.append((name, os.path.abspath(path)))
    return args


def count(args, events, command):
    """{event: value} of a command, and the events perf had to extrapolate.

    An event the machine cannot count is missing from the result: perf says
    <not supported> or <not counted>, and some virtual machines count zero.
    """
    with tempfile.TemporaryDirectory() as tmp:
        csv = Path(tmp) / "stat.csv"
        run([args.perf, "stat", "-x", ",", "-o", str(csv), "-e", ",".join(events),
             "--"] + command, args.timeout)
        text = csv.read_text() if csv.is_file() else ""
    counts, scaled = {}, []
    for line in text.splitlines():
        # value,unit,event,time the event was counted,share of the run,...
        fields = line.split(",")
        if len(fields) < 5 or line.startswith("#"):
            continue
        event, value = fields[2].split(":")[0], number(fields[0])
        if event in events and value:
            counts[event] = value
            if (number(fields[4]) or 100) < 99.9:
                scaled.append(event)
    return counts, scaled


def compile_app(args, events, erlc, spec):
    """count() of one batched compile, with the number of files it produced."""
    with tempfile.TemporaryDirectory() as out:
        counts, scaled = count(args, events, [erlc, "-o", out] + spec["inc"] + spec["files"])
        return counts, scaled, len(list(Path(out).glob("*.beam")))


def median(values):
    return statistics.median(values) if values and None not in values else None


def spread(values):
    if len(values) < 2 or None in values:
        return None
    return 100 * (max(values) - min(values)) / statistics.median(values)


def detail(title, names, events, runs):
    """Every run of every variant. runs is {name: [{event: value}, ...]}."""
    shown = max(len(values) for values in runs.values())
    width = max([len(name) for name in names] + [len("variant")])
    versus = f"  {f'vs {names[0]}':>10}" if len(names) > 1 else ""
    header = (f"{'counter':<20}  {'variant':<{width}}"
              + "".join(f"  {f'run {i + 1}':>10}" for i in range(shown))
              + f"  {'spread':>7}  {'median':>10}{versus}")
    lines = [title, "", header, "-" * len(header)]
    for event in events:
        unit, scale = UNITS[event]
        reference = median([counts.get(event) for counts in runs[names[0]]])
        for name in names:
            values = [counts.get(event) for counts in runs[name]]
            middle, noise = median(values), spread(values)
            cells = [f"{'n/a' if value is None else f'{value / scale:.3f}':>10}"
                     for value in values]
            cells += [f"{'':>10}"] * (shown - len(values))
            line = (f"{f'{event}, {unit}' if name == names[0] else '':<20}  {name:<{width}}  "
                    + "  ".join(cells)
                    + f"  {'' if noise is None else f'{noise:.3f}%':>7}"
                    + f"  {'n/a' if middle is None else f'{middle / scale:.3f}':>10}")
            if name != names[0]:
                line += f"  {ab_variants.difference(middle, reference, 3):>10}"
            lines.append(line.rstrip())
    return lines


def total(measured, names):
    """The runs of all applications added up, run by run."""
    sums = {}
    for name in names:
        sums[name] = []
        for counts in zip(*(runs[name] for runs in measured.values())):
            common = set.intersection(*(set(one) for one in counts))
            sums[name].append({event: sum(one[event] for one in counts) for event in common})
    return sums


def report(pmu, names, events, measured, files, notes):
    lines = []
    if not pmu:
        lines += ["no hardware counters on this runner: perf cannot count instructions or "
                  "cycles here,", "so only the CPU time is compared", ""]
    lines += notes + ([""] if notes else [])
    if not measured:
        return "\n".join(lines + ["nothing was measured"]) + "\n"
    everything = total(measured, names)
    for event in events:
        unit, scale = UNITS[event]
        rows = [(app, {name: median([one.get(event) for one in runs[name]]) for name in names})
                for app, runs in list(measured.items()) + [("TOTAL", everything)]]
        lines += ab_variants.table(f"{event}, {unit}, median", names, names[0], rows,
                                   lambda value, by=scale: f"{value / by:.3f}", 3)
        lines.append("")
    for app, runs in measured.items():
        lines += detail(f"{app}: every run (one batched compile of {files[app]} files)",
                        names, events, runs) + [""]
    lines += detail("TOTAL: the runs of these applications added up", names, events, everything)
    return "\n".join(lines) + "\n"


def main():
    args = parse_args()
    with open(args.results) as f:
        apps = json.load(f)["apps"]
    names = [name for name, _ in args.variants]

    if run([args.perf, "--version"], 60) != 0:
        message = f"{args.perf} does not run here, nothing was counted\n"
        print(message, end="")
        if args.out:
            Path(args.out).write_text(message)
        return 1

    probe, _ = count(args, ["cycles", "instructions"], ["true"])
    pmu = bool(probe)
    events = list(UNITS) if pmu else SOFTWARE
    print(f"hardware counters: {'yes' if pmu else 'no'}", flush=True)

    measured, files, notes, extrapolated = {}, {}, [], set()
    valid = True

    def save():
        warnings = (["more events than this machine has counters, extrapolated by perf: "
                     f"{', '.join(sorted(extrapolated))}"] if extrapolated else [])
        text = report(pmu, names, events, measured, files, notes + warnings)
        if args.out:
            Path(args.out).write_text(text)
        if args.save_json:
            Path(args.save_json).write_text(json.dumps(
                {"hardware_counters": pmu, "reference": names[0], "apps": measured}))
        return text

    save()
    for app in args.apps.split():
        if app not in apps:
            notes.append(f"{app} was not timed, so it is not counted either")
            continue
        spec = apps[app]
        files[app] = len(spec["files"])
        runs = {name: [] for name in names}
        for rnd in range(args.runs):
            shift = rnd % len(args.variants)
            for name, erlc in args.variants[shift:] + args.variants[:shift]:
                counts, scaled, produced = compile_app(args, events, erlc, spec)
                runs[name].append(counts)
                print(f"{app}, run {rnd + 1}, {name}: {produced}/{files[app]} files, "
                      + ", ".join(f"{event} {value:.0f}" for event, value in counts.items()),
                      flush=True)
                if produced != files[app]:
                    valid = False
                    notes.append(f"NOT VALID: {app}, run {rnd + 1}, {name}: only {produced} "
                                 f"of {files[app]} files were compiled")
                extrapolated.update(scaled)
        measured[app] = runs
        # After every application: a job that runs out of time keeps the rest.
        save()

    print()
    print(save(), end="")
    return 0 if valid and measured else 1


if __name__ == "__main__":
    sys.exit(main())
