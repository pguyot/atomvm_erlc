#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Say what the variants of the A/B experiment are, and compare the size of
# their code: the C runtime's and the native code of the modules in erlc.avm.
#
# Usage: ab_code_size.py --arch x86_64|aarch64 [--variants FILE]
#                        [--out FILE] [--tsv FILE]
#
# Reads the builds ab_build.sh left in ab-build/. The table goes to --out, and
# the native code of every module, in bytes, one column per variant, to --tsv.
#
#   runtime .text      the .text section of the AtomVM binary, which has
#                      Mbed-TLS, zlib, PCRE2 and the C library in it as well
#   runtime text+ro    what size(1) calls text: code and read-only data
#   native code        all native modules, jump tables included
#   (jump tables)      the part of it that is one branch per label
#   (outlined ...)     the part that is after the last function of a module:
#                      the fallbacks the JIT compiler emits out of line
#   erlc.avm           the whole archive

import argparse
import subprocess
import sys
from pathlib import Path

import ab_variants
import native_symbols


def output(cmd):
    """What cmd prints, or None if it cannot run."""
    try:
        return subprocess.run([str(word) for word in cmd], capture_output=True,
                              text=True, check=True).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"could not run {cmd[0]}: {exc}", file=sys.stderr)
        return None


def runtime_sizes(binary):
    """(.text section, text as size(1) counts it) of a binary, None if unknown."""
    section = text = None
    for line in (output(["size", "-A", "-d", binary]) or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == ".text":
            section = int(fields[1])
    berkeley = (output(["size", binary]) or "").splitlines()
    if len(berkeley) > 1:
        text = int(berkeley[1].split()[0])
    return section, text


def native_sizes(archive, arch):
    """({module: size}, jump tables, outlined fallbacks) of an archive.

    An experiment may change the layout native_symbols.py relies on. Its sizes
    are then missing, which is no reason not to measure it.
    """
    try:
        modules = native_symbols.load(archive, arch)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"cannot read the native code of {archive}: {exc!r}", file=sys.stderr)
        return {}, None, None
    parts = {"(jump table)": 0, "(outlined fallbacks)": 0}
    for _, ranges in modules.values():
        for _, size, name in ranges:
            if name in parts:
                parts[name] += size
    return ({module: size for module, (size, _) in modules.items()},
            parts["(jump table)"], parts["(outlined fallbacks)"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", default=ab_variants.VARIANTS_FILE)
    ap.add_argument("--arch", required=True, choices=sorted(native_symbols.ARCHITECTURES))
    ap.add_argument("--out", help="write the table to this file too")
    ap.add_argument("--tsv", help="write the size of every module to this file")
    args = ap.parse_args()

    variants = ab_variants.load(args.variants)
    names = [variant.name for variant in variants]
    rows = {label: {} for label in (
        "runtime .text", "runtime text+ro", "native code", "  (jump tables)",
        "  (outlined fallbacks)", "erlc.avm")}
    modules = {}
    lines = ["variants, the first one is the reference:", ""]
    for variant in variants:
        commit = output(["git", "-C", variant.checkout, "log", "-1", "--format=%H %s"])
        lines.append(f"{variant.name:<{ab_variants.MAX_NAME}} {variant.ref}")
        lines.append(f"{'':<{ab_variants.MAX_NAME}} {(commit or 'unknown commit').strip()}")
        section, text = runtime_sizes(variant.runtime)
        modules[variant.name], tables, outlined = native_sizes(variant.archive, args.arch)
        archive = variant.archive.stat().st_size
        for row, value in zip(rows.values(), (
                section, text, sum(modules[variant.name].values()) or None,
                tables, outlined, archive)):
            row[variant.name] = value

    lines += [""] + ab_variants.table("size, bytes", names, names[0],
                                      list(rows.items()), "{:,}".format)
    every = sorted(set().union(*modules.values()))
    lines.append("")
    lines.append("native modules: " + ", ".join(
        f"{len(modules[name])} in {name}" for name in names))
    for name in names[1:]:
        changed = sum(1 for module in every
                      if modules[name].get(module) != modules[names[0]].get(module))
        lines.append(f"{name}: the native code of {changed} module(s) has another size "
                     f"than in {names[0]}")

    report = "\n".join(lines) + "\n"
    print(report, end="")
    if args.out:
        Path(args.out).write_text(report)
    if args.tsv:
        with open(args.tsv, "w") as f:
            print("module", *names, sep="\t", file=f)
            for module in every:
                print(module, *(modules[name].get(module, "") for name in names),
                      sep="\t", file=f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
