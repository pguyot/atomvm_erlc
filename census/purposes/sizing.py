#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Print what candidate changes of the backend would save.
# paths.py tells where the inputs are.

import pickle,re,sys
from collections import Counter,defaultdict
from atomvm_code import load; from paths import read,write
from arm64_operands import *
from atomvm_kinds import Classifier,HOME,U,target
from paths import primitives; PR=primitives()
d=load(); K=read('kinds-atomvm'); T=sum(sum(m['counts'].values()) for m in d.values())
S=Counter(); xl=Counter(); xs=Counter(); prim=defaultdict(Counter); bifs=Counter(); perop=defaultdict(Counter); imp=Counter()
def G(v): return f'{v/1e9:7.3f} G {100*v/T:5.2f}%'
for m,x in d.items():
    c=Classifier(x); c.flow(); cnt=c.cnt; code=c.code; k=K[m]; full={}
    def full_at(j):
        if j in code: return code[j]
        if j not in full:
            a=x['code'].get(j); full[j]=(a[0],parse_ops(a[1])) if a and a[0]!='<unknown>' else None
        return full[j]
    for i,e in cnt.items():
        mn,ops=code[i]; kk=k[i]; st=c.IN.get(i) or {}; name=c.kind[i][2]; op0=name.partition('&')[0]
        g=lambda r: st.get(r,U)[0]
        # A atoms
        if kk=='const.atom':
            S['atom.instr']+=e
            if mn in('add','orr'): S['atom.fetches']+=e; perop['atomfetch'][op0]+=e
        if kk=='const.import' and mn=='ldar': S['import.call_fetches']+=e
        if mn=='blr' and (g(ops[0][1]) or (0,))[0]=='impbif': S['import.bif_fetches']+=e; bifs[name]+=e
        # B
        if mn in LOAD+STORE:
            mm=next((o for o in ops if o[0]=='m'),None)
            if mm and mm[1]=='x21' and mm[2] is not None and 0x58<=mm[2]<0xe0 and mm[5]=='':
                n=(mm[2]-0x58)//8
                for q in range(sum(1 for o in ops if o[0]=='r')): (xl if mn in LOAD else xs)[(n+q)]+=e/ (2 if mn in('ldp','stp') else 1)
        # C
        if mn=='blr':
            t=g(ops[0][1]); p=PR.get(t[1]) if t and t[0]=='prim' else ('BIF/NIF pointer' if t and t[0]=='impbif' else str(t)); P=prim[p]; P['calls']+=e
            j=i-1
            while j in code and k[j] in('ccall.addr','ccall.arg','ccall.save','ccall.push'): P[k[j]]+=cnt[j]; j-=1
            j=i+1
            while j in code and k[j] in('ccall.lr','ccall.reload_he','ccall.reload_x','ccall.ret','branch.cond:ccall.ret','ccall.push'): P[k[j]]+=cnt[j]; j+=1
        # stores through
        if kk in('reg.home_store',): S['home.store']+=e
        if kk=='nop': S['nop']+=e
        # arity test: tst hdr,#0x3f ; b.ne L ; lsr ; cmp ; b.ne
        if mn=='lsr' and kk=='type.header':
            a=full_at(i-1); b=full_at(i-2)
            if a and b and iscond(a[0]) and b[0]=='tst':
                S['arity.tst_bne_lsr']+=cnt.get(i-1,0)+cnt.get(i-2,0)+e
            else: S['arity.lsr_alone']+=e; perop['lsralone'][op0]+=e
        # untag with uses
        if kk=='type.untag':
            r=ops[0][1]; j=i+1; single=pair=other=0
            for _ in range(30):
                z=full_at(j)
                if z is None or j not in cnt: break
                R,W=rw(*z)
                if r in R:
                    mm=next((o for o in z[1] if o[0]=='m'),None)
                    if z[0] in LOAD and mm and mm[1]==r and mm[3] is None and mm[5]=='' and mm[2]<=255-8:
                        if z[0]=='ldp': pair+=1
                        else: single+=1
                    else: other+=1
                if r in W: break
                if z[0] in('b','br','ret','blr'): break
                j+=1
            key='other use' if other else 'single loads' if not pair else 'with pairs'
            S['untag.'+key]+=e
        if kk in('branch.jump','branch.next'):
            tg=target(ops); z=full_at(tg)
            S['jump.to_next' if kk=='branch.next' else 'jump.to_jump' if z and z[0]=='b' else 'jump.other']+=e
            pz=full_at(i-1)
            if pz and iscond(pz[0]) and target(pz[1])==i+1: S['jump.over_next_cond']+=e
    # copies
    for i,e in cnt.items():
        if k[i] in('copy.from_home',):
            mn,ops=code[i]; r,h=ops[0][1],ops[1][1]; seen={(i+1,False)}; work=[(i+1,False)]; reads=late=0; destroyed=False; n=0; esc=False
            while work and n<600:
                j,dirty=work.pop(); n+=1; z=full_at(j)
                if z is None: continue
                R,W=rw(*z)
                if r in R:
                    reads+=1
                    if dirty: late+=1
                if z[0] in('bl','blr','br','ret'):
                    continue
                if r in W: continue
                nd=dirty or h in W
                if z[0]=='b': su=[target(z[1])]
                elif iscond(z[0]) or z[0] in BR: su=[target(z[1]),j+1]
                else: su=[j+1]
                for q in su:
                    if (q,nd) not in seen: seen.add((q,nd)); work.append((q,nd))
            key='dead' if reads==0 else 'needed' if late else 'removable'
            if n>=600: key='unknown'
            S['copyfrom.'+key]+=e; perop['copyfrom.'+key][c.kind[i][2].partition('&')[0]]+=e
        if k[i]=='copy.to_home':
            mn,ops=code[i]; h,r=ops[0][1],ops[1][1]; j=i-1; ok=None
            for _ in range(12):
                if j not in cnt: break
                R,W=rw(*code[j])
                if r in W: ok=True; break
                if h in R or h in W or isbranch(code[j][0]): ok=False; break
                j-=1
            S['copyto.removable' if ok else 'copyto.needed']+=e
    # equality with a constant
    r=x['regions']
    for q,(o,kind,name,own) in enumerate(r):
        if name not in('is_eq_exact','is_ne_exact'): continue
        en=r[q+1][0] if q+1<len(r) else o
        ex=x['ex'].get(o*1,0) 
        ins=[(j,cnt[j]) for j in range(o,en) if j in cnt]
        if not ins: continue
        tot=sum(b for a,b in ins); cat='const' if any(k[a]=='const.atom' for a,b in ins) else None
        first=next((a for a,b in ins if code[a][0] in FLAG),None)
        im=first is not None and any(o_[0]=='i' for o_ in code[first][1])
        if cat is None: cat='imm' if im else 'other'
        atom=sum(b for a,b in ins if k[a]=='const.atom'); cp=sum(b for a,b in ins if k[a].startswith('copy') or k[a].startswith('reg.'))
        base=cnt[first] if first is not None else 0
        S[f'eq.{cat}.total']+=tot; S[f'eq.{cat}.exec']+=cnt.get(o,0); S[f'eq.{cat}.atom']+=atom
        if cat!='other': S[f'eq.{cat}.beyond']+=tot-atom-cp-2*base
for a,b in sorted(S.items()): print(f'{a:28}{G(b)}')
print('\nx loads  ',{n:round(v/1e6,1) for n,v in sorted(xl.items())}); print('x stores ',{n:round(v/1e6,1) for n,v in sorted(xs.items())})
for a,b in perop.items(): print(a,[(q,round(w/1e9,3)) for q,w in b.most_common(8)])
print(); ks=['calls','ccall.addr','ccall.arg','ccall.save','ccall.push','ccall.lr','ccall.reload_he','ccall.reload_x','ccall.ret','branch.cond:ccall.ret']
print(f"{'primitive (M)':34}"+''.join(f'{q.split(".")[-1][:9]:>10}' for q in ks)+f"{'sum':>10}")
tt=Counter()
for p,P in sorted(prim.items(),key=lambda z:-z[1]['calls']):
    tt.update(P)
    if P['calls']>3e5: print(f'{str(p):34}'+''.join(f'{P[q]/1e6:10.1f}' for q in ks)+f"{sum(P[q] for q in ks if q!='calls')/1e6:10.1f}")
print(f"{'all':34}"+''.join(f'{tt[q]/1e6:10.1f}' for q in ks)+f"{sum(tt[q] for q in ks if q!='calls')/1e6:10.1f}")
print([(a,round(b/1e6,1)) for a,b in bifs.most_common(14)])
write('sizing',(S,xl,xs,prim))
