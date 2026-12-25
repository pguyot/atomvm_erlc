#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# 0. Make the directory that the other scripts work in (CENSUS_WORK).
# paths.py tells where the inputs are.

"""Make the working directory out of what ab_census.sh wrote (CENSUS_RESULTS) and of the native
code that was measured.

    prepare.py APP ARCHIVE_OR_BEAM...

The arguments after APP are the archive that was measured, variants/erlc-NAME.avm, or its
precompiled modules. The code has to be the one that the tables of the results describe.
Needs clang and LLVM's objdump, which is the objdump of macOS; the environment variables CLANG
and OBJDUMP can name others. GNU objdump does not write operands in the form that is read here.
"""
import os,struct,subprocess,sys,tempfile
from pathlib import Path
from paths import H,RES
import native_symbols

def modules(path):
    data=Path(path).read_bytes()
    if path.endswith('.avm'): yield from native_symbols._beams(data)
    else: yield Path(path).stem,data

def disassemble(code,out,tmp):
    # What .incbin includes is data in an ELF file, and is not disassembled
    words=struct.unpack(f'<{len(code)//4}I',code[:len(code)//4*4])
    (tmp/'code.s').write_text('.text\n_s:\n'+''.join(f'.inst {w:#x}\n' for w in words))
    subprocess.run([os.environ.get('CLANG','clang'),'--target=aarch64-linux-gnu','-c',tmp/'code.s','-o',tmp/'code.o'],check=True)
    with open(out,'w') as f:
        subprocess.run([os.environ.get('OBJDUMP','objdump'),'-d','--no-show-raw-insn',tmp/'code.o'],stdout=f,check=True)

def main():
    if len(sys.argv)<3: sys.exit(__doc__)
    app=sys.argv[1]; (H/'dis').mkdir(parents=True,exist_ok=True)
    for name in (f'{app}-atomvm.tables.tar.xz',f'{app}-beam.listings.tar.xz'):
        subprocess.run(['tar','-x','-f',RES/name,'-C',H],check=True)
    described={p.stem for p in (H/'tables').glob('*.txt')}; done=set()
    with tempfile.TemporaryDirectory() as tmp:
        for path in sys.argv[2:]:
            for name,data in modules(path):
                name=name.removesuffix('.beam')
                chunk=native_symbols._chunks(data).get('avmN')
                if chunk is None or name not in described or name in done: continue
                disassemble(native_symbols._native_code(chunk,'aarch64')[1],H/f'dis/{name}.dis',Path(tmp)); done.add(name)
    print(f'{len(done)} modules, without code: {", ".join(sorted(described-done)) or "none"}')

if __name__=='__main__': main()
