#!/bin/bash
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Build the AtomVM runtime instrumented for profile collection, and make sure
# the result can still compile before it is used to collect anything.
#
# Usage: build_instrumented.sh ARCH PROFILE_DIR
#
# Environment: ATOMVM_CMAKE_ARGS, the CMake options of the shipped build.
# Reads   AtomVM/ (source), _build/erlc.avm, AtomVM/build.release/src/AtomVM
# Writes  AtomVM/build.pgo/, variants/erlc-instrumented, instrumentation.txt
#
# These paths can be changed, all relative to the working directory:
#   ATOMVM_DIR           instead of AtomVM
#   ERLC_AVM             instead of _build/erlc.avm
#   ERLC_INSTRUMENTED    instead of variants/erlc-instrumented
#   INSTRUMENTATION_LOG  instead of instrumentation.txt
# and INSTRUMENTATIONS is the list of the ways of counting to try, in order,
# instead of all those below that apply to ARCH.
#
# The instrumentation is not neutral for a runtime that hands control to
# generated code under its own register convention: it adds code, and calls,
# at the top of every C function generated code enters. So there is more than
# one way of counting below, from the most accurate to the least intrusive,
# and the first whose runtime passes the smoke test is kept. A way that fails
# is not dropped silently: the crash and the entry points generated code calls
# are printed, since a runtime that breaks when instrumented says something
# about the runtime.
#
#   atomic          counters updated atomically; the runtime has one thread
#                   per scheduler, and plain increments lose counts
#   atomic-inline   aarch64 only: the same, without calling the libgcc
#                   helpers GCC uses by default for atomics on that target
#   single          plain increments, no call and no atomic sequence
#   single-edges    the same, and no value profiling (indirect call targets,
#                   divisors, block sizes), which is the part of the
#                   instrumentation that calls into libgcov

set -u

ARCH="$1"
PROFILE="$2"

ATOMVM_DIR="${ATOMVM_DIR:-AtomVM}"
AVM="${ERLC_AVM:-_build/erlc.avm}"
ERLC="${ERLC_INSTRUMENTED:-variants/erlc-instrumented}"
LOG="${INSTRUMENTATION_LOG:-instrumentation.txt}"
BUILD="${ATOMVM_DIR}/build.pgo"

diagnose() {
    echo "::group::Why the instrumented runtime ($1) does not work"
    local dir
    dir="$(mktemp -d)"
    printf -- '-module(canary).\n-export([f/0]).\nf() -> ok.\n' > "${dir}/canary.erl"
    timeout 120 "${ERLC}" -o "${dir}" "${dir}/canary.erl"
    echo "exit status of a one-file compile: $?"
    if ! command -v gdb > /dev/null; then
        sudo apt-get install -y gdb > /dev/null 2>&1
    fi
    if command -v gdb > /dev/null; then
        timeout 300 gdb -batch \
            -ex run \
            -ex bt \
            -ex 'info registers' \
            -ex 'x/24i $pc-48' \
            -ex 'x/12i $lr-24' \
            -ex 'thread apply all bt 8' \
            --args "${ERLC}" -o "${dir}" "${dir}/canary.erl" 2>&1 | tail -150
    fi
    # The entry points of generated code, instrumented and as shipped.
    local binary sym
    for binary in "${BUILD}/src/AtomVM" "${ATOMVM_DIR}/build.release/src/AtomVM"; do
        for sym in $(nm "${binary}" | awk '$3 ~ /^jit_(return|raise_error|allocate|term_compare)_pin/ { print $3 }'); do
            echo "--- ${binary}: ${sym}"
            objdump -d --no-show-raw-insn "--disassemble=${sym}" "${binary}" \
                | sed -n '/>:$/,$p' | head -48
        done
    done
    rm -rf "${dir}"
    echo "::endgroup::"
}

try() {
    local name="$1"
    local flags="$2"
    echo "::group::Instrumented runtime, ${name}: ${flags}"
    rm -rf "${PROFILE}"
    # $ATOMVM_CMAKE_ARGS is a list of options, split on purpose.
    # shellcheck disable=SC2086
    if ! cmake -S "${ATOMVM_DIR}" -B "${BUILD}" -G Ninja ${ATOMVM_CMAKE_ARGS} \
            "-DCMAKE_C_FLAGS=${flags}" > configure-instrumented.log 2>&1; then
        cat configure-instrumented.log
        echo "::endgroup::"
        return 1
    fi
    if ! cmake --build "${BUILD}" --target AtomVM > build-instrumented.log 2>&1; then
        tail -60 build-instrumented.log
        echo "::endgroup::"
        return 1
    fi
    ./splice_erlc.sh "${BUILD}/src/AtomVM" "${AVM}" "${ERLC}"
    echo "::endgroup::"
    if timeout 600 ./smoke_test.sh "${PWD}/${ERLC}"; then
        return 0
    fi
    diagnose "${name}"
    return 1
}

# -ftest-coverage adds nothing to the binary: it writes, next to each object,
# the notes gcov needs to turn the profile into execution counts by function,
# which count_runtime_calls.sh uses.
GENERATE="-fprofile-generate=${PROFILE} -ftest-coverage"
flags_of() {
    case "$1" in
        atomic) echo "-fprofile-update=atomic" ;;
        atomic-inline) echo "-fprofile-update=atomic -mno-outline-atomics" ;;
        single) echo "-fprofile-update=single" ;;
        single-edges) echo "-fprofile-update=single -fno-profile-values" ;;
        *) return 1 ;;
    esac
}

if [ -z "${INSTRUMENTATIONS:-}" ]; then
    if [ "${ARCH}" = "aarch64" ]; then
        INSTRUMENTATIONS="atomic atomic-inline single single-edges"
    else
        INSTRUMENTATIONS="atomic single single-edges"
    fi
fi

: > "${LOG}"
for name in ${INSTRUMENTATIONS}; do
    if ! flags="$(flags_of "${name}")"; then
        echo "FAIL: ${name} is not a way of counting this script knows" >&2
        exit 1
    fi
    if try "${name}" "${GENERATE} ${flags}"; then
        echo "instrumentation: ${name} (${flags})" | tee -a "${LOG}"
        # What the smoke test compiled is not part of the training.
        rm -rf "${PROFILE}"
        exit 0
    fi
    echo "instrumentation: ${name} does not work" | tee -a "${LOG}"
done

echo "FAIL: no instrumented runtime can compile" >&2
exit 1
