#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# What the scripts of the A/B experiment (ab-experiment.yaml) share: the list
# of variants, where the build of each one is, and the table that compares
# them with the reference.
#
# Usage: ab_variants.py [FILE]
#        ab_variants.py --directory NAME
#
# Checks FILE (default: ab-variants.txt, which describes its own format) and
# prints one "NAME REF" line per variant. Prints every mistake and exits with
# status 1 if there is one.
#
# With --directory, prints where the variant NAME is built. The runtime and the
# archive have the paths of their sources in them, so directories whose names
# are not equally long would make builds of one revision differ in size, and in
# where their code and data end up in memory.

import re
import sys
from pathlib import Path

VARIANTS_FILE = "ab-variants.txt"
MAX_VARIANTS = 7
MAX_NAME = 16

NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
# Stricter than git: no reference needs more, and none can be read as an option.
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+@-]*")
# The benchmark calls BEAM's own erlc this.
RESERVED = {"beam"}


def directory(name):
    """Where a variant is built. No name ends with the character that pads it."""
    return Path("ab-build") / name.ljust(MAX_NAME, "_")


class Variant:
    """A revision of AtomVM, and where ab_checkout.sh and ab_build.sh put it."""

    def __init__(self, name, ref):
        self.name = name
        self.ref = ref
        self.checkout = directory(name) / "AtomVM"
        self.runtime = self.checkout / "build.release" / "src" / "AtomVM"
        self.archive = directory(name) / "erlc" / "erlc.avm"


def parse(text):
    """([Variant], [mistake]) of the contents of a variants file."""
    variants = []
    mistakes = []
    seen = {}
    for number, line in enumerate(text.splitlines(), 1):
        fields = re.sub(r"(^|\s)#.*", "", line).split()
        if not fields:
            continue
        if len(fields) != 2:
            mistakes.append(f"line {number}: expected NAME REF, got {' '.join(fields)!r}")
            continue
        name, ref = fields
        if not NAME.fullmatch(name):
            mistakes.append(f"line {number}: the name {name!r} may only have letters, digits, "
                            "'.', '_' and '-', and starts and ends with a letter or a digit")
        elif len(name) > MAX_NAME:
            mistakes.append(f"line {number}: the name {name!r} is longer than "
                            f"{MAX_NAME} characters")
        elif name in RESERVED:
            mistakes.append(f"line {number}: the name {name!r} is reserved")
        elif name in seen:
            mistakes.append(f"line {number}: the name {name!r} is already used "
                            f"on line {seen[name]}")
        if not REF.fullmatch(ref):
            mistakes.append(f"line {number}: {ref!r} is not a branch, tag or commit")
        seen.setdefault(name, number)
        variants.append(Variant(name, ref))
    if not variants and not mistakes:
        mistakes.append("no variant: at least one NAME REF line is needed")
    if len(variants) > MAX_VARIANTS:
        mistakes.append(f"{len(variants)} variants, at most {MAX_VARIANTS} fit in a job")
    return variants, mistakes


def load(path=VARIANTS_FILE):
    """The variants of a file; exits with the list of mistakes if it has any."""
    try:
        text = Path(path).read_text()
    except (OSError, UnicodeDecodeError) as exc:
        sys.exit(f"{path}: {exc}")
    variants, mistakes = parse(text)
    if mistakes:
        sys.exit("\n".join(f"{path}: {mistake}" for mistake in mistakes))
    return variants


def difference(value, base, digits=2):
    """How far value is from base, in percent, or "=" if it is exactly the same."""
    if value is None or base is None:
        return "n/a"
    if value == base:
        return "="
    if base == 0:
        return "new"
    return f"{100 * (value / base - 1):+.{digits}f}%"


def table(label, names, reference, rows, form, digits=2, without=()):
    """Lines of a table: a value per name, then its difference from the reference.

    rows is a list of (text, {name: value or None}) and form turns a value into
    text. The names in without get no difference: they are not variants.
    """
    versus = f"vs {reference}"
    wide = {name: max([len(name)] + [len(form(row[name])) for _, row in rows
                                     if row.get(name) is not None] + [3])
            for name in names}
    apart = {name: max([len(versus)] + [len(difference(row.get(name), row.get(reference), digits))
                                        for _, row in rows])
             for name in names if name != reference and name not in without}
    first = max([len(label)] + [len(text) for text, _ in rows])

    header = f"{label:<{first}}"
    for name in names:
        header += f"  {name:>{wide[name]}}"
        if name in apart:
            header += f"  {versus:>{apart[name]}}"
    lines = [header, "-" * len(header)]
    for text, row in rows:
        line = f"{text:<{first}}"
        for name in names:
            value = row.get(name)
            line += f"  {'n/a' if value is None else form(value):>{wide[name]}}"
            if name in apart:
                line += f"  {difference(value, row.get(reference), digits):>{apart[name]}}"
        lines.append(line.rstrip())
    return lines


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--directory":
        print(directory(sys.argv[2]))
        return 0
    path = sys.argv[1] if len(sys.argv) > 1 else VARIANTS_FILE
    for variant in load(path):
        print(variant.name, variant.ref)
    return 0


if __name__ == "__main__":
    sys.exit(main())
