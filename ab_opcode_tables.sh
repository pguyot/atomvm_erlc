#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Write down which BEAM opcode every byte of the native code of one variant was
# generated for: for ab_census.sh, and for ab_opcodes.py.
#
# Usage: ab_opcode_tables.sh NAME ARCH DIR
#
# The modules of the archive that ab_build.sh made are precompiled once more, by
# the JIT compiler of the variant's own checkout, compiled so that it takes notes
# (census/census_transform.erl).
#
# Writes to DIR
#   tables/MODULE.txt   the tables, see census/census_recorder.erl
#   beams/MODULE.beam   the precompiled modules, to check that their native code
#                       is that of the archive
#   jit/                the compiler that takes notes

set -euo pipefail

if [ $# -ne 3 ]; then
    echo "usage: ab_opcode_tables.sh NAME ARCH DIR" >&2
    exit 1
fi

NAME="$1"
ARCH="$2"
WORK="$3"

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${PWD}/$(python3 ab_variants.py --directory "${NAME}")"
BUILD="${ROOT}/AtomVM/build.release"
JIT="${ROOT}/AtomVM/libs/jit"
mkdir -p "${WORK}"/{jit,beams,tables}

echo "==> tables of the generated code of ${NAME}"
erlc -o "${WORK}/jit" "${HERE}/census/census_transform.erl" "${HERE}/census/census_recorder.erl"
erlc +debug_info -pa "${WORK}/jit" "+{parse_transform,census_transform}" \
    -I "${JIT}/include" -I "${JIT}/src" -o "${WORK}/jit" "${JIT}/src/jit.erl"
# The archive has the modules of the compiler, which build_erlc.sh collected,
# and those of AtomVM's own libraries.
BEAMS=()
while read -r module; do
    beam="${ROOT}/erlc/ebin/${module}.beam"
    if [ ! -f "${beam}" ]; then
        beam="$(find "${BUILD}/libs" -path "*/src/beams/${module}.beam" | head -1)"
    fi
    if [ -n "${beam}" ]; then
        BEAMS+=("${beam}")
    else
        echo "::warning::census: there is no ${module}.beam without native code"
    fi
done < <(python3 ab_census.py modules --archive "variants/erlc-${NAME}.avm")
erl -pa "${BUILD}/libs/jit/src/beams" -pa "${WORK}/jit" -noshell \
    -s census_recorder -s init stop -- "${ARCH}" "${WORK}/beams" "${WORK}/tables" "${BEAMS[@]}"
