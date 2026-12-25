#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# The two workloads of the profile-guided build (see build_pgo.sh), on the
# corpus of bench_otp_erlc.py: whole OTP applications, each compiled in one
# invocation.
#
# train    Compile the training applications with the instrumented erlc, which
#          writes the profile when it exits. The plain erlc compiles them too
#          and both must emit the same .beam files, byte for byte: an
#          instrumented runtime that goes wrong halfway would leave a profile
#          that says little, and nothing else would tell.
#
# compare  Time the plain and the profile-guided erlc in alternating rounds on
#          the same machine, to keep the gain measurable. Use an application
#          the training did not compile. The .beam files must be the same here
#          as well, which is a check of the profile-guided build.
#
# compare counts instructions with perf when it can. That is precise. Wall
# time on a shared machine is not: a few percent either way mean nothing.
#
# Usage: pgo_workload.py train   --otp DIR --plain ERLC --instrumented ERLC APP...
#        pgo_workload.py compare --otp DIR --plain ERLC --pgo ERLC [--runs N] APP...

import argparse
import glob
import hashlib
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import bench_otp_erlc as corpus

# Not every file of an application compiles from a source checkout: a few need
# headers that an OTP build generates. More than this share missing means that
# something else is wrong, and that the training would be narrower than meant.
MIN_COMPILED = 0.9
TIMEOUT = 1800


# libgcov uses both forms, followed by the name of the profile. Not anchored to
# the start of a line: this comes amid the messages of the compiler.
GCOV_ERROR = re.compile(r"(profiling|libgcov profiling error):")


def find_perf():
    """A perf that can count instructions here, or None.

    Ubuntu's /usr/bin/perf is a wrapper that refuses to start unless a package
    matches the running kernel exactly, so look for the real binary first.
    """
    candidates = sorted(glob.glob("/usr/lib/linux-tools*/*/perf")
                        + glob.glob("/usr/lib/linux-tools-*/perf"), reverse=True)
    for perf in candidates + ["perf"]:
        try:
            if run_counted(["true"], perf)[1]:
                return perf
        except OSError:
            pass
    return None


def run_counted(cmd, perf):
    """Run cmd. Return (completed process, user instructions or None)."""
    if not perf:
        return subprocess.run(cmd, capture_output=True, timeout=TIMEOUT), None
    with tempfile.NamedTemporaryFile("r") as stat:
        res = subprocess.run([perf, "stat", "-x", ",", "-e", "instructions:u",
                              "-o", stat.name, "--"] + cmd,
                             capture_output=True, timeout=TIMEOUT)
        for line in stat.read().splitlines():
            fields = line.split(",")
            if len(fields) > 2 and "instructions" in fields[2] and fields[0].isdigit():
                return res, int(fields[0])
    return res, None


class Compile:
    """One batched compilation of an application: its cost and its output."""

    def __init__(self, erlc, otp, app, perf=None):
        srcdir = dict(corpus.apps(otp)).get(app)
        if srcdir is None:
            sys.exit(f"FAIL: no application {app} in {otp}")
        self.files = sorted(srcdir.glob("*.erl"))
        inc = (["-I", str(srcdir), "-I", str(srcdir.parent / "include")]
               + corpus.base_includes(otp) + corpus.APP_MACROS.get(app, []))
        with tempfile.TemporaryDirectory() as out:
            cmd = [erlc, "-o", out] + inc + [str(f) for f in self.files]
            start = time.perf_counter()
            res, self.instructions = run_counted(cmd, perf)
            self.seconds = time.perf_counter() - start
            self.beams = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in Path(out).glob("*.beam")}
        self.log = (res.stdout + res.stderr).decode(errors="replace")
        # erlc exits with 1 when a file does not compile, which is expected of
        # some; a signal never is.
        if res.returncode < 0 or res.returncode > 128:
            self.fail(f"{erlc} crashed on {app} (exit status {res.returncode})")
        if len(self.beams) < MIN_COMPILED * len(self.files):
            self.fail(f"{erlc} compiled {len(self.beams)} of the "
                      f"{len(self.files)} files of {app}")

    def fail(self, reason):
        print("\n".join(self.log.splitlines()[-40:]))
        sys.exit(f"FAIL: {reason}")

    def must_match(self, other, what):
        stems = self.beams.keys() | other.beams.keys()
        differ = sorted(s for s in stems if self.beams.get(s) != other.beams.get(s))
        if differ:
            self.fail(f"{what} do not emit the same .beam files: {', '.join(differ)}")


def train(args):
    for app in args.apps:
        plain = Compile(args.plain, args.otp, app)
        trained = Compile(args.instrumented, args.otp, app)
        # libgcov reports a profile it cannot write or merge, and goes on.
        errors = [ln for ln in trained.log.splitlines() if GCOV_ERROR.search(ln)]
        if errors:
            trained.fail("the profile was not written: " + errors[0])
        trained.must_match(plain, "the plain and the instrumented erlc")
        print(f"{app}: {len(trained.beams)}/{len(trained.files)} files, same output as "
              f"the plain erlc ({trained.seconds:.1f}s, plain {plain.seconds:.1f}s)")


def compare(args):
    perf = find_perf()
    for app in args.apps:
        rounds = {"plain": [], "pgo": []}
        builds = [("plain", args.plain), ("pgo", args.pgo)]
        for rnd in range(args.runs):
            for name, erlc in builds if rnd % 2 == 0 else builds[::-1]:
                rounds[name].append(Compile(erlc, args.otp, app, perf))
        for result in rounds["pgo"]:
            result.must_match(rounds["plain"][0], "the plain and the profile-guided erlc")

        print(f"{app}: {len(rounds['pgo'][0].beams)} files, same output from both builds; "
              f"medians of {args.runs} alternating rounds")
        print()
        print(f"{'':<24} {'plain':>9} {'pgo':>9} {'plain/pgo':>10}")
        rows = [("wall time (s)", lambda c: c.seconds)]
        if perf:
            rows.append(("instructions (billions)", lambda c: c.instructions / 1e9))
        for label, value in rows:
            plain, pgo = (statistics.median(value(c) for c in rounds[n]) for n in ("plain", "pgo"))
            print(f"{label:<24} {plain:>9.3f} {pgo:>9.3f} {plain / pgo:>9.3f}x")
        if not perf:
            print("no instruction counter on this machine: wall time only, "
                  "a few percent either way are noise")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    for name, other, function in (("train", "--instrumented", train), ("compare", "--pgo", compare)):
        cmd = sub.add_parser(name)
        cmd.add_argument("--otp", type=Path, required=True, help="OTP source tree")
        cmd.add_argument("--plain", type=os.path.abspath, required=True)
        cmd.add_argument(other, type=os.path.abspath, required=True)
        if function is compare:
            cmd.add_argument("--runs", type=int, default=3)
        cmd.add_argument("apps", nargs="+", metavar="APP")
        cmd.set_defaults(function=function)
    args = ap.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
