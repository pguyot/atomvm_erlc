#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare builds of the AtomVM erlc by how many instructions each executes
# while it compiles one OTP application, and in which functions. For the total
# alone, use ab_perf_stat.py where there are hardware counters.
#
# Every build compiles the files bench_otp_ab.py timed (its --save-json
# output) in one batch, in QEMU's user mode emulation with the plugin
# census/count_blocks.c, which counts how often every block of code runs.
# These are counts, not samples or estimates:
#
#   - The kernel's instructions are not in them.
#   - They say nothing about time: a cache miss is one instruction.
#   - The emulated processor is not the runner's on x86_64: it is QEMU's "max",
#     so the C library may choose other versions of memcpy() and the like than
#     in the timing (AVX2 instead of AVX-512). On aarch64 it is the Neoverse N2
#     of the hosted runner: "max" has instructions that copy memory, and vectors
#     of 256 bytes, that no server has.
#   - "rep movsb" and its relatives are one instruction, as for a PMU, or one
#     for every 65536 iterations. That needs QEMU 10.0: before, every iteration
#     was one. The control program below checks it, on x86_64.
#
# The runtime is told to use one scheduler (AVM_SCHEDULERS=1): how long an idle
# scheduler looks for work before it sleeps depends on time, and would make
# every count different. The reference runs twice, so the report shows how well
# a count repeats. A difference between variants has to exceed that.
#
# Generated code is told from the rest by its address. The runtime prints where
# it puts the native code of each module (AVM_DEBUG_NATIVE_MAP=1), and
# native_symbols.py finds in the variant's archive how long that code is and
# where its last function ends. Everything else is the C runtime, with the C
# library that is linked into it, and runtime_symbols.py finds the function of
# each address in the variant's executable.
#
# A function is entered when its first instruction is executed. What it calls is
# not in its count: it has its own. The compiler decides what is inlined, and not
# the same for every processor, so a function that is inlined everywhere has no
# count. A primitive always has one: generated code calls it through a table.
# --save-blocks writes the counts of all functions; ab_join_functions.py compares
# those of the two processors.
#
# Usage: ab_instructions.py --tools DIR --results FILE --arch ARCH
#                           --variant NAME=PATH [...] [--app NAME]
#                           [--jobs N] [--schedulers N] [--budget SECONDS]
#                           [--cpu MODEL] [--top N]
#                           [--out FILE] [--save-json FILE] [--save-blocks DIR]
#
# DIR is what census/build_counter.sh wrote. The archive of the variant at PATH
# is PATH.avm. The first variant is the reference.
#
# If the application takes too long for the budget, every third file of it is
# compiled instead, and the report lists them.
#
# The status is 1 when something could not be counted, when a run did not
# compile every file or when the variants did not emit the same files. The
# report says what happened, and has the numbers there are.

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import ab_variants
import native_symbols
import runtime_symbols

GIGA = 1e9
SUBSET_STEP = 3
# The parts of a count, in the order of the report. "generated" is the sum of
# the three below it, "total" that of "generated" and "runtime".
PARTS = [
    ("total", "TOTAL"),
    ("generated", "generated code"),
    ("functions", "- functions"),
    ("shared", "- shared code after them"),
    ("table", "- jump tables, import code"),
    ("runtime", "C runtime and library"),
]

# The processor to emulate, the first one QEMU knows.
PROCESSORS = {"x86_64": ["max"], "aarch64": ["neoverse-n2", "max"]}

# Programs that execute a known number of instructions: 2 in each iteration of a
# loop, and some before and after it. On x86_64, one of these stores 50000 bytes.
CONTROL_ITERATIONS = 1000000
CONTROL_OTHERS = {"x86_64": 9, "aarch64": 5}
CONTROL = {"x86_64": f"""
    .globl _start
    .bss
buffer:
    .skip 50000
    .text
_start:
    movl ${CONTROL_ITERATIONS}, %ecx
1:  decl %ecx
    jnz 1b
    leaq buffer(%rip), %rdi
    movl $50000, %ecx
    xorl %eax, %eax
    cld
    rep stosb
    xorl %edi, %edi
    movl $60, %eax
    syscall
""", "aarch64": f"""
    .globl _start
    .text
_start:
    movz x1, #{CONTROL_ITERATIONS & 0xffff}
    movk x1, #{CONTROL_ITERATIONS >> 16}, lsl #16
1:  subs x1, x1, #1
    b.ne 1b
    mov x0, #0
    mov x8, #93
    svc #0
"""}


class Problem(Exception):
    """What went wrong, in words for the report."""


class TooSlow(Problem):
    """A run that took longer than its share of the budget."""


# What reading a file that is missing or not what it should be raises.
ERRORS = (Problem, OSError, ValueError, LookupError)


def explain(error):
    return str(error) if isinstance(error, Problem) else f"{type(error).__name__}: {error}"


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools", required=True, help="output of census/build_counter.sh")
    ap.add_argument("--results", required=True, help="bench_otp_ab.py --save-json output")
    ap.add_argument("--arch", required=True, choices=sorted(native_symbols.ARCHITECTURES))
    ap.add_argument("--variant", action="append", required=True, metavar="NAME=PATH",
                    help="an AtomVM erlc build; the first one is the reference")
    ap.add_argument("--app", default="compiler")
    # Two hardware threads of a runner share a core.
    ap.add_argument("--jobs", type=int, default=2, help="runs at the same time (default: 2)")
    ap.add_argument("--schedulers", type=int, default=1,
                    help="schedulers of the runtime, 0 for its own choice (default: 1)")
    ap.add_argument("--budget", type=int, default=2100,
                    help="seconds for all runs together (default: 2100)")
    ap.add_argument("--cpu", help="the processor QEMU emulates (default: "
                    + ", ".join(f"{models[0]} on {arch}" for arch, models in PROCESSORS.items())
                    + ")")
    ap.add_argument("--top", type=int, default=60,
                    help="C functions of the reference in the report (default: 60)")
    ap.add_argument("--out", help="write the report to this file too")
    ap.add_argument("--save-json", help="write every count to this file")
    ap.add_argument("--save-blocks", metavar="DIR",
                    help="write how often each block of generated code and each C function "
                    "ran to DIR")
    args = ap.parse_args()
    args.tools = Path(args.tools).resolve()
    args.variants = []
    for spec in args.variant:
        name, _, path = spec.partition("=")
        args.variants.append((name, Path(path).resolve()))
    return args


def tail(path, lines=20):
    """The end of a log, without the lines of the native map."""
    text = path.read_text(errors="replace") if path.is_file() else ""
    kept = [line for line in text.splitlines() if not line.startswith("native-map:")]
    return "\n".join(kept[-lines:])


def emulate(args, command, work, limit, env=None):
    """Run a command in QEMU, in the directory work.

    Return (exit status, path of the counts, seconds). The command's output
    goes to work/stdout and work/stderr.
    """
    blocks = work / "blocks"
    # The paths in the command line of QEMU are not seen by the program.
    full = [str(args.tools / "qemu"), "-cpu", args.cpu,
            "-plugin", f"{args.tools / 'count_blocks.so'},out={blocks}"] + command
    start = time.monotonic()
    with open(work / "stdout", "wb") as out, open(work / "stderr", "wb") as err:
        try:
            status = subprocess.run(full, cwd=work, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=err, env=env, timeout=limit).returncode
        except subprocess.TimeoutExpired:
            raise TooSlow(f"not finished after {limit:.0f} s") from None
        except OSError as exc:
            raise Problem(f"QEMU does not start: {exc}") from None
    return status, blocks, time.monotonic() - start


def read_blocks(path):
    """[(address, instructions, executions)] the plugin wrote."""
    if not path.is_file():
        raise Problem("the plugin wrote no counts: the program did not end normally, "
                      "or the plugin was not loaded")
    lines = path.read_text().splitlines()
    if not lines or lines[-1] != "end":
        raise Problem("the counts are not complete: QEMU did not end normally")
    blocks = []
    for line in lines[:-1]:
        address, instructions, executions = line.split()
        blocks.append((int(address, 16), int(instructions), int(executions)))
    return blocks


def check_counter(args):
    """Count a program of which the number of instructions is known, on the
    processor that is emulated in the other runs."""
    for name in ("qemu", "count_blocks.so"):
        if not (args.tools / name).is_file():
            raise Problem(f"there is no {args.tools / name}: census/build_counter.sh did not "
                          "succeed, see the log of the step that runs it")
    models = [args.cpu] if args.cpu else PROCESSORS[args.arch]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "control.s").write_text(CONTROL[args.arch])
        build = subprocess.run(
            [os.environ.get("CC", "cc"), "-nostdlib", "-static", "-no-pie",
             "-o", "control", "control.s"],
            cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
        if build.returncode != 0:
            raise Problem(f"the control program does not build:\n{build.stdout}")
        for model in models:
            args.cpu = model
            status, path, _ = emulate(args, [str(work / "control")], work, 60)
            if status == 0:
                break
        else:
            raise Problem(f"the control program does not run in QEMU, exit status {status}:\n"
                          f"{tail(work / 'stderr')}")
        counted = sum(n * executions for _, n, executions in read_blocks(path))
    expected = 2 * CONTROL_ITERATIONS + CONTROL_OTHERS[args.arch]
    if counted != expected:
        raise Problem(f"the counter does not count right: {counted} instructions for a program "
                      f"that executes {expected}")
    return (f"control: {counted} instructions counted for a program that executes as many, "
            f"processor {args.cpu}")


def ranges_of(native_map, symbols):
    """Where generated code is: [(start, end, module, part, base)], sorted, and
    the modules with native code of which the archive does not tell the size."""
    ranges, unknown = set(), set()
    for line in native_map.read_text(errors="replace").splitlines():
        match = re.match(r"native-map: (\S+) base=0x([0-9a-f]+) ", line)
        if not match:
            continue
        module, base = match.group(1), int(match.group(2), 16)
        if module not in symbols:
            unknown.add(module)
            continue
        for offset, size, function in symbols[module][1]:
            part = {"(jump table)": "table", "(outlined fallbacks)": "shared"}.get(
                function, "functions")
            if size > 0:
                ranges.add((base + offset, base + offset + size, module, part, base))
    return sorted(ranges), sorted(unknown)


def split(blocks, ranges):
    """({part: instructions}, [(module, offset, instructions, executions)] of
    generated code, [(address, instructions, executions)] of the rest)"""
    counts = {part: 0 for part, _ in PARTS}
    generated, runtime = [], []
    at = 0
    for address, instructions, executions in sorted(blocks):
        while at < len(ranges) and ranges[at][1] <= address:
            at += 1
        executed = instructions * executions
        counts["total"] += executed
        if at < len(ranges) and ranges[at][0] <= address:
            _, _, module, part, base = ranges[at]
            counts["generated"] += executed
            counts[part] += executed
            generated.append((module, address - base, instructions, executions))
        else:
            counts["runtime"] += executed
            runtime.append((address, instructions, executions))
    return counts, generated, runtime


def by_function(blocks, executable):
    """[{names, primitive, instructions, entries}] of every C function, also
    those that did not run, and of the code that has no name."""
    counts = {}
    for address, instructions, executions in blocks:
        function = executable.function_at(address)
        # The instructions of a block are those of one function: it ends at the
        # first one that can branch.
        key = function.start if function else f"({executable.section_at(address) or 'elsewhere'})"
        executed, entries = counts.get(key, (0, 0))
        if function and address == function.start:
            entries += executions
        counts[key] = (executed + instructions * executions, entries)
    rows = [(function.names, function.primitive) + counts.pop(function.start, (0, 0))
            for function in executable.functions]
    rows += [([key], False, executed, entries) for key, (executed, entries) in counts.items()]
    return [dict(zip(("names", "primitive", "instructions", "entries"), row)) for row in rows]


def absolute(argument):
    """An argument of the benchmark for a run in another directory."""
    path = Path(argument)
    return str(path.resolve()) if path.exists() else argument


def measure(args, name, erlc, symbols, inc, files, limit):
    """Compile the files with one variant. Return what is known about the run."""
    env = dict(os.environ, AVM_DEBUG_NATIVE_MAP="1")
    env.pop("AVM_SCHEDULERS", None)
    if args.schedulers:
        env["AVM_SCHEDULERS"] = str(args.schedulers)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "beams").mkdir()
        # Every run has a directory of its own but the same arguments.
        status, path, seconds = emulate(
            args, [str(erlc), "-o", "beams"] + inc + files, work, limit, env)
        beams = {beam.stem: hashlib.sha256(beam.read_bytes()).hexdigest()
                 for beam in (work / "beams").glob("*.beam")}
        if len(beams) != len(files):
            log = "\n".join(filter(None, [tail(work / "stdout"), tail(work / "stderr")]))
            raise Problem(f"exit status {status}, {len(beams)} of {len(files)} files compiled. "
                          f"The end of its output:\n{log or '(it printed nothing)'}")
        ranges, unknown = ranges_of(work / "stderr", symbols)
        counts, generated, runtime = split(read_blocks(path), ranges)
    notes = []
    try:
        functions = by_function(runtime, runtime_symbols.Executable(erlc))
    except (OSError, ValueError, LookupError, struct.error) as error:
        functions = []
        notes.append(f"{name}: the C functions are not known: {explain(error)}")
    if status != 0:
        notes.append(f"{name}: exit status {status}, although every file was compiled")
    if not ranges:
        notes.append(f"{name}: the runtime did not say where generated code is, "
                     "so there is only a total")
        counts = {"total": counts["total"]}
    elif unknown:
        notes.append(f"{name}: generated code of {', '.join(unknown)} is counted as C runtime: "
                     "it is not in the archive")
    return {"counts": counts, "beams": beams, "seconds": seconds, "notes": notes,
            "generated": generated, "runtime": runtime, "functions": functions}


def save_table(path, columns, rows):
    with gzip.open(path, "wt") as f:
        for row in [columns] + rows:
            f.write("\t".join(str(field) for field in row) + "\n")


def save_blocks(directory, name, result):
    save_table(directory / f"{name}.blocks.tsv.gz",
               ("module", "offset", "instructions", "executions"), result["generated"])
    save_table(directory / f"{name}.runtime.tsv.gz",
               ("address", "instructions", "executions"),
               [(f"{address:x}", *counts) for address, *counts in result["runtime"]])
    save_table(directory / f"{name}.functions.tsv.gz",
               ("names", "primitive", "instructions", "entries"),
               [(" ".join(row["names"]), int(row["primitive"]), row["instructions"],
                 row["entries"]) for row in result["functions"]])


def functions_table(functions, name, top):
    """Lines of the report: the C functions that execute most instructions."""
    everything = sum(row["instructions"] for row in functions)
    ran = sorted((row for row in functions if row["instructions"]),
                 key=lambda row: -row["instructions"])
    if not ran:
        return []
    header = (f"{'instructions, G':>15}  {'of C':>6}  {'entries, M':>10}  {'per entry':>9}  "
              f"C function of {name}, * is a primitive")
    lines = ["", header, "-" * len(header)]
    for row in ran[:top]:
        entries = row["entries"]
        each = f"{row['instructions'] / entries:.1f}" if entries else "n/a"
        lines.append(f"{row['instructions'] / GIGA:15.3f}  "
                     f"{100 * row['instructions'] / everything:5.2f}%  {entries / 1e6:10.3f}  "
                     f"{each:>9}  {runtime_symbols.main_name(row['names'])}"
                     f"{' *' if row['primitive'] else ''}")
    shown = sum(row["instructions"] for row in ran[:top])
    called = [row for row in ran if row["primitive"]]
    lines.append(f"{len(ran)} C functions ran, those above are {100 * shown / everything:.1f}% of "
                 f"the C runtime and library")
    lines.append(f"generated code entered primitives {sum(row['entries'] for row in called):,} "
                 f"times, {sum(row['instructions'] for row in called) / GIGA:.3f} G instructions "
                 "without those of what they call")
    return lines


def report(args, notes, problems, runs, files, everything):
    """The text of the report. runs is {(variant, run): result of measure()}."""
    names = [name for name, _ in args.variants]
    schedulers = {0: "the runtime's own number of schedulers", 1: "one scheduler"}.get(
        args.schedulers, f"{args.schedulers} schedulers")
    lines = [f"PROBLEM: {problem}" for problem in problems] + notes
    lines += [note for run in runs.values() for note in run["notes"]]
    if lines:
        lines.append("")
    if not runs:
        return "\n".join(lines + ["nothing was counted"]) + "\n"

    first = {name: runs[name, 1]["counts"] for name in names if (name, 1) in runs}
    rows = [(text, {name: first.get(name, {}).get(part) for name in names})
            for part, text in PARTS]
    lines += ab_variants.table("instructions, G, counted", names, names[0], rows,
                               lambda value: f"{value / GIGA:.3f}", 3)
    lines += ["", f"{args.app}: one batched compile of {len(files)} files, {schedulers}, "
                  "in QEMU's user mode"]
    if len(files) != everything:
        lines.append(f"NOT THE WHOLE APPLICATION: {len(files)} of its {everything} files, "
                     "the others would take too long:")
        lines += [f"  {Path(file).name}" for file in files]

    lines += ["", "every run, instructions:"]
    width = max(len(name) for name in names)
    for (name, run), result in sorted(runs.items(), key=lambda item: (
            names.index(item[0][0]), item[0][1])):
        lines.append(f"  {name:<{width}}  run {run}  {result['counts']['total']:>16,}"
                     f"  ({result['seconds']:.0f} s)")
    pair = [runs[names[0], run]["counts"]["total"] for run in (1, 2) if (names[0], run) in runs]
    if len(pair) == 2:
        apart = abs(pair[1] - pair[0])
        lines.append(f"{names[0]} counted twice: " + (
            "exactly the same number" if apart == 0 else
            f"{apart:,} apart, {100 * apart / pair[0]:.4f}%. "
            "A smaller difference between variants means nothing"))
    else:
        lines.append(f"{names[0]} was not counted twice, so how well a count repeats is unknown")
    if (names[0], 1) in runs:
        lines += functions_table(runs[names[0], 1]["functions"], names[0], args.top)
    return "\n".join(lines) + "\n"


def main():
    args = parse_args()
    names = [name for name, _ in args.variants]
    reference = names[0]
    notes, problems, runs = [], [], {}
    files, everything = [], 0
    doing = ""

    def save():
        text = report(args, notes, problems, runs, files, everything)
        if args.out:
            Path(args.out).write_text(text)
        if args.save_json:
            Path(args.save_json).write_text(json.dumps({
                "app": args.app, "arch": args.arch, "cpu": args.cpu, "reference": reference,
                "schedulers": args.schedulers, "files": files, "all_files": everything,
                "problems": problems,
                "runs": [{"variant": name, "run": run, "seconds": result["seconds"],
                          "counts": result["counts"]}
                         for (name, run), result in runs.items()]}))
        return text

    def done(name, run, result):
        runs[name, run] = result
        print(f"{name}, run {run}: {result['counts']['total']:,} instructions, "
              f"{result['seconds']:.0f} s", flush=True)
        if args.save_blocks and run == 1:
            save_blocks(Path(args.save_blocks), name, result)
        # A step that runs out of time keeps what was counted.
        save()

    try:
        notes.append(check_counter(args))
        print(notes[-1], flush=True)
        with open(args.results) as f:
            apps = json.load(f)["apps"]
        if args.app not in apps:
            raise Problem(f"{args.app} was not timed, so its list of files is not known")
        if args.save_blocks:
            Path(args.save_blocks).mkdir(parents=True, exist_ok=True)
        inc = [absolute(argument) for argument in apps[args.app]["inc"]]
        files = [absolute(file) for file in apps[args.app]["files"]]
        everything = len(files)
        symbols = {name: native_symbols.load(f"{erlc}.avm", args.arch)
                   for name, erlc in args.variants}

        # The reference goes first, alone: it shows whether the application fits
        # in the budget. One more turn is kept for the case that it does not.
        others = [(reference, 2)] + [(name, 1) for name in names[1:]]
        limit = args.budget / (2 + math.ceil(len(others) / args.jobs))
        paths = dict(args.variants)
        doing = f"{reference}, run 1: "
        try:
            result = measure(args, reference, paths[reference], symbols[reference], inc, files,
                             limit)
        except TooSlow as slow:
            files = files[::SUBSET_STEP]
            print(f"{doing}{slow}, trying {len(files)} of {everything} files", flush=True)
            result = measure(args, reference, paths[reference], symbols[reference], inc, files,
                             limit)
        doing = ""
        done(reference, 1, result)

        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            futures = {pool.submit(measure, args, name, paths[name], symbols[name], inc, files,
                                   limit): (name, run) for name, run in others}
            for future in concurrent.futures.as_completed(futures):
                name, run = futures[future]
                try:
                    done(name, run, future.result())
                except ERRORS as error:
                    problems.append(f"{name}, run {run}: {explain(error)}")
                    print(problems[-1], flush=True)

        for name, run in sorted(runs):
            beams = runs[name, run]["beams"]
            differing = [stem for stem, digest in sorted(runs[reference, 1]["beams"].items())
                         if beams.get(stem) != digest]
            if differing:
                problems.append(f"{name}, run {run}: OUTPUT DIFFERS from {reference} for "
                                f"{len(differing)} file(s): {', '.join(differing[:20])}")
        if not problems:
            notes.append(f"output identical between all runs for all {len(files)} files")
    except ERRORS as error:
        problems.append(doing + explain(error))

    print()
    print(save(), end="")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
