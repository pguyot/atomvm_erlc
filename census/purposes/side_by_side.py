#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Print sites: a MODULE OFFSET [END] for AtomVM, b MODULE FUNCTION [OP...] for BEAM.
# paths.py tells where the inputs are.

import sys,pickle,beam_code as beam,beam_kinds,bisect
from atomvm_code import load; from paths import read,write
A=load(); KA=read('kinds-atomvm'); B=beam.load(); KB=read('kinds-beam')
def ours(m,off,upto=None):
    x=A[m]; r=x['regions']; i=next(q for q,z in enumerate(r) if z[0]==off//4 and (q+1==len(r) or r[q+1][0]>z[0]))
    e=(upto//4) if upto else r[i+1][0]; print(f"\nAtomVM {m}:{x['fn'].get(off//4)} {r[i][2]}")
    for j in range(off//4,e):
        n=x['counts'].get(j,0)
        if n: a=x['code'][j]; print(f"{n:>11,}  {a[0]:5}{a[1]:32}{KA[m][j]}")
def theirs(m,fn,ops=None,lo=None,hi=None):
    x=B[m]; L=beam_kinds.lines(x); rw=sorted(x['rows'],key=lambda r:r[0]); st=[r[0]//4 for r in rw]
    print(f"BEAM {m}:{fn} {ops or ''}"); 
    for w,mn,o,cur,c,lab,part,parts,text in L:
        if not c: continue
        r=rw[bisect.bisect_right(st,w)-1]
        if r[3].replace("'",'')!=fn: continue
        if ops and cur not in ops: continue
        if lo and not lo<=w*4<hi: continue
        print(f"{c:>11,}  {w*4:x} {mn:5}{text[:32]:32}{KB[m][w]:24}{cur}")
if __name__=='__main__':
    if sys.argv[1]=='a': ours(sys.argv[2],int(sys.argv[3]),int(sys.argv[4]) if len(sys.argv)>4 else None)
    else: theirs(sys.argv[2],sys.argv[3],sys.argv[4:] or None)
