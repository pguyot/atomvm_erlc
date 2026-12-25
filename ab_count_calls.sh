#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Count how many times each entry point of the C runtime is called while one
# variant of the A/B experiment compiles OTP applications.
#
# Usage: ab_count_calls.sh NAME ARCH OUTPUT [APP ...]    (default: compiler)
#
# Environment: ATOMVM_CMAKE_ARGS, the CMake options of the shipped build.
# Reads   the variant's directory as ab_build.sh left it, otp/ (OTP's sources)
# Writes  AtomVM/build.pgo/ in the variant's directory, OUTPUT
#
# The runtime is built once more, instrumented (build_instrumented.sh), with
# the variant's own erlc.avm. OUTPUT is what count_runtime_calls.sh prints,
# with every function that ran, after '#' lines that say how it was obtained;
# ab_runtime_calls.py compares the files of several variants.

set -euo pipefail

if [ $# -lt 3 ]; then
    echo "usage: ab_count_calls.sh NAME ARCH OUTPUT [APP ...]" >&2
    exit 1
fi

NAME="$1"
ARCH="$2"
OUTPUT="$3"
shift 3
if [ $# -eq 0 ]; then
    set -- compiler
fi

ROOT="$(python3 ab_variants.py --directory "${NAME}")"
PROFILE="${PWD}/${ROOT}/profile"
export ATOMVM_DIR="${ROOT}/AtomVM"
export ERLC_AVM="${ROOT}/erlc/erlc.avm"
export ERLC_INSTRUMENTED="${ROOT}/erlc-instrumented"
export INSTRUMENTATION_LOG="${ROOT}/instrumentation.txt"

# Only atomic counters are exact with several schedulers. On aarch64 the
# atomic helpers of libgcc break the runtime, so they are not even tried.
# Plain counters are a last resort, and the comparison says when they were.
if [ "${ARCH}" = "aarch64" ]; then
    export INSTRUMENTATIONS="atomic-inline single"
else
    export INSTRUMENTATIONS="atomic single"
fi
./build_instrumented.sh "${ARCH}" "${PROFILE}"

# The profile is written when the process exits.
COMPILED="$(python3 - "${ERLC_INSTRUMENTED}" "$@" <<'EOP'
import os
import sys
from pathlib import Path
import bench_otp_erlc as corpus

erlc, wanted = os.path.abspath(sys.argv[1]), sys.argv[2:]
otp = Path("otp")
inc_base = corpus.base_includes(otp)
sources = dict(corpus.apps(otp))
for app in wanted:
    if app not in sources:
        sys.exit(f"FAIL: no application {app} in {otp}")
    srcdir = sources[app]
    files = sorted(srcdir.glob("*.erl"))
    inc = (["-I", str(srcdir), "-I", str(srcdir.parent / "include")]
           + inc_base + corpus.APP_MACROS.get(app, []))
    elapsed, produced = corpus.compile_batch(erlc, files, inc, 1200)
    print(f"{app}: {elapsed:.1f}s with the instrumented runtime", file=sys.stderr)
    if not produced:
        sys.exit(f"FAIL: the instrumented erlc compiled nothing of {app}")
    print(f"compiled: {app}, {len(produced)} of {len(files)} files")
EOP
)"

{
    sed 's/^/# /' "${INSTRUMENTATION_LOG}"
    printf '%s\n' "${COMPILED}" | sed 's/^/# /'
    echo
    ./count_runtime_calls.sh "${ATOMVM_DIR}/build.pgo" "${PROFILE}" 1000000
} > "${OUTPUT}"
grep -E '^#|functions ran|no coverage|no profile|gcov produced' "${OUTPUT}"
