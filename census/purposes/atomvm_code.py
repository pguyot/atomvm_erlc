#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Load AtomVM's code, counts and regions.
# paths.py tells where the inputs are.

"""AtomVM side: code, counts and regions per module."""
import gzip,re,bisect,pickle,os,sys
from collections import defaultdict
from pathlib import Path
from paths import *
class Mod: pass
def counts(side,app='compiler'):
    c=defaultdict(dict)
    with gzip.open(RES/f'{app}-{side}.offsets.tsv.gz','rt') as f:
        next(f)
        for l in f:
            m,o,n,e=l.rstrip('\n').split('\t'); o=int(o)//4; e=int(e); d=c[m]
            for i in range(o,o+int(n)): d[i]=e
    return c
def disas(m):
    out={}
    for l in open(H/f'dis/{m}.dis'):
        p=l.rstrip('\n').split('\t')
        if len(p)<2 or not p[0].strip().endswith(':'): continue
        try: a=int(p[0].strip()[:-1],16)//4
        except ValueError: continue
        ops=p[2] if len(p)>2 else ''
        ops=re.sub(r'\s*(;|//).*','',ops); ops=re.sub(r' <.*','',ops)
        out[a]=(p[1],ops)
    return out
def regions(m):
    r=[]
    for l in open(H/f'tables/{m}.txt').read().splitlines()[1:]:
        f=l.split(' '); k=f[0]; o=int(f[1])//4
        if k=='reuse': continue
        if k=='table': r.append((o,'frame','(jump table)',None))
        elif k=='end': r.append((o,'frame','(end)',None))
        elif k=='cold': r.append((o,'cold',f[2],int(f[3])//4))
        else: r.append((o,k,f[2],None))
    return r
def load(app='compiler'):
    p=f'atomvm-{app}'
    if cached(p): return read(p)
    c=counts('atomvm',app); fn=defaultdict(dict); ex=defaultdict(dict)
    import csv
    with gzip.open(RES/f'{app}-atomvm.regions.tsv.gz','rt',newline='') as f:
        f.readline()
        for row in csv.DictReader(f,delimiter='\t',quoting=csv.QUOTE_NONE,escapechar='\\'):
            if row['kind']=='op':
                fn[row['module']][int(row['offset'])//4]=row['function']; ex[row['module']][int(row['offset'])//4]=int(row['executions'])
    out={}
    for m in sorted(c):
        x=Mod.__new__(Mod); x=dict(name=m,counts=c[m],code=disas(m),regions=regions(m),fn=fn[m],ex=ex[m]); out[m]=x
    write(p,out); return out
if __name__=='__main__':
    d=load(); print(len(d), sum(sum(m['counts'].values()) for m in d.values()), sum(len(m['counts']) for m in d.values()))
