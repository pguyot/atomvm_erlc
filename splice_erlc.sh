#!/bin/sh
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Make a standalone erlc: an AtomVM binary, followed by the archive of the
# compiler, followed by a 16-byte trailer that says where the archive starts.
#
# The archive holds the compiler and its precompiled native code. It depends
# on the AtomVM revision and on the target, not on how the C code of AtomVM
# was compiled, so the plain and the profile-guided runtime share one.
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
python3 - "$EXE" "$SIZE" <<'PYTHON'
import struct, sys
with open(sys.argv[1], 'ab') as f:
    f.write(struct.pack('<Q', int(sys.argv[2])))
    f.write(b'ATOMVMv1')
PYTHON
chmod +x "$EXE"
echo "Built $EXE"
