#!/bin/bash
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Check out the AtomVM revision of one variant of the A/B experiment.
#
# Usage: ab_checkout.sh NAME REF
#
# REF is a branch, a tag or a commit. Every variant gets a clone of its own,
# AtomVM/ in the directory ab_variants.py gives it, with the files of that
# revision and no history.
#
# Environment: ATOMVM_REPOSITORY (owner/name on GitHub), or ATOMVM_URL for a
# repository that is somewhere else.

set -euo pipefail

if [ $# -ne 2 ]; then
    echo "usage: ab_checkout.sh NAME REF" >&2
    exit 1
fi

NAME="$1"
REF="$2"
URL="${ATOMVM_URL:-https://github.com/${ATOMVM_REPOSITORY}.git}"
ROOT="$(python3 ab_variants.py --directory "${NAME}")"
DIR="${ROOT}/AtomVM"

# Fail instead of asking for a password when the repository does not exist.
export GIT_TERMINAL_PROMPT=0

fetch() {
    git -C "${DIR}" fetch -q --depth 1 origin "$1"
}

# A server gives a commit by its full hash only. An abbreviated one has to be
# looked up in the history, which is fetched without any file for that.
full_hash() {
    local history status=0
    history="$(mktemp -d)"
    git clone -q --bare --filter=tree:0 "${URL}" "${history}" \
        && git -C "${history}" rev-parse --verify --quiet "$1^{commit}" || status=1
    rm -rf "${history}"
    return "${status}"
}

rm -rf "${ROOT}"
mkdir -p "${ROOT}"
git -c init.defaultBranch=main init -q "${DIR}"
git -C "${DIR}" remote add origin "${URL}"

if ! fetch "${REF}"; then
    if ! [[ "${REF}" =~ ^[0-9a-f]{7,39}$ ]] || ! HASH="$(full_hash "${REF}")"; then
        echo "FAIL: ${NAME}: no branch, tag or commit ${REF} in ${URL}" >&2
        exit 1
    fi
    fetch "${HASH}"
fi
git -C "${DIR}" checkout -q --detach FETCH_HEAD
echo "${NAME}: ${REF} is $(git -C "${DIR}" log -1 --format='%H %s')"
