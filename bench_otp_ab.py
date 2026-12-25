#!/usr/bin/env python3
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Compare several builds of the AtomVM erlc with each other and with BEAM's
# erlc, on one machine and in one run.
#
# bench_otp_erlc.py answers "is AtomVM erlc faster than BEAM erlc". This
# answers "did this build of AtomVM erlc get faster", which needs more care:
# two CI jobs do not get the same machine, so two builds measured in two jobs
# differ by more than the few percent a build change is worth. Here every
# compiler is timed on the same application back to back, and the order
# rotates from one round to the next so that no compiler always runs first.
#
# The corpus, the include path and the per-application macros are those of
# bench_otp_erlc.py, which this imports, so totals are comparable with it.
#
# The builds are expected to be the same compiler: each one's output for the
# first round is hashed, and any file that differs from the first variant's is
# reported. A build flag that changes what erlc emits is a bug, not a result.
#
# Usage: bench_otp_ab.py --variant NAME=PATH [--variant NAME=PATH ...]
#                        [--otp DIR] [--beam-erlc PATH] [--runs N]
#                        [--timeout S] [--save-json FILE] [app ...]

import argparse
import glob
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import bench_otp_erlc as corpus


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--otp", default=os.environ.get("OTP", str(Path.home() / "otp")),
                    help="OTP source tree (default: $OTP or ~/otp)")
    ap.add_argument("--beam-erlc", default=os.environ.get("BEAM_ERLC") or shutil.which("erlc"),
                    help="BEAM erlc (default: erlc on PATH)")
    ap.add_argument("--variant", action="append", required=True, metavar="NAME=PATH",
                    help="an AtomVM erlc build; the first one is the reference")
    ap.add_argument("--runs", type=int, default=int(os.environ.get("RUNS", "3")),
                    help="timed rounds per application (default: 3)")
    ap.add_argument("--timeout", type=int, default=int(os.environ.get("TIMEOUT", "900")),
                    help="per-invocation timeout in seconds (default: 900)")
    ap.add_argument("--save-json", help="write file lists and every timing to this file")
    ap.add_argument("apps", nargs="*", help="restrict to these applications")
    args = ap.parse_args()

    if not args.beam_erlc:
        raise SystemExit("BEAM erlc not found; pass --beam-erlc")
    args.otp = Path(args.otp)
    if not (args.otp / "lib").is_dir():
        raise SystemExit(f"no OTP source tree at {args.otp}; pass --otp")
    variants = []
    for spec in args.variant:
        name, sep, path = spec.partition("=")
        if not sep or not name or not path:
            raise SystemExit(f"--variant takes NAME=PATH, got {spec!r}")
        if name == "beam" or name in [n for n, _ in variants]:
            raise SystemExit(f"variant name {name!r} is already taken")
        if not os.access(path, os.X_OK):
            raise SystemExit(f"{path} is not an executable")
        variants.append((name, os.path.abspath(path)))
    args.variants = variants
    return args


def timed_batch(erlc, files, inc, timeout, hashed):
    """Compile files in one invocation.

    Return (seconds, {stem: digest}). The digests are only computed when
    asked for, and always after the clock has stopped.

    The timeout is a timer that kills the compiler: given one, subprocess
    polls the process instead of waiting for it, as rarely as every 50 ms,
    which rounds up a time by as much as builds differ.
    """
    with tempfile.TemporaryDirectory() as out:
        cmd = [erlc, "-o", out] + inc + [str(f) for f in files]
        start = time.perf_counter()
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        watchdog = threading.Timer(timeout, process.kill)
        watchdog.start()
        process.wait()
        elapsed = time.perf_counter() - start
        watchdog.cancel()
        if elapsed >= timeout:
            return float("inf"), {}
        produced = {}
        for path in glob.glob(os.path.join(out, "*.beam")):
            digest = ""
            if hashed:
                digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            produced[Path(path).stem] = digest
        return elapsed, produced


def main():
    args = parse_args()
    otp = args.otp
    inc_base = corpus.base_includes(otp)
    only = set(args.apps)
    variants = args.variants
    compilers = [("beam", args.beam_erlc)] + variants
    reference = variants[0][0]
    others = [name for name, _ in variants[1:]]

    version_file = otp / "OTP_VERSION"
    version = version_file.read_text().strip() if version_file.is_file() else "unknown"
    flavor, detail = corpus.beam_emu_flavor(args.beam_erlc)
    print(f"# OTP {version} source at {otp}")
    print(f"# beam erlc:   {args.beam_erlc}")
    print(f"# beam flavor: {flavor} ({detail})")
    for name, path in variants:
        print(f"# atomvm erlc, {name}: {path}")
    print(f"# rounds per app: {args.runs} (median wall time, batched, startup included)")
    print("# every compiler is timed on an application before the next application,")
    print("# and the order rotates from one round to the next")
    print("# only files ALL compilers compile are timed; 'skip' counts the rest")
    print(f"# beam/X above 1.00x: X is faster than BEAM erlc;"
          f" {reference}/X above 1.000x: X is faster than {reference}")
    print()

    wide = {name: max(10, len(f"{name} (s)"), len(f"beam/{name}"), len(f"{reference}/{name}"))
            for name, _ in variants}

    hdr = f"{'application':<18} {'files':>5} {'skip':>4} {'beam (s)':>9}"
    for name, _ in variants:
        hdr += f" {name + ' (s)':>{wide[name]}}"
    for name, _ in variants:
        hdr += f" {'beam/' + name:>{wide[name]}}"
    for name in others:
        hdr += f" {reference + '/' + name:>{wide[name]}}"
    print(hdr)
    print("-" * len(hdr))

    totals = {name: 0.0 for name, _ in compilers}
    total_files = total_skipped = 0
    results = {}
    differing = []
    incomplete = []

    for app, srcdir in corpus.apps(otp):
        if only and app not in only:
            continue
        files = sorted(srcdir.glob("*.erl"))
        if not files:
            continue
        inc = (["-I", str(srcdir), "-I", str(srcdir.parent / "include")]
               + inc_base + corpus.APP_MACROS.get(app, []))

        supported = [corpus.discover(path, files, inc, args.timeout)
                     for _, path in compilers]
        both = set.intersection(*supported)
        common = [f for f in files if f.stem in both]
        skipped = len(files) - len(common)
        total_skipped += skipped
        if not common:
            print(f"{app:<18} {len(files):>5} {skipped:>4} {'-':>9}", flush=True)
            continue

        times = {name: [] for name, _ in compilers}
        digests = {}
        count = len(compilers)
        for rnd in range(args.runs):
            shift = rnd % count
            for name, path in compilers[shift:] + compilers[:shift]:
                hashed = rnd == 0 and name != "beam"
                elapsed, produced = timed_batch(path, common, inc, args.timeout, hashed)
                times[name].append(elapsed)
                if len(produced) != len(common):
                    incomplete.append(f"{app}, {name}, round {rnd + 1}: "
                                      f"{len(produced)}/{len(common)} files")
                if hashed:
                    digests[name] = produced

        for name in others:
            for stem in sorted(both):
                if digests[name].get(stem) != digests[reference].get(stem):
                    differing.append(f"{app}/{stem}.beam ({reference} vs {name})")

        medians = {name: statistics.median(values) for name, values in times.items()}
        for name in totals:
            totals[name] += medians[name]
        total_files += len(common)
        results[app] = {
            "files": [str(f) for f in common],
            "inc": inc,
            "times": times,
        }

        row = f"{app:<18} {len(common):>5} {skipped:>4} {medians['beam']:>9.3f}"
        for name, _ in variants:
            row += f" {medians[name]:>{wide[name]}.3f}"
        for name, _ in variants:
            row += f" {medians['beam'] / medians[name]:>{wide[name] - 1}.2f}x"
        for name in others:
            row += f" {medians[reference] / medians[name]:>{wide[name] - 1}.3f}x"
        print(row, flush=True)

    print("-" * len(hdr))
    if not total_files:
        print("no application could be timed")
        return 1
    row = f"{'TOTAL':<18} {total_files:>5} {total_skipped:>4} {totals['beam']:>9.3f}"
    for name, _ in variants:
        row += f" {totals[name]:>{wide[name]}.3f}"
    for name, _ in variants:
        row += f" {totals['beam'] / totals[name]:>{wide[name] - 1}.2f}x"
    for name in others:
        row += f" {totals[reference] / totals[name]:>{wide[name] - 1}.3f}x"
    print(row)
    print()

    for name, _ in variants:
        faster = sum(1 for app in results
                     if statistics.median(results[app]["times"]["beam"])
                     >= statistics.median(results[app]["times"][name]))
        print(f"{name}: faster than BEAM erlc on {faster}/{len(results)} applications")
    for name in others:
        faster = sum(1 for app in results
                     if statistics.median(results[app]["times"][reference])
                     > statistics.median(results[app]["times"][name]))
        print(f"{name}: faster than {reference} on {faster}/{len(results)} applications")

    print()
    if others:
        if differing:
            print(f"OUTPUT DIFFERS between builds for {len(differing)} file(s):")
            for name in differing[:50]:
                print(f"  {name}")
        else:
            print(f"output identical between builds for all {total_files} files")
    if incomplete:
        print(f"\n{len(incomplete)} timed batch(es) did not produce every file, "
              "so their times are not valid:")
        for name in incomplete[:50]:
            print(f"  {name}")

    if args.save_json:
        with open(args.save_json, "w") as f:
            json.dump({
                "otp_version": version,
                "beam_erlc": args.beam_erlc,
                "beam_flavor": flavor,
                "variants": dict(variants),
                "apps": results,
            }, f)

    return 1 if differing or incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
