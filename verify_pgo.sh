#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Check that the C runtime inside a standalone binary was built from a profile.
#
# This reads the binary itself, not the logs of the build that is supposed to
# have made it: GCC records in the debug information the options each source
# file was compiled with. Every C file of AtomVM must have been compiled with
# -fprofile-use, and there must be exactly one profile for each. The
# instrumented runtime of the training must not pass either.
#
# Usage: verify_pgo.sh BINARY PROFILE_DIR

set -euo pipefail

if [ $# -ne 2 ]; then
    echo "usage: verify_pgo.sh BINARY PROFILE_DIR" >&2
    exit 1
fi
BIN="$1"
PROFILE="$2"

# "yes FILE" or "no FILE" for each C file of AtomVM, by use of a profile.
# readelf's exit status says nothing useful: it can be 1 for a mere warning.
# Were it to stop halfway, the comparison with the profiles below would fail.
UNITS=$({ readelf -W --debug-dump=info --dwarf-depth=1 "$BIN" || true; } | awk '
    /DW_AT_producer/ { producer = $0 }
    /DW_AT_name/ && producer ~ /GNU C[0-9]/ && $NF ~ "/src/(libAtomVM|platforms)/" {
        print (producer ~ / -fprofile-use=/ && producer !~ / -fprofile-generate/ ? "yes" : "no"), $NF
        producer = ""
    }')
if [ -z "$UNITS" ]; then
    echo "FAIL: $BIN has no debug information about the C files of AtomVM" >&2
    exit 1
fi

status=0
PLAIN=$(sed -n 's/^no //p' <<< "$UNITS")
if [ -n "$PLAIN" ]; then
    echo "FAIL: compiled without a profile:" >&2
    echo "$PLAIN" >&2
    status=1
fi

# A profile is named after the object file, which is named after the source:
# the path with # for /, then FILE.c.gcda.
if ! diff <(sed 's|.*/||' <<< "$UNITS" | sort) \
        <(find "$PROFILE" -name '*.gcda' -size +0 | sed 's/.*#//; s/\.gcda$//' | sort) >&2; then
    echo "FAIL: C files without a profile (<) or profiles without a C file (>)" >&2
    status=1
fi

SYMBOLS=$(nm "$BIN")
if grep -q ' __gcov_' <<< "$SYMBOLS"; then
    echo "FAIL: $BIN has counters, it is the instrumented runtime" >&2
    status=1
fi

if [ "$status" -eq 0 ]; then
    echo "OK: profile-guided, all $(grep -c . <<< "$UNITS") C files of the runtime"
fi
exit "$status"
