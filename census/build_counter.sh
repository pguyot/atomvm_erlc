#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Build what counts the executed instructions: QEMU's user mode emulation, for
# the architecture of this machine, and the plugin count_blocks.c.
#
# Usage: census/build_counter.sh OUTPUT_DIR
#
# Writes OUTPUT_DIR/qemu and OUTPUT_DIR/count_blocks.so.
#
# Environment: QEMU_VERSION and QEMU_SHA256, a release and its checksum. The
# packages of Ubuntu 24.04 cannot be used: they are built without plugins.
# Needs: a C compiler, curl, ninja, pkg-config, python3 with venv, glib.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:?usage: census/build_counter.sh OUTPUT_DIR}"
VERSION="${QEMU_VERSION:-10.0.16}"
SHA256="${QEMU_SHA256:-6b7fb4f4b68a5c499daf711ef5f73e6a0577f050ab95d49377459e67bbb41812}"
TARGET="$(uname -m)-linux-user"

mkdir -p "${OUT}"
OUT="$(cd "${OUT}" && pwd)"
SOURCE="${OUT}/qemu-${VERSION}"
TARBALL="${OUT}/qemu.tar.xz"

curl -fsSL --retry 5 --retry-all-errors -o "${TARBALL}" \
    "https://download.qemu.org/qemu-${VERSION}.tar.xz"
echo "${SHA256}  ${TARBALL}" | sha256sum -c -

# The firmware of the system emulation is most of the archive.
rm -rf "${SOURCE}"
tar -x -J -f "${TARBALL}" -C "${OUT}" --exclude='qemu-*/roms/*'
rm "${TARBALL}"

(
    cd "${SOURCE}"
    ./configure --target-list="${TARGET}" --enable-plugins --without-default-features \
        --disable-system --disable-tools --disable-docs --disable-werror
    ninja -C build "qemu-$(uname -m)"
)
cp "${SOURCE}/build/qemu-$(uname -m)" "${OUT}/qemu"

# $(pkg-config) gives a list of options, split on purpose.
# shellcheck disable=SC2046
"${CC:-cc}" -O2 -Wall -Wextra -shared -fPIC -I "${SOURCE}/include/qemu" \
    $(pkg-config --cflags glib-2.0) -o "${OUT}/count_blocks.so" "${HERE}/count_blocks.c"
rm -rf "${SOURCE}"
"${OUT}/qemu" --version | head -1
