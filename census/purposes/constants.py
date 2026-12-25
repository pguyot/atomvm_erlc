#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Print how many atoms, imports and literals the code of each module uses.
# paths.py tells where the inputs are.

from atomvm_code import load,H
from collections import Counter
import os,re
d=load(); T=Counter(); rows=[]
for m,x in d.items():
    code=x['code']; atoms=Counter(); imps=Counter(); lits=Counter(); cps=0; modp=0; atomic=0; noncontig=0; prims=0; last={}
    ks=sorted(code)
    for i in ks:
        mn,o=code[i]
        if mn=='ldr' and re.fullmatch(r'x\d+, \[x\d+, #0xd8\]',o) and not o.endswith('[x21, #0xd8]'):
            a=o.split(',')[0]; n=code.get(i+1)
            q=re.fullmatch(r'w\d+, \[(x\d+)(?:, #(0x[0-9a-f]+))?\]',n[1]) if n and n[0]=='ldr' else None
            if q and q.group(1)==a: atoms[int(q.group(2) or '0',16)//4]+=1
            else: noncontig+=1
            p=code.get(i-1); 
            if not(p and p[0]=='ldr' and p[1].endswith('[x19]')): modp+=1
        if mn=='ldr' and re.fullmatch(r'x\d+, \[x\d+, #0x90\]',o) and '[x21' not in o and '[x20' not in o:
            a=o.split(',')[0]; n=code.get(i+1); q=re.fullmatch(r'x\d+, \[(x\d+)(?:, #(0x[0-9a-f]+))?\]',n[1]) if n and n[0]=='ldr' else None
            if q and q.group(1)==a: imps[int(q.group(2) or '0',16)//8]+=1
        if mn=='ldr' and o=='x16, [x20, #0x70]':
            for j in range(i+1,i+8):
                n=code.get(j)
                if n and n[0]=='mov' and n[1].startswith('x0, #'): lits[int(n[1].split('#')[1],16)]+=1; break
        if mn=='ldr' and '[x20' in o: prims+=1
        if mn=='orr' and i-1 in code and code[i-1][1].startswith('x16, #'): cps+=1
    size=4*(max(code)+1)
    rows.append((size,m,sum(atoms.values()),len(atoms),sum(imps.values()),len(imps),sum(lits.values()),len(lits),cps,prims))
    T.update(size=size,atomsites=sum(atoms.values()),atoms=len(atoms),impsites=sum(imps.values()),imps=len(imps),litsites=sum(lits.values()),lits=len(lits),cps=cps,noncontig=noncontig,modp=modp,prims=prims,n=1)
rows.sort(reverse=True); print(T)
print(f"{'module':24}{'code':>9}{'atom sites':>11}{'atoms':>7}{'imp.sites':>10}{'imps':>6}{'lit.sites':>10}{'lits':>6}{'cp sites':>9}{'pool B':>8}")
for r in rows[:14]+rows[40:43]: print(f"{r[1]:24}{r[0]:9}{r[2]:11}{r[3]:7}{r[4]:10}{r[5]:6}{r[6]:10}{r[7]:6}{r[8]:9}{8*(r[3]+r[5]+r[7]+1):8}")
import statistics
print('over 1 MiB:',[ (r[1],r[0]) for r in rows if r[0]>1<<20]); print('pool median',statistics.median(8*(r[3]+r[5]+r[7]+1) for r in rows), 'sum',sum(8*(r[3]+r[5]+r[7]+1) for r in rows))
