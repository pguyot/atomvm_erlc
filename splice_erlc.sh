#!/bin/sh
#
# Copyright 2026 Paul Guyot <pguyot@kallisys.net>
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Make a standalone erlc from an AtomVM binary and an erlc.avm that
# build_erlc.sh already produced: the last step of build_erlc.sh on its own.
#
# The avm holds the compiler and its precompiled native code, and depends on
# the AtomVM revision and target only. So two builds of the same revision that
# differ in how the C code was compiled can share one avm, which is what makes
# them comparable: the Erlang side is the same bytes in both.
#
# Usage: splice_erlc.sh ATOMVM_BINARY ERLC_AVM OUTPUT

set -e

if [ $# -ne 3 ]; then
    echo "usage: splice_erlc.sh ATOMVM_BINARY ERLC_AVM OUTPUT" >&2
    exit 1
fi

ATOMVM="$1"
AVM="$2"
EXE="$3"

cp "$ATOMVM" "$EXE"
cat "$AVM" >> "$EXE"
SIZE=$(wc -c < "$AVM" | tr -d ' ')
python3 - "$EXE" "$SIZE" <<'EOF'
import struct, sys
with open(sys.argv[1], 'ab') as f:
    f.write(struct.pack('<Q', int(sys.argv[2])))
    f.write(b'ATOMVMv1')
EOF
chmod +x "$EXE"
echo "Built $EXE"
