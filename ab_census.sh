#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Count the machine instructions that the generated code of one variant and of
# BEAM executes for each BEAM opcode, while they compile whole applications.
#
# Usage: ab_census.sh NAME ARCH OUTPUT_DIR [APP...]
#
# Both compilers run once per application in QEMU's user mode emulation, which
# counts how often each block of code is executed. That gives exact numbers,
# not samples: there is no sampling error, no instruction next to the right
# one gets the count, and no performance monitoring unit is needed. What it
# does not give is time: an instruction that waits for memory is one
# instruction. Both compilers believe they run on the processor that QEMU
# emulates. Kernel instructions are not counted.
#
# Everything comes from what ab_build.sh built. The modules are precompiled
# once more by the JIT compiler of the variant's own checkout, compiled so that
# it takes notes (census/census_transform.erl), and ab_census.py checks that
# this gave the native code that is in the archive, byte for byte. Compiling
# with JIT_DWARF, which has the same information, does not: a stream that
# records DWARF makes the compiler emit longer branches.
#
# Environment: CENSUS_TOOLS, the directory census/build_counter.sh wrote to.
# Reads ab-results/bench.json for the files that are compiled, and
# ab-results/profile/generated-APP.txt, if it exists, to compare the totals.
#
# Writes to OUTPUT_DIR
#   census-APP.txt          the report
#   APP.tsv                 every instruction of both sides
#   APP-{atomvm,beam}.regions.tsv.gz
#                           every occurrence of an instruction that was executed
#   APP-{atomvm,beam}.offsets.tsv.gz
#                           how often each machine instruction was executed
#   APP-atomvm.tables.tar.xz, APP-beam.listings.tar.xz
#                           what was generated for which opcode
#   families.txt            the families of the report

set -euo pipefail

if [ $# -lt 3 ]; then
    echo "usage: ab_census.sh NAME ARCH OUTPUT_DIR [APP...]" >&2
    exit 1
fi

NAME="$1"
ARCH="$2"
OUTPUT="$3"
shift 3
APPS=("${@:-compiler}")

if [ "${ARCH}" != "aarch64" ]; then
    echo "FAIL: the listings of BEAM's code can only be read for aarch64, not ${ARCH}" >&2
    exit 1
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
TOOLS="$(cd "${CENSUS_TOOLS:?}" && pwd)"
ROOT="${PWD}/$(python3 ab_variants.py --directory "${NAME}")"
BUILD="${ROOT}/AtomVM/build.release"
JIT="${ROOT}/AtomVM/libs/jit"
WORK="${ROOT}/census"
rm -rf "${WORK}"
mkdir -p "${WORK}"/{jit,beams,tables,bin} "${OUTPUT}"
OUTPUT="$(cd "${OUTPUT}" && pwd)"
cp "${HERE}/census/families.txt" "${OUTPUT}/"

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

# erlc starts erl, erl starts erlexec, and that starts beam.smp from $BINDIR.
# Only the last one is to run in QEMU, so it gets a $BINDIR of its own.
BEAM_ROOT="$(erl -noshell -eval 'io:format("~s", [code:root_dir()]), halt().')"
BEAM_BIN="${BEAM_ROOT}/erts-$(erl -noshell \
    -eval 'io:format("~s", [erlang:system_info(version)]), halt().')/bin"
erl -noshell -eval '[io:format("~s~n", [I]) || I <- erts_debug:instructions()], halt().' \
    > "${WORK}/instructions.txt"
ln -s "${BEAM_BIN}"/* "${WORK}/bin/"
rm "${WORK}/bin/beam.smp"
cat > "${WORK}/bin/beam.smp" <<WRAPPER
#!/bin/sh
exec "${TOOLS}/qemu" -cpu max -plugin "${TOOLS}/count_blocks.so,out=\${CENSUS_BLOCKS}" \\
    "${BEAM_BIN}/beam.smp" "\$@"
WRAPPER
cat > "${WORK}/erl" <<WRAPPER
#!/bin/sh
ROOTDIR="${BEAM_ROOT}" BINDIR="${WORK}/bin" EMU=beam PROGNAME=erl
export ROOTDIR BINDIR EMU PROGNAME
exec "${WORK}/bin/erlexec" "\$@"
WRAPPER
chmod +x "${WORK}/bin/beam.smp" "${WORK}/erl"

# Both compilers have to do all of the work, or the comparison is worth nothing.
check() {
    local files
    files="$(find "$1" -name '*.beam' | wc -l)"
    echo "  compiled ${files} of $2 files"
    if [ "${files}" -ne "$2" ]; then
        grep -v '^native-map:' "$3" | tail -20 >&2
        return 1
    fi
}

for app in "${APPS[@]}"; do
    RUN="${WORK}/${app}"
    mkdir -p "${RUN}"/{atomvm,beam,listings,perf}
    # The same files and options as in the benchmark, with absolute paths:
    # BEAM writes the listings to the working directory.
    python3 ab_census.py arguments --results ab-results/bench.json --app "${app}" \
        > "${RUN}/arguments"
    mapfile -t ARGUMENTS < "${RUN}/arguments"
    FILES="$(grep -c '\.erl$' "${RUN}/arguments")"

    echo "==> ${app} with ${NAME}"
    AVM_DEBUG_NATIVE_MAP=1 "${TOOLS}/qemu" -cpu max \
        -plugin "${TOOLS}/count_blocks.so,out=${RUN}/atomvm.blocks" \
        "variants/erlc-${NAME}" -o "${RUN}/atomvm" "${ARGUMENTS[@]}" \
        > /dev/null 2> "${RUN}/native-map" || echo "  exit status $?"
    check "${RUN}/atomvm" "${FILES}" "${RUN}/native-map"
    python3 ab_census.py atomvm --archive "variants/erlc-${NAME}.avm" \
        --beams "${WORK}/beams" --tables "${WORK}/tables" --native-map "${RUN}/native-map" \
        --blocks "${RUN}/atomvm.blocks" --out "${OUTPUT}/${app}-atomvm"

    echo "==> ${app} with beam"
    (
        cd "${RUN}/listings"
        CENSUS_BLOCKS="${RUN}/beam.blocks" ERLC_EMULATOR="${WORK}/erl" \
            ERL_FLAGS="+JDdump true +JPperf map +JPperfdirectory ${RUN}/perf" \
            erlc -o "${RUN}/beam" "${ARGUMENTS[@]}" > /dev/null 2> "${RUN}/beam.log" \
            || echo "  exit status $?"
    )
    check "${RUN}/beam" "${FILES}" "${RUN}/beam.log"
    python3 ab_census.py beam --listings "${RUN}/listings" \
        --instructions "${WORK}/instructions.txt" --perf-map "${RUN}"/perf/perf-*.map \
        --blocks "${RUN}/beam.blocks" --out "${OUTPUT}/${app}-beam"

    python3 ab_census.py report --title "${app}, ${ARCH}" \
        --atomvm "${OUTPUT}/${app}-atomvm" --beam "${OUTPUT}/${app}-beam" \
        --families "${OUTPUT}/families.txt" --variant "${NAME}" \
        --profile "ab-results/profile/generated-${app}.txt" \
        --tsv "${OUTPUT}/${app}.tsv" > "${OUTPUT}/census-${app}.txt"
    tar -c -J -f "${OUTPUT}/${app}-atomvm.tables.tar.xz" -C "${WORK}" tables
    tar -c -J -f "${OUTPUT}/${app}-beam.listings.tar.xz" -C "${RUN}" listings
    rm -rf "${RUN}"
done
