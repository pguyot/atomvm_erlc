#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Rebuild the C runtime of a standalone erlc guided by a profile of itself
# compiling Erlang. Native Linux builds with GCC only, x86_64 and aarch64.
#
#   1. build the runtime with counters in it (-fprofile-generate)
#   2. let it compile an OTP application: that writes the profile
#   3. build the runtime again with that profile (-fprofile-use)
#
# Only the C code is concerned: the archive of the compiler, which holds the
# native code generated from Erlang, is the one build_erlc.sh made.
#
# Usage: build_pgo.sh ATOMVM_BUILD OTP_SOURCE [APPLICATION...]
#
#   ATOMVM_BUILD   the Ninja build directory build_erlc.sh was given
#   OTP_SOURCE     an Erlang/OTP source tree of the release erlc is built for
#   APPLICATION    what the training compiles (default: compiler)
#
# By hand, from nothing but an AtomVM and an OTP source tree:
#
#   cmake -S AtomVM -B AtomVM/build.release -G Ninja -DCMAKE_BUILD_TYPE=Release \
#       -DAVM_DISABLE_JIT=OFF ...
#   cmake --build AtomVM/build.release --target AtomVM PackBEAM atomvmlib
#   ATOMVM_BUILD=$PWD/AtomVM/build.release ./build_erlc.sh
#   ./build_pgo.sh AtomVM/build.release otp
#
# Writes, under _build:
#
#   erlc              the profile-guided binary
#   erlc-plain        the binary build_erlc.sh made, for comparison
#   pgo/              the profile, the build logs and summary.txt
#
# Every stage has to succeed. _build/erlc is moved away before anything else, so
# a failure leaves no binary under that name, never the plain one.

set -euo pipefail

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

if [ $# -lt 2 ]; then
    echo "usage: build_pgo.sh ATOMVM_BUILD OTP_SOURCE [APPLICATION...]" >&2
    exit 1
fi

# Physical paths: GCC names the profile files after those.
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
RELEASE=$(CDPATH='' cd -- "$1" && pwd -P)
OTP=$(CDPATH='' cd -- "$2" && pwd -P)
shift 2
TRAINING=("${@:-compiler}")

OUT="$HERE/_build"
PGO="$OUT/pgo"
BUILD="$PGO/atomvm"
PROFILE="$PGO/profile"

# These would send the profile, or the errors about it, somewhere else.
unset GCOV_PREFIX GCOV_PREFIX_STRIP GCOV_ERROR_FILE

# --- set the plain binary aside --------------------------------------------------
# From here on, _build/erlc is either missing or profile-guided.
[ -f "$OUT/erlc.avm" ] || fail "no $OUT/erlc.avm, run build_erlc.sh first"
if [ ! -f "$OUT/erlc-plain" ]; then
    mv "$OUT/erlc" "$OUT/erlc-plain"
fi
rm -rf "$OUT/erlc" "$PGO"
mkdir -p "$PGO"

# --- the build to repeat -------------------------------------------------------
[ -f "$RELEASE/build.ninja" ] || fail "$RELEASE is not a Ninja build directory"
case "$RELEASE$PGO" in
    *[[:space:]]*) fail "compiler flags cannot carry a path with a space: $RELEASE, $PGO" ;;
esac

cached() {
    sed -n "s/^$1:[A-Z]*=//p" "$RELEASE/CMakeCache.txt"
}
SOURCE=$(cached CMAKE_HOME_DIRECTORY)
CC=$(cached CMAKE_C_COMPILER)
BASE_FLAGS=$(cached CMAKE_C_FLAGS)
"$CC" --version | sed -n 1p

# No "| grep -q" or "| head" in this script: with pipefail, a command that
# gets SIGPIPE because its reader has seen enough would count as a failure.
if [ -n "$("$CC" -dM -E - < /dev/null | grep __clang__ || true)" ]; then
    fail "$CC is clang, whose profiles work differently: only GCC is supported"
fi

# Generated code keeps two pointers of the VM in callee-saved registers, and
# the C functions it calls start by reading them there. Declaring a variable
# in a register does not reserve that register: the compiler may use it for
# something else before the read. Nothing comes before the read in an ordinary
# build, but in an instrumented one the counters do, and calls with them. On
# aarch64 GCC keeps values in these registers across these calls and the VM
# crashes at once. On x86_64 it happens not to, with no guarantee: there is a
# call before the read there too, when the profile of indirect calls is on. So
# the instrumented build does not let GCC use these registers at all.
#
# The dispatch loop, which sets them, does then not restore them for its
# caller. All the C code of the VM is built with the same flags and does not
# use them; the only other caller is glibc's start_thread, which keeps nothing
# in registers over the thread's function since it calls setjmp before it.
#
# The final build has nothing before the read and needs no reservation.
MACHINE=$("$CC" -dumpmachine)
case "$MACHINE" in
    aarch64*-linux*) PINNED="x19 x21" ;;
    x86_64*-linux*) PINNED="r13 r14" ;;
    *) fail "no profile-guided build for $MACHINE" ;;
esac
RESERVE=""
for reg in $PINNED; do
    grep -Eq "define JIT_PINNED_(JIT_STATE|CTX)_REG \"$reg\"" "$SOURCE/src/libAtomVM/jit.h" \
        || fail "AtomVM does not pin $reg any more: update the registers in build_pgo.sh"
    RESERVE="$RESERVE -ffixed-$reg"
done

# AtomVM revisions that define JIT_ENTRY_SHIM keep counters out of these C
# functions, which is another way to make them safe, but leaves them without a
# profile. With the registers reserved they can have one: define it as empty,
# in both builds because GCC only applies a profile to the code it was taken
# from. Older revisions do not know the macro.
#
# The scheduler threads share the counters, hence atomic updates. Even so a
# few counts do not add up in functions that never return; -fprofile-correction
# makes GCC smooth these out instead of stopping.
#
# No -fprofile-partial-training: it would give up on the branches the training
# never takes, which is a part of the gain, to protect code that the training
# does not reach. Compiling one OTP application reaches all that matters: the
# 28 applications it was not trained on gained as much.
SHIM="-DJIT_ENTRY_SHIM="
GENERATE="-fprofile-generate=$PROFILE -fprofile-update=atomic$RESERVE $SHIM"
USE="-fprofile-use=$PROFILE -fprofile-correction $SHIM"

# --- helpers -------------------------------------------------------------------
# Configure $BUILD, adding FLAGS to the C flags of the release build. They
# reach the link command as well. The instrumented runtime needs that to get
# the library that writes the profile, and with LTO this is where the code is
# generated: GCC does not take these flags from the object files.
#
# GCC names the profile of an object after the absolute path of that object, so
# the two builds have to happen in one directory. The first configuration is
# done without FLAGS: the feature tests CMake runs then give the same results
# as in the release build.
configure() {
    local flags="$1"
    if [ ! -f "$BUILD/build.ninja" ]; then
        # A line of the cache is NAME:TYPE=VALUE, just what -D takes. This
        # repeats every setting of the release build, given or detected.
        local settings
        mapfile -t settings < <(
            grep -E '^[A-Za-z0-9_.+-]+:(BOOL|STRING|PATH|FILEPATH|UNINITIALIZED)=' "$RELEASE/CMakeCache.txt" \
                | grep -vF "$(cached CMAKE_CACHEFILE_DIR)" | sed 's/^/-D/')
        run "$PGO/configure.log" cmake -S "$SOURCE" -B "$BUILD" -G Ninja "${settings[@]}"
    fi
    run "$PGO/configure.log" cmake "-DCMAKE_C_FLAGS=${BASE_FLAGS:+$BASE_FLAGS }$flags" "$BUILD"
    same_commands "$flags"
}

run() {
    local log="$1"
    shift
    # GCC's messages are read below, so ask for them in English.
    if ! LC_ALL=C "$@" >> "$log" 2>&1; then
        tail -n 60 "$log" >&2
        fail "$1 failed, see $log"
    fi
}

# Build the runtime from nothing, and write to LIST the profile of each object
# file this made. Every name looked for below comes from there. GCC names a
# profile after the absolute path of the object, with # for / and .gcda for .o.
# Objects of CMake's feature tests or of the stage before are deleted first, so
# those found afterwards are the ones this build compiled.
build() {
    local log="$1" list="$2"
    find "$BUILD" -name '*.o' -delete
    run "$log" cmake --build "$BUILD" --target AtomVM
    find "$BUILD" -name '*.o' | sed "s|\.o\$|.gcda|; s|/|#|g; s|^|$PROFILE/|" | sort > "$list"
}

# What Ninja will run in a build directory, with the directory's name removed.
commands() {
    local text directory
    directory=$(sed -n 's/^CMAKE_CACHEFILE_DIR:INTERNAL=//p' "$1/CMakeCache.txt")
    text=$(grep -E '^  (DEFINES|FLAGS|INCLUDES|LINK_FLAGS|LINK_LIBRARIES) = ' "$1/build.ninja" | sed 's/ *$//') \
        || fail "no compiler commands in $1/build.ninja"
    printf '%s\n' "${text//"$directory"/BUILD}"
}

# Check that the C code is compiled and linked as in the release build, except
# for FLAGS, and that no command misses these.
same_commands() {
    local flags="$1" ours without
    ours=$(commands "$BUILD")
    without=$(printf '%s\n' "$ours" | grep '^  FLAGS = ' | grep -vF -- " $flags" || true)
    [ -z "$without" ] || fail "commands without the flags $flags:
$without"
    if ! diff <(commands "$RELEASE") <(printf '%s\n' "${ours//" $flags"/}") > "$PGO/commands.diff"; then
        head -n 20 "$PGO/commands.diff" >&2
        fail "$BUILD is not configured like $RELEASE, see $PGO/commands.diff"
    fi
}

# --- 1. instrumented runtime -----------------------------------------------------
echo "==> 1/3 instrumented runtime: $GENERATE"
configure "$GENERATE"
build "$PGO/instrumented.log" "$PGO/objects.txt"
"$HERE/splice_erlc.sh" "$BUILD/src/AtomVM" "$OUT/erlc.avm" "$PGO/erlc-instrumented"

# Which of these are linked in? The runtime holds the names of the files it will
# write. Ask it about each name we know, and never take a name from it: nothing
# marks where a string starts, and the linker may well put a name right after
# some other text.
LC_ALL=C grep -aoF -f "$PGO/objects.txt" "$BUILD/src/AtomVM" | sort -u > "$PGO/expected.txt" || true
[ -s "$PGO/expected.txt" ] || fail "the instrumented runtime has no counters"
comm -23 "$PGO/objects.txt" "$PGO/expected.txt" > "$PGO/unlinked.txt"

# --- 2. training -------------------------------------------------------------------
echo "==> 2/3 training: ${TRAINING[*]}"
python3 -u "$HERE/pgo_workload.py" train --otp "$OTP" \
    --plain "$OUT/erlc-plain" --instrumented "$PGO/erlc-instrumented" "${TRAINING[@]}"

# This also proves the list right: an object that was wrongly believed not to be
# linked in has written a profile that nobody expects.
if ! diff "$PGO/expected.txt" <(find "$PROFILE" -type f -name '*.gcda' -size +0 | sort); then
    fail "the training did not write these profiles (<), or wrote these unexpected ones (>)"
fi
tar -C "$PGO" -czf "$PGO/profile.tar.gz" profile

# --- 3. profile-guided runtime -------------------------------------------------------
echo "==> 3/3 profile-guided runtime: $USE"
configure "$USE"
build "$PGO/final.log" "$PGO/objects-final.txt"
diff "$PGO/objects.txt" "$PGO/objects-final.txt" \
    || fail "the two builds did not compile the same files (<: instrumented, >: final)"

# GCC stops on a profile that does not match the code (-Wcoverage-mismatch is
# an error by default, and stays one). It only warns when there is no profile
# at all, and compiles without. This cannot be made an error: there is no
# profile for an object of the static library that nothing links in, debug.c
# for one. So GCC has to complain about each of these objects, which shows that
# it does complain, and about nothing else.
grep -F 'profile count data file not found' "$PGO/final.log" > "$PGO/complaints.txt" || true
LOST=$(grep -vF -f "$PGO/unlinked.txt" "$PGO/complaints.txt" || true)
[ -z "$LOST" ] || fail "GCC did not find these profiles:
$LOST"
SILENT=$(comm -23 "$PGO/unlinked.txt" <(grep -oF -f "$PGO/unlinked.txt" "$PGO/complaints.txt" | sort -u))
[ -z "$SILENT" ] || fail "GCC did not say that there is no profile for these, would it for others?
$SILENT"

"$HERE/splice_erlc.sh" "$BUILD/src/AtomVM" "$OUT/erlc.avm" "$OUT/erlc"
"$HERE/verify_pgo.sh" "$OUT/erlc" "$PROFILE"

{
    echo "compiler:           $("$CC" --version | sed -n 1p)"
    echo "instrumented build: $GENERATE"
    echo "training:           ${TRAINING[*]}"
    echo "final build:        $USE"
    echo "objects:            $(wc -l < "$PGO/expected.txt") with a profile, $(wc -l < "$PGO/unlinked.txt") not part of the runtime"
    echo "functions without a profile: $(grep -c 'not found in profile data' "$PGO/final.log" || true)"
    echo
    size "$RELEASE/src/AtomVM" "$BUILD/src/AtomVM"
} | tee "$PGO/summary.txt"
