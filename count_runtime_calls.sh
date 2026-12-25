#!/bin/bash
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Count the calls generated code made into the C runtime while the profile was
# collected, by entry point.
#
# Usage: count_runtime_calls.sh BUILD_DIR PROFILE_DIR [TOP]
#
# A profile for PGO is, among other things, an exact count of how many times
# every C function ran. Generated code enters the runtime through the functions
# of jit.c (the table of primitives), so their counts say how often it leaves
# native code, and for what: a sampling profiler cannot, since most of these
# functions are a handful of instructions.
#
# gcov wants the profile next to the notes the compiler wrote beside each
# object, under the same name; -fprofile-generate=DIR stored it in DIR under a
# name made of the object's whole path.

set -eu

BUILD="$(cd "$1" && pwd)"
PROFILE="$2"
TOP="${3:-70}"

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

total=0
for source in jit.c bif.c nifs.c; do
    notes="$(find "${BUILD}" -name "${source}.gcno" | head -1)"
    if [ -z "${notes}" ]; then
        echo "no coverage notes for ${source} under ${BUILD}"
        continue
    fi
    object="${notes%.gcno}"
    data="${PROFILE}/$(printf '%s' "${object}.gcda" | tr '/' '#')"
    if [ ! -f "${data}" ]; then
        echo "no profile for ${source}: ${data}"
        continue
    fi
    cp "${notes}" "${WORK}/${source}.gcno"
    cp "${data}" "${WORK}/${source}.gcda"
    (cd "${WORK}" && gcov -b -o "${WORK}/${source}.o" "${source}" > "gcov-${source}.log" 2>&1) || true
    if [ ! -f "${WORK}/${source}.gcov" ]; then
        echo "gcov produced nothing for ${source}:"
        tail -5 "${WORK}/gcov-${source}.log"
        continue
    fi
    # "function NAME called COUNT returned P% blocks executed Q%"
    awk '$1 == "function" && $3 == "called" && $4 > 0 { print $4, $2 }' \
        "${WORK}/${source}.gcov" | sort -rn > "${WORK}/${source}.calls"
    calls="$(awk '{ sum += $1 } END { printf "%d", sum }' "${WORK}/${source}.calls")"
    echo "${source}: $(wc -l < "${WORK}/${source}.calls") functions ran, ${calls} calls in all"
    if [ "${source}" = "jit.c" ]; then
        total="${calls}"
    fi
    echo
    printf '%16s  %s\n' "calls" "function of ${source}"
    head -n "${TOP}" "${WORK}/${source}.calls" | awk '{ printf "%16d  %s\n", $1, $2 }'
    echo
done
