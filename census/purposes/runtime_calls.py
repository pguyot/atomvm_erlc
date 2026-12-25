#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Print the calls to each primitive and the instructions around them.
# paths.py tells where the inputs are.

import pickle,re
from collections import Counter,defaultdict
from atomvm_code import load; from paths import read,write
from arm64_operands import *
from atomvm_kinds import Classifier,U,target
from paths import primitives; PR=primitives()
d=load(); K=read('kinds-atomvm'); prim=defaultdict(Counter); O=Counter(); ops_of=defaultdict(Counter)
CC=('ccall.addr','ccall.arg','ccall.save','ccall.push'); AF=('ccall.lr','ccall.reload_he','ccall.reload_x','ccall.ret','branch.cond:ccall.ret','ccall.push','reg.home_store')
seen=set()
for m,x in d.items():
    c=Classifier(x); c.flow(); cnt=c.cnt; k=K[m]; code=c.code; used=set(); allc=x['code']
    P0=lambda j:(m,j)
    for i,e in cnt.items():
        mn,ops=code[i]
        if mn=='str' and ops[1][0]=='m' and ops[1][1]=='x19' and ops[1][2]==0: O['module switches']+=e
        if mn=='bl': O['stub calls']+=e
        if mn not in('blr','br'): continue
        t=(c.IN.get(i) or {}).get(ops[0][1],U)[0]
        if mn=='br' and not(t and t[0]=='prim'): continue
        p=(PR.get(t[1]) if t and t[0]=='prim' else 'BIF pointer' if t and t[0]=='impbif' else str(t))+(' (tail)' if mn=='br' else ''); P=prim[p]; P['calls']+=e; ops_of[p][c.kind[i][2].partition('&')[0]]+=e
        j=i-1; g=0
        while g<10 and i-j<30:
            if j not in cnt: g+=1; j-=1; continue
            if k[j] in CC and j not in used: P[k[j]]+=cnt[j]; used.add(j); g=0
            elif k[j] in CC or code[j][0] in('blr','bl','br','ret','b'): break
            else: g+=3
            j-=1
        if mn=='br': continue
        P['ccall.branch']+=e; j=i+1; g=0
        while g<8 and j-i<34:
            if j not in cnt: g+=1; j+=1; continue
            if k[j] in AF and k[j]!='reg.home_store' and j not in used: P[k[j]]+=cnt[j]; used.add(j); g=0
            elif code[j][0] in('blr','bl','br'): break
            elif k[j] in CC: break
            else: g+=3
            j+=1
ks=['calls','ccall.addr','ccall.arg','ccall.branch','ccall.save','ccall.push','ccall.lr','ccall.reload_he','ccall.reload_x','ccall.ret','branch.cond:ccall.ret']
print(O)
print(f"{'primitive (M)':34}"+''.join(f'{q.split(".")[-1][:9]:>10}' for q in ks)+f"{'sum':>10}  opcodes")
tt=Counter()
for p,P in sorted(prim.items(),key=lambda z:-z[1]['calls']):
    tt.update(P)
    if P['calls']>2e5: print(f'{p:34}'+''.join(f'{P[q]/1e6:10.1f}' for q in ks)+f"{sum(P[q] for q in ks if q!='calls')/1e6:10.1f}  "+' '.join(f'{a}={b/1e6:.1f}' for a,b in ops_of[p].most_common(3)))
print(f"{'all':34}"+''.join(f'{tt[q]/1e6:10.1f}' for q in ks)+f"{sum(tt[q] for q in ks if q!='calls')/1e6:10.1f}")
