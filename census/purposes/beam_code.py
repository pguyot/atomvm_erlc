#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Load the listings of BeamAsm with their counts.
# paths.py tells where the inputs are.

"""BEAM side: listing lines with counts, per module."""
import sys,gzip,csv,pickle,re
from collections import defaultdict
from pathlib import Path
from paths import *; from atomvm_code import counts
from ab_census import move_size
DATA={".byte":1,".short":2,".word":4,".xword":8}
def names():
    s=set()
    with gzip.open(RES/'compiler-beam.regions.tsv.gz','rt',newline='') as f:
        f.readline()
        for r in csv.DictReader(f,delimiter='\t',quoting=csv.QUOTE_NONE,escapechar='\\'): s.add(r['name'])
    return s
OPLIKE=re.compile(r'^[a-z][a-zA-Z0-9_]*$')
def parse(path):
    """[(byte offset, kind, value)] kind: i=instruction (mnemonic,operands,part) op=op name label="""
    out=[]; off=0; text=True; current=None
    for line in open(path,errors='replace'):
        if line.startswith('.section'): text=line.split()[1]=='.text'
        elif not text: continue
        elif line.startswith('# '): out.append((off,'c',line[2:].strip()))
        elif line.startswith('    '):
            f=line.split(None,1); mn=f[0]; ops=f[1].strip() if len(f)>1 else ''
            if mn=='align': n=int(ops); off=(off+n-1)//n*n; continue
            n=1
            if mn=='mov':
                a=ops.split(','); n=move_size(a[0].strip(),a[1].strip())
            for k in range(n): out.append((off,'i',(mn,ops,k,n))); off+=4
        elif line.startswith('.'):
            d=line.split(None,1)[0]
            if d in DATA:
                n=DATA[d]*(line.count(',')+1); out.append((off,'d',d)); off+=n
        elif line.rstrip().endswith(':'): out.append((off,'l',line.rstrip()[:-1]))
    return out,off
def load(app='compiler'):
    p=f'beam-{app}'
    if cached(p): return read(p)
    c=counts('beam',app); rows=defaultdict(list)
    with gzip.open(RES/f'{app}-beam.regions.tsv.gz','rt',newline='') as f:
        f.readline()
        for r in csv.DictReader(f,delimiter='\t',quoting=csv.QUOTE_NONE,escapechar='\\'):
            rows[r['module']].append((int(r['offset']),r['kind'],r['name'],r['function'],int(r['executions'])))
    allnames={x[2] for v in rows.values() for x in v}
    out={}; lost=0
    for m in sorted(c):
        if m=='(shared)': L,size=parse(H/'listings/beam_asm_global.asm')
        else:
            q=H/f'listings/{m}.asm'
            if not q.exists() or any(r[2]=='(unattributed)' for r in rows[m]): lost+=sum(c[m].values()); print('no listing',m,sum(c[m].values())/1e6); continue
            L,size=parse(q)
        if m=='(shared)':
            lab={v:o for o,k,v in L if k=='l' and v.startswith('global::')}
            pairs=[(r[0],lab.get('global::'+r[3])) for r in rows[m]]
            sh={a-b for a,b in pairs if b is not None}; print('(shared) shifts',sh,[r[3] for r,(a,b) in zip(rows[m],pairs) if b is None])
            shifts=sh
        else:
            pos=defaultdict(set)
            for o,k,v in L:
                if k=='c': pos[v].add(o)
            cand=None
            for r in rows[m]:
                if r[1]!='op': continue
                s={r[0]-o for o in pos[r[2]]}
                cand=s if cand is None else cand&s
                if not cand: break
            shifts=cand or set()
        if len(shifts)!=1:
            if m!='(shared)': print('shift?',m,len(shifts)); 
            if not shifts: lost+=sum(c[m].values()); continue
        out[m]=dict(name=m,listing=L,shift=min(shifts),counts=c[m],rows=rows[m])
    print('lost',lost/1e6,'M'); write(p,out); return out
if __name__=='__main__':
    d=load(); print(len(d))
    # every count must fall on an instruction of the listing
    miss=0; tot=0
    for m,x in d.items():
        s=x['shift']//4; have={o//4+s for o,k,v in x['listing'] if k=='i'}
        t=sum(x['counts'].values()); mm=sum(e for i,e in x['counts'].items() if i not in have); tot+=t; miss+=mm
        if mm: print(m,'not on an instruction',mm)
    print(tot,miss)
