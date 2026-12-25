<!--
 SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
-->

# What the instructions of the opcode census are for

`ab_census.sh` counts how often each machine instruction of the generated code is executed, for
AtomVM and for BEAM, on arm64. These scripts tell what each of these instructions is there for: test
a tag, copy a register to another one, load an atom, save the state before a call to C and so on.
They only read the results of a census: nothing is executed again.

## How to run them on a census artifact

Three directories are named by environment variables:

- `CENSUS_RESULTS`: what `ab_census.sh` wrote, i.e. the census part of the artifact of the A/B
  experiment;
- `CENSUS_WORK`: an empty directory, for the disassembled code and for caches (less than 1 GB for
  the compiler application);
- `ATOMVM_SOURCE`: a checkout of the revision of AtomVM that was measured, for the names of its
  primitives.

The archive that was measured is needed as well, `erlc-NAME.avm`, or its modules precompiled by the
JIT compiler of that revision. `prepare.py` also needs clang and LLVM's `objdump`, which macOS has;
set `CLANG` and `OBJDUMP` if they have other names.

```
cd census/purposes
export CENSUS_RESULTS=... CENSUS_WORK=... ATOMVM_SOURCE=...
python3 prepare.py compiler .../erlc-NAME.avm
python3 check_counts.py     # do the counts fit the code?
python3 atomvm_kinds.py     # the purpose of each instruction of AtomVM's code
python3 beam_kinds.py       # and of BEAM's
python3 table.py            # purposes by family of opcodes, side by side
python3 sizing.py           # what some changes of the backend would save
python3 runtime_calls.py    # the calls to C, by primitive
python3 constants.py        # atoms, imports and literals of each module
python3 side_by_side.py a lists 3920        # the code of the opcode at this offset, with its counts
python3 side_by_side.py b lists reverse/2   # the code of a function in BEAM
```

The three steps before `table.py` have to be run once, in this order. The purposes are told by rules
on the registers that the AArch64 backend and BeamAsm reserve, so `atomvm_kinds.py` has to follow
the backend when these change. The instructions that no rule recognizes are listed as `other`.
