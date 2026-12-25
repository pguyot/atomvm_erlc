#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# 2. The same for BeamAsm's code.
# paths.py tells where the inputs are.

"""Tell for what purpose each executed instruction of BeamAsm's code (arm64) is there."""
import pickle,sys
from collections import Counter,defaultdict
import beam_code as beam
from arm64_operands import *
from paths import read,write
HOME={'x25':0,'x26':1,'x27':2,'x28':3,'x15':4,'x16':5}
PIN={'x19':('sr',),'x20':('e',),'x21':('c_p',),'x22':('reds',),'x23':('hp',),'x24':('cix',),'sp':('msp',),'x29':('msp',)}
ARG=['x%d'%i for i in range(8)]
UNTAG={-8,-4}; MASKS={63,15,3,7,1,2,252}
CALLOPS=('i_call','call_','i_lambda','i_apply','i_generic','return','move_deallocate_return','move_call','dispatch')
opnames=beam.names()
def lines(x):
    """[(word, mnemonic, ops, op region name, count, label before)]"""
    s=x['shift']//4; out=[]; cur=None; lab=False; lastcall=None
    shared=x['name']=='(shared)'
    for o,k,v in x['listing']:
        if k=='c':
            if not shared and v in opnames: cur=v
        elif k=='l':
            lab=True
            if shared and v.startswith('global::'): cur='shared:'+v[8:]
        elif k=='i':
            out.append((o//4+s,v[0],parse_ops(v[1]),cur,x['counts'].get(o//4+s,0),lab,v[2],v[3],v[1])); lab=False
        elif k=='d': lab=True
    return out
def classify(x):
    L=lines(x); C={}; st={}; n=len(L)
    def reader(i,reg):
        for j in range(i+1,min(i+30,n)):
            w,mn,ops,cur,c,lab,part,parts,_=L[j]
            if mn=='mov' and part>0: continue
            R,W=rw(mn,ops)
            if reg in R: return j
            if mn in('bl','blr'): return j if reg in ARG else None
            if reg in W: return None
            if mn in('b','br','ret'): return j if reg in ARG else None
        return None
    flags=None; prev=None
    veneer={}
    for i,(w,mn,ops,cur,c,lab,part,parts,_) in enumerate(L):
        if mn=='br' and i>=3 and L[i-1][1]=='mov' and L[i-1][2][0][1]=='x14' and ops[0][1]=='x14' and L[i-1][2][1][0]=='i':
            j=i
            while j>0 and L[j-1][1]=='mov' and L[j-1][2][0][1]=='x14' and L[j-1][2][1]==L[i-1][2][1]: j-=1
            for q in range(j,i+1): veneer[q]=True
    for i,(w,mn,ops,cur,c,lab,part,parts,text) in enumerate(L):
        if lab and prev in('b','br','ret'): st={}; flags=None
        R,W=rw(mn,ops); g=lambda r:(PIN.get(r) or st.get(r) or (None,))[0]
        im=next((o[1] for o in ops if o[0]=='i'),None)
        k=None; new={}; cur=cur or ''
        iscall=cur.startswith(CALLOPS)
        if i in veneer: k='ccall.veneer'; 
        elif mn=='nop': k='nop'
        elif mn=='udf': k='other'
        elif mn in LOAD or mn in STORE:
            m=next((o for o in ops if o[0]=='m'),None); regs=[o[1] for o in ops if o[0]=='r']
            isl=mn in LOAD
            if m is None or (m[1] not in PIN and not REG.match(m[1])):
                k='const.import' if iscall or cur.startswith(('i_call_ext','call_light','i_bif','bif')) else 'const.literal'
                if isl: new[regs[0]]=('export',) if k=='const.import' else ('lit',)
            else:
                b=g(m[1]); off=m[2] if m[5]!='post' else 0; off=off or 0
                if b=='sr':
                    if 64<=off<112: k='ccall.reload_x' if isl else 'ccall.save_x'
                    elif off>=112 and off<64+8*1024: k='reg.x_load' if isl else 'reg.x_store'
                    else: k='other'
                elif b=='e':
                    if 'x30' in regs: k='cp'
                    else: k='reg.y_load' if isl else 'reg.y_store'
                elif b=='c_p':
                    if off in(80,88,112): k='ccall.reload_he' if isl else 'ccall.save'
                    else: k='process'; 
                    if isl:
                        for r in regs: new[r]=('pfield',)
                elif b=='msp': k='ccall.push'
                elif b=='export' or (m[3]=='x24'): k='const.import'
                elif b=='pfield': k='process'
                elif isl:
                    if (off==-2 and m[3] is None and len(regs)==1) or (b=='ptr' and off==0 and m[3] is None):
                        j=reader(i,regs[0]); k='work.load'
                        if j is not None and (L[j][1] in FLAG or L[j][1] in('and','ands','lsr','cbz','cbnz') and (L[j][2][-1] in(('i',63),('i',6),('i',252)))) and not cur.startswith('get_list'):
                            k='type.header'; new[regs[0]]=('hdr',)
                    else: k='work.load'
                else: k='work.store'
        elif mn in('mov','movz','movk','movn'):
            d=ops[0][1]; s=ops[1]
            if s[0]!='r' or s[1]=='xzr':
                v=s[1] if s[0]=='i' else 0
                j=reader(i+parts-1-part,d); u=L[j][1] if j is not None else None
                if u in('bl','blr') : k='ccall.arg'
                elif u in('b','br','ret') and d in ARG: k='ccall.arg'
                elif u in('br',): k='ccall.addr'
                elif v is not None and v>=1<<40: k='ccall.addr' if (d in('x8','x14') and i+parts-part<n and L[i+parts-part][1]=='blr') else 'const.literal'
                elif v is not None and v&63==11: k='const.atom'
                else: k='const.imm'
                if j is not None and L[j][1]=='blr' and d not in ARG: k='ccall.addr'
                new[d]=('imm',)
            elif d in('x29','sp'): k='ccall.push'
            elif s[1]=='x29': k='ccall.push'
            else:
                j=reader(i,d); u=L[j][1] if j is not None else None
                if s[1]=='x0' and st.get('x0')==('ret',): k='ccall.ret'
                elif d in ARG and u in('bl','blr','b','br'): k='ccall.arg'
                elif d in HOME and s[1] in HOME: k='copy.move'
                elif d in HOME: k='copy.to_home'
                elif s[1] in HOME: k='copy.from_home'
                else: k='copy.scratch'
                new[d]=(st.get(s[1]) if s[1] not in PIN else PIN[s[1]]) if d not in HOME else None
        elif mn=='adr':
            k='reductions' if cur=='i_test_yield' else 'dispatch'
        elif mn=='b': 
            k='branch.next' if False else 'branch.jump'
            if iscall and cur.startswith(('i_call_only','i_call_last','move_call')): k='branch.call'
        elif iscond(mn): k='branch.cond:'+(flags or ('work.compare' if cur.startswith(('is_','i_is','bif_','i_select','shared:')) else '?'))
        elif mn in('bl','blr'):
            k='branch.call' if iscall else 'ccall.branch'
            for r in list(st):
                if r not in HOME: st.pop(r)
            new['x0']=('ret',)
        elif mn=='br': k='branch.indirect'
        elif mn=='ret': k='ccall.ret' if cur.startswith('shared:') else 'branch.indirect'
        elif mn in BR:
            t=g(ops[0][1])
            if t=='ret': k='ccall.ret'
            elif t=='pfield': k='process'
            elif mn in('tbz','tbnz') and ops[1][1] in(0,1): k='type.tag'
            else: k='branch.cond'
        elif mn in FLAG:
            ks=[g(r) for r in R]
            if 'ret' in ks: k='ccall.ret'
            elif 'room' in ks: k='alloc.check'
            elif 'reds' in ks: k='reductions'
            elif 'cix' in ks: k='dispatch'
            elif 'pfield' in ks: k='process'
            elif 'hdr' in ks or 'hdrtag' in ks: k='type.header'
            elif 'tagv' in ks: k='type.tag'
            elif mn=='tst' and im in MASKS: k='type.tag'
            elif mn=='ccmp' and flags in('type.header','type.tag') and im is not None and len(R)==2 and cur.startswith('i_is_tagged'): k='type.header'
            else: k='work.compare'
            flags=k
        else:
            d=W[0] if W else None; ks=[g(r) for r in R]; t=None
            if d=='x22': k='reductions'; flags=k
            elif d=='x20': k='frame.sp'
            elif d=='x23': k='work.hp'
            elif mn=='add' and ks[:1]==['hp'] and (reader(i,d) is not None and L[reader(i,d)][1]=='cmp'): k='alloc.check'; t=('room',)
            elif ks[:1]==['hp']: k='work.box' if im is not None else 'work.arith'
            elif mn=='sub' and ('hp' in ks or 'room' in ks): k='alloc.check'; t=('room',)
            elif mn in('and','ands') and im in UNTAG: k='type.untag'; t=('ptr',)
            elif mn in('and','ands') and im in MASKS:
                if ks[0]=='hdr': k='type.header'; t=('hdrtag',)
                elif ks[0]=='ret': k='ccall.ret'
                else: k='type.tag'; t=('tagv',)
            elif mn=='and' and im is None and i+1<n and L[i+1][1] in('and','tst','cmp') : k='type.tag'; t=('both',)
            elif mn in('csel','cset','csinc','csetm'): 
                k='const.imm' if 'x24' not in(d,) else 'dispatch'
                if d in HOME: k='work.compare'
            elif mn=='orr' and im is None and i+1<n and L[i+1][1] in('and','tst','tbz','tbnz'): k='type.tag'; t=('both',)
            elif mn in('lsr',) and ks[0]=='hdr': k='type.header'; t=('hdr',)
            elif 'ret' in ks and d not in HOME and len(R)==1: k='ccall.ret'
            elif 'pfield' in ks: k='process'
            else: k='work.arith'
            if mn in('adds','subs','ands') and flags!='reductions': flags=k
            if d and t: new[d]=t
            elif d: st.pop(d,None)
        if mn in LOAD or mn in('mov',):
            for r in W: 
                if r not in new: st.pop(r,None)
        for r,v in new.items():
            if v is None: st.pop(r,None)
            else: st[r]=v
        # a veneer's own class
        if cur in('i_breakpoint_trampoline',) and mn in('b','bl'): k='branch.jump'
        if cur in('int_code_end',): k='ccall.veneer'
        C[w]=k; prev=mn
    return C,L
if __name__=='__main__':
    d=beam.load(); tot=Counter(); out={}
    for m,x in d.items():
        C,L=classify(x); out[m]=C
        for w,mn,ops,cur,c,*_ in L: 
            if c: tot[C[w]]+=c
    write('kinds-beam',out)
    T=sum(tot.values()); print(T)
    for k,v in tot.most_common(): print(f'{k:28}{v/1e9:9.3f}{100*v/T:7.2f}%')
