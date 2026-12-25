#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# 3. Print the instructions executed per purpose, for each family of opcodes.
# paths.py tells where the inputs are.

import sys,pickle,beam_code as beam,beam_kinds
from collections import defaultdict,Counter
from atomvm_code import load
from paths import *
from ab_census import Families
F=Families(FAMILIES)
G=[('atom from the module',('const.atom',)),
('import/function entry',('const.import','branch.cond:const.import')),
('cp_base, module pointer',('const.codebase','const.module')),
('literal pointer',('const.literal',)),
('immediate in a register',('const.imm',)),
('x0-x3 write-through',('reg.home_store','nop')),
('x reg in memory: load',('reg.x_load',)),('x reg in memory: store',('reg.x_store',)),
('y reg load',('reg.y_load',)),('y reg store',('reg.y_store',)),
('reg-reg copy',('copy.from_home','copy.to_home','copy.move','copy.scratch')),
('C: state save',('ccall.save','ccall.save_x','ccall.push')),
('C: state reload',('ccall.reload_he','ccall.reload_x','ccall.lr')),
('C: address, veneer',('ccall.addr','ccall.veneer')),
('C: args, call, result',('ccall.arg','ccall.branch','ccall.ret','branch.cond:ccall.ret','process','branch.cond:process')),
('tag test',('type.tag',)),('header test',('type.header',)),('untag',('type.untag',)),
('work: compare',('work.compare',)),('work: heap load',('work.load',)),('work: heap store',('work.store',)),
('work: hp bump, box',('work.hp','work.box')),('work: arithmetic',('work.arith',)),
('cond. branch: tag/header',('branch.cond:type.tag','branch.cond:type.header')),
('cond. branch: compare',('branch.cond:work.compare','branch.cond:work.arith','branch.cond')),
('jump',('branch.jump','branch.next')),
('return address, frame',('cp','frame.sp')),
('call/return dispatch',('dispatch','branch.cond:dispatch','branch.indirect','branch.call','jumptable')),
('heap/stack limit',('alloc.check','branch.cond:alloc.check')),
('reductions',('reductions','branch.cond:reductions')),
('everything else',('other','branch.cond:?'))]
gof={k:g for g,ks in G for k in ks}
def atom_rows():
    d=load(); K=read('kinds-atomvm'); T=defaultdict(Counter)
    for m,x in d.items():
        r=x['regions']; ri=0; code=sorted(x['counts'])
        for i in code:
            while ri+1<len(r) and r[ri+1][0]<=i: ri+=1
            kind,name=r[ri][1],r[ri][2]
            if kind=='shared': name='shared:'+name
            T[(F.of('atomvm',name) or 'other',name)][K[m][i]]+=x['counts'][i]
    return T
def beam_rows():
    d=beam.load(); K=read('kinds-beam'); T=defaultdict(Counter)
    import bisect
    for m,x in d.items():
        rw_=sorted(x['rows'],key=lambda r:r[0]); st=[r[0]//4 for r in rw_]
        for w,mn,ops,cur,c,*_ in beam_kinds.lines(x):
            if c:
                k=K[m][w]; r=rw_[bisect.bisect_right(st,w)-1]
                cur=r[2] if r[2].startswith('shared:') or r[1]!='shared' else 'shared:'+r[2]
                fam=F.of('beam',cur or '') or 'other'
                T[(fam,cur)][k]+=c
    return T
if __name__=='__main__':
    A=atom_rows(); B=beam_rows(); write('rows',(A,B))
    a=Counter();b=Counter()
    for v in A.values(): a.update(v)
    for v in B.values(): b.update(v)
    ta,tb=sum(a.values()),sum(b.values()); print(ta,tb)
    miss=[k for k in set(a)|set(b) if k not in gof]; print('ungrouped',miss)
    print(f"{'class':28}{'AtomVM G':>9}{'share':>7}{'BEAM G':>9}{'share':>7}{'diff':>8}{'of gap':>8}")
    for g,ks in G:
        x=sum(a[k] for k in ks); y=sum(b[k] for k in ks)
        print(f"{g:28}{x/1e9:9.3f}{100*x/ta:6.1f}%{y/1e9:9.3f}{100*y/tb:6.1f}%{(x-y)/1e9:8.3f}{100*(x-y)/(ta-tb):7.1f}%")
    fams=[f for f in F.names]; 
    for side,T in(('AtomVM',A),('BEAM',B)):
        M=defaultdict(Counter)
        for (f,n),v in T.items():
            for k,e in v.items(): M[f][gof[k]]+=e
        order=sorted(M,key=lambda f:-sum(M[f].values()))
        print('\n'+side); print(f"{'':28}"+''.join(f"{f[:10]:>11}" for f in order))
        for g,_ in G: print(f"{g:28}"+''.join(f"{M[f][g]/1e9:11.3f}" if M[f][g]>=5e5 else f"{'.':>11}" for f in order))
        print(f"{'total':28}"+''.join(f"{sum(M[f].values())/1e9:11.3f}" for f in order))
