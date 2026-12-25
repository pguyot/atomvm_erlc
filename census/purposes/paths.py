#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Where the inputs and the caches of these scripts are.
# paths.py tells where the inputs are.

"""Where the inputs and the caches are, and how the caches are stored.

CENSUS_WORK     a directory that has
                  dis/MODULE.dis      objdump -d of the native code of each precompiled module
                  tables/MODULE.txt   the region tables that census_recorder wrote for them
                  listings/*.asm      the listings of BeamAsm (erl +JDdump true), with beam_asm_global.asm
                and that receives the caches (*.pickle.gz)
CENSUS_RESULTS  the directory of the *.offsets.tsv.gz and *.regions.tsv.gz files of ab_census.sh
ATOMVM_SOURCE   a checkout of the measured revision; only for the names of the primitives
"""
import gzip,os,pickle,re,sys
from pathlib import Path
SCRIPTS=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(SCRIPTS))
H=Path(os.environ.get('CENSUS_WORK','.')).resolve()
RES=Path(os.environ.get('CENSUS_RESULTS',str(H/'results'))).resolve()
FAMILIES=str(SCRIPTS/'census/families.txt')
def cached(name): return (H/f'{name}.pickle.gz').exists()
def read(name):
    with gzip.open(H/f'{name}.pickle.gz','rb') as f: return pickle.load(f)
def write(name,value):
    with gzip.open(H/f'{name}.pickle.gz','wb',compresslevel=3) as f: pickle.dump(value,f,protocol=4)
def primitives():
    text=(Path(os.environ['ATOMVM_SOURCE'])/'libs/jit/src/primitives.hrl').read_text()
    return dict((int(b),a) for a,b in re.findall(r'-define\(PRIM_(\w+), (\d+)\)',text))
