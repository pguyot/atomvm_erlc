#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# 1. Tell the purpose of each executed instruction of AtomVM's native code.
# paths.py tells where the inputs are.

"""Tell for what purpose each executed instruction of AtomVM's generated code is there."""
import sys,pickle
from collections import defaultdict,Counter
from arm64_operands import *
from paths import read,write
HOME={'x25':0,'x26':1,'x27':2,'x28':3}
PIN={'x19':('js',),'x20':('prims',),'x21':('ctx',),'x22':('hp',),'x23':('e',),'x24':('reds',),'x30':('lr',),'sp':('msp',)}
U=(None,frozenset())
def entry():
    s={r:(t,frozenset()) for r,t in PIN.items()}
    return s
CLOB=['x%d'%i for i in range(18)]
def target(ops,code=None):
    for o in reversed(ops):
        if o[0]=='i': return o[1]//4
    return None
MASKS={0x3f,0xf,0x3,0x1,0x2,0x4,0x7}
UNTAG={0xfffffffffffffffc,-4}
class Classifier:
    def __init__(self,x):
        self.x=x; self.cnt=x['counts']; self.code={i:(x['code'][i][0],parse_ops(x['code'][i][1])) for i in x['counts']}
        self.uses=defaultdict(set); self.IN={}
        self.kind={}
        for a,b in zip(x['regions'],x['regions'][1:]+[(max(x['code'])+1,)]):
            for i in range(a[0],b[0]): self.kind[i]=a
    def succ(self,i):
        mn,ops=self.code[i]
        if mn=='b': return [target(ops)]
        if iscond(mn) or mn in BR: return [target(ops),i+1]
        if mn in('br','ret'): return []
        return [i+1]
    def flow(self):
        cnt=self.cnt; code=self.code; IN=self.IN; order=sorted(cnt)
        preds=defaultdict(int)
        jt=set()
        for i in order:
            if self.kind[i][1]=='frame' and code[i][0]=='b': jt.add(target(code[i][1]))
        inflow=defaultdict(int)
        work=[]
        have=set(cnt)
        reach=defaultdict(list)
        for i in order:
            if self.kind[i][1]=='frame': continue
            for s in self.succ(i):
                if s in have: reach[s].append(i)
        for i in order:
            if self.kind[i][1]=='frame' or i in jt or not reach[i] or any(self.kind[p][1]=='shared' and self.kind[i][1]!='shared' for p in reach[i]):
                IN[i]=entry(); work.append(i)
        # targets of blr/adr continuations have the fall through edge
        import heapq
        heapq.heapify(work); inq=set(work)
        self.jt=jt
        while work:
            i=heapq.heappop(work); inq.discard(i)
            if self.kind[i][1]=='frame': continue
            out=self.step(i,IN[i])
            for s in self.succ(i):
                if s not in have: continue
                if s not in IN: IN[s]=dict(out); ch=True
                else:
                    ch=False; t=IN[s]
                    for r in list(t):
                        o=out.get(r,U); a=t[r]
                        if o==a: continue
                        k=a[0] if a[0]==o[0] else None; p=a[1]|o[1] if k is not None else frozenset()
                        if (k,p)!=a:
                            t[r]=(k,p); ch=True
                if ch and s not in inq: heapq.heappush(work,s); inq.add(s)
    def step(self,i,st):
        mn,ops=self.code[i]; R,W=rw(mn,ops); st=dict(st)
        t=None
        g=lambda r: st.get(r,U)[0]
        P=frozenset([i])
        new={}
        if mn in LOAD:
            m=next((o for o in ops if o[0]=='m'),None); regs=[o[1] for o in ops if o[0]=='r']
            if m:
                b=g(m[1]); off=m[2] if m[5]!='post' else 0
                for k,r in enumerate(regs):
                    new[r]=(self.load(b,(off or 0)+8*k,m[3],g(m[3]) if m[3] else None),P)
                if m[5]: new[m[1]]=(b if b in(('msp',),('e',)) else ('cursor',),P)
        elif mn in STORE:
            m=next((o for o in ops if o[0]=='m'),None)
            if m and m[5]: new[m[1]]=st.get(m[1],U)
        elif mn=='mov':
            s=ops[1]
            if s[0]=='r': new[ops[0][1]]=st.get(s[1],U) if s[1] not in('x22',) else (('newptr',),P)
            else: new[ops[0][1]]=(('imm',s[1] if s[0]=='i' else None),P)
        elif mn in('movk','movz','movn'):
            new[ops[0][1]]=(('imm',None),st.get(ops[0][1],U)[1]|P)
        elif mn=='bl':
            for r in('x16','x17'): new[r]=(('stubret',),P)
            new['x30']=(('lr0',),P)
        elif mn=='blr':
            p=g(ops[0][1])
            for r in CLOB: st.pop(r,None)
            new['x0']=(('ret',p),P); new['x30']=(('lr0',),P)
        elif W:
            a=g(R[0]) if R else None; b=g(R[1]) if len(R)>1 else None
            im=next((o[1] for o in ops if o[0]=='i'),None); d=W[0]
            t=None
            if mn=='and' and im is not None and (im in UNTAG): t=('ptr',)
            elif mn in('and','ands') and im in MASKS: t=('hdrtag',) if a and a[0]=='hdr' else ('tagv',)
            elif mn=='and' and im is None and len(R)==2: t=a if a==b else ('both',)
            elif mn=='and' and a==('cp',): t=('cpoff',)
            elif mn=='lsl' and a==('aidx',): t=('aidx6',)
            elif mn in('add','orr') and a==('aidx6',): t=('atom',)
            elif mn=='lsr' and im==24: t=('modidx',)
            elif mn=='lsr' and im==6: t=('arity',)
            elif mn in('lsr','lsl') and a in(('cpoff',),('cp',),('modidx',),('cpbase',)): t=a
            elif mn=='ubfx' and a==('cp',): t=('cpoff',)
            elif mn=='orr' and (a==('cpbase',) or b==('cpbase',)): t=('newcp',)
            elif mn=='orr' and im in(1,2): t=('term',)
            elif mn=='adr': t=('code',)
            elif mn=='add' and a in(('code',),('ncode',)): t=('code',)
            elif mn in('sub',) and set(R)=={'x23','x22'}: t=('room',)
            elif mn in('sub','add','eor','orr') and (a in(('room',),('heapst',)) or b in(('room',),('heapst',))): t=a if a in(('room',),('heapst',)) else b
            elif d in PIN: t=PIN[d]
            elif mn in('add','sub') and a in(('ptr',),('cursor',)): t=('cursor',)
            elif mn=='subs' and d=='x24': t=('reds',)
            elif mn in('adds','subs','mul','smulh','sdiv','msub','add','sub','lsl','lsr','asr','orr','eor','neg','sxtw','ubfx','sbfx','sbfm'): t=('num',)
            new[d]=(t,P)
        for r,v in new.items(): st[r]=(None,v[1]) if r in HOME and v[0] and v[0][0] in('ret','stubret','atom') and mn=='mov' else v
        for r in W:
            if r not in new: st[r]=(None,P)
        for r,t in PIN.items():
            if r in('x19','x20','x21','x22','x23','x24','sp'): st[r]=(t,frozenset())
        return st
    def load(self,b,off,idx,it):
        if b is None: return None
        k=b[0]
        if k=='js': return {0:('module',),0x28:('cpbase',),0x30:('lr',),0x10:('reds',),0x18:('fpregs',)}.get(off,('js?',off))
        if k=='module': return {0xd8:('atab',),0x90:('imps',),0x30:('funs',),0x78:('ncode',),0:('modidx',)}.get(off,('mod?',off))
        if k=='atab': return ('aidx',)
        if k=='imps': return ('impf',)
        if k=='funs': return ('impf',)
        if k=='impf': return {0:('impft',),8:('impbif',)}.get(off,('impbif',))
        if k=='prims': return ('prim',off//8)
        if k=='ctx':
            if off==0: return ('glob',)
            if off in(8,0x20,0x1a0): return ('heapst',)
            if off==0xe0: return ('cp',)
            if 0x58<=off<0xe0: return ('term',)
            return ('ctx?',off)
        if k=='heapst': return ('heapst',)
        if k=='glob': return {0:('modtab',),8:('gatoms',)}.get(off,('glob?',off))
        if k=='gatoms': return ('gatoms',)
        if k=='modtab': return ('omod',)
        if k=='omod': return ('ncode',) if off==0x78 else ('omod?',off)
        if k=='e': return ('yval',)
        if k in('ptr',): return ('hdr',) if off==0 and idx is None else ('term',)
        if k=='cursor': return ('term',)
        return None
    # ---- second pass
    def reader(self,i,reg,limit=40):
        """first instruction after i, in straight line, that reads reg; None if overwritten"""
        j=i+1
        for _ in range(limit):
            if j not in self.code: return None
            mn,ops=self.code[j]; R,W=rw(mn,ops)
            if reg in R: return j
            if mn=='blr': return j if reg in('x0','x1','x2','x3','x4','x5') else None
            if mn=='bl': return j if reg in('x16','x17') else self.reader(j,reg,limit) 
            if reg in W: return None
            if mn in('br','ret'): return j if reg in('x0','x1','x2','x3','x4','x5') else None
            if mn=='b': j=target(ops); continue
            j+=1
        return None
    def classify(self):
        self.flow(); C={}; code=self.code
        for i in sorted(code):
            if self.kind[i][1]=='frame': C[i]='jumptable'; continue
            C[i]=self.one(i)
        # loads whose value is decided by the consumer
        self.C=C
        for i in sorted(code):
            c=C[i]
            if c is None or c[0]!='?': continue
            C[i]=self.by_use(i,c)
        # what a conditional branch tests: the class of what set the flags
        for i in sorted(code):
            if C[i]=='branch.cond' and iscond(code[i][0]):
                j=i-1; n=0
                while j in code and n<12 and not(code[j][0] in FLAG or code[j][0] in('adds','subs','ands') or isbranch(code[j][0]) and code[j][0]!='nop' and not iscond(code[j][0])): j-=1; n+=1
                if j in code and not isbranch(code[j][0]): C[i]='branch.cond:'+C[j]
        for i in code:
            n=self.kind[i][2]
            if n.startswith(('call_fun','call_ext','call_only','apply')) and C[i] in('work.load','work.arith','const.codebase','work.compare','work.store','branch.cond:work.compare','branch.cond') :
                if n.startswith('call_fun') or C[i].startswith('work.') : C[i]='dispatch' if not C[i].startswith('branch') else 'branch.cond:dispatch'
        return {i:('dispatch' if k=='ret' else k.replace(':ret',':dispatch')) for i,k in C.items()}
    def by_use(self,i,c):
        mn,ops=self.code[i]; R,W=rw(mn,ops); d=W[0]; q=self.uses.get(i,set())
        if c=='?module':
            for k in('const.atom','const.import','ret','const.codebase'):
                if k in q: return k
            return 'const.module'
        if c=='?hdr': return 'type.header' if 'hdr' in q else 'work.load'
        if c=='?yload': return 'cp' if 'cpstore' in q else 'reg.y_load'
        if c=='?imm':
            if 'cp' in q: return 'cp'
            if 'arg' in q or 'stubarg' in q: return 'ccall.arg'
            if 'const.atom' in q: return 'const.atom'
            return 'const.imm'
        if c=='?copy':
            if 'arg' in q or 'stubarg' in q: return 'ccall.arg'
            a=ops[0][1] in HOME; b=ops[1][1] in HOME
            return 'copy.'+('move' if a and b else 'to_home' if a else 'from_home' if b else 'scratch')
        if c=='?adr': return 'reductions' if 'yield' in q else 'ret'
        raise ValueError(c)
    def use(self,st,reg,kind):
        for d in st.get(reg,U)[1]: self.uses[d].add(kind)
    def one(self,i):
        mn,ops=self.code[i]; st=self.IN.get(i) or entry(); g=lambda r: st.get(r,U)[0]
        R,W=rw(mn,ops); name=self.kind[i][2]; im=next((o[1] for o in ops if o[0]=='i'),None)
        first=lambda r:(g(r) or (None,))[0]
        if mn=='nop': return 'nop'
        if mn in LOAD:
            m=next((o for o in ops if o[0]=='m'),None); regs=[o[1] for o in ops if o[0]=='r']
            if m is None: return 'const.pool'
            b=first(m[1]); off=m[2] if m[5]!='post' else 0
            if b=='js':
                if off==0: return '?module'
                if off==0x28: return 'const.codebase' if name.partition('&')[0] not in('return',) and not self.is_ret(i) else 'ret'
                if off==0x30: return 'ccall.lr'
                if off==0x10: return 'reductions'
                return 'other'
            if b=='module':
                k={0xd8:'const.atom',0x90:'const.import',0x30:'const.import',0x78:'const.codebase',0:'ret'}.get(off,'const.module')
                self.use(st,m[1],k); return k
            if b=='atab': return 'const.atom'
            if b in('imps','funs','impf'): return 'const.import'
            if b=='prims': return 'ccall.addr'
            if b=='ctx':
                if off in(0x18,0x50): return 'ccall.reload_he'
                if 0x58<=off<0x78: return 'ccall.reload_x'
                if 0x78<=off<0xe0: return 'reg.x_load'
                if off==0xe0:
                    return 'ret' if self.is_ret(i) else 'cp'
                if off in(8,0x20,0x1a0): return 'alloc.check'
                if off==0: return 'ret' if self.is_ret(i) else 'work.compare'
                if off==0xf8: return 'reg.x_load'
                return 'other'
            if b=='heapst': return 'alloc.check'
            if b in('glob','modtab','omod'): return 'ret' if self.is_ret(i) else 'work.compare'
            if b=='gatoms': return 'work.compare'
            if b=='e': return '?yload'
            if b=='msp': return 'ccall.push'
            if b=='ptr' and off==0 and m[3] is None and len(regs)==1: return '?hdr'
            return 'work.load'
        if mn in STORE:
            m=next((o for o in ops if o[0]=='m'),None); regs=[o[1] for o in ops if o[0]=='r']
            b=first(m[1]); off=m[2] or 0
            if b=='js':
                if off==0x10: return 'ccall.save'
                if off==8:
                    for r in regs: self.use(st,r,'yield')
                    return 'reductions' if regs[0]!='xzr' else 'const.import'
                if off in(0,0x28): return 'ret' if self.is_ret(i) else 'const.codebase'
                return 'other'
            if b=='ctx':
                if off in(0x18,0x50): return 'ccall.save'
                if 0x58<=off<0x78: return 'reg.home_store'
                if 0x78<=off<0xe0: return 'reg.x_store'
                if off==0xe0:
                    for r in regs: self.use(st,r,'cpstore'); self.use(st,r,'cp')
                    return 'cp'
                return 'other'
            if b=='e':
                return 'cp' if any(first(r)=='cp' for r in regs) else 'reg.y_store'
            if b=='msp': return 'ccall.push'
            return 'work.store'
        if mn=='mov':
            s=ops[1]; d=ops[0][1]
            if s[0]!='r':
                self.arg_use(i,d); 
                j=self.reader(i,d)
                if j is not None and self.code[j][0] in('movk',): 
                    self.arg_use(j,d,i); jj=self.reader(j,d); j=jj
                if j is not None and self.code[j][0]=='orr' and any((self.IN.get(j) or {}).get(r,U)[0]==('cpbase',) for r in rw(*self.code[j])[0]): self.uses[i].add('cp')
                return '?imm'
            sr=s[1]
            if sr=='x22': return 'work.hp'
            k=first(sr)
            if k=='ret': 
                j=self.reader(i,d)
                return 'ccall.ret'
            if k=='stubret': return 'ccall.ret'
            self.arg_use(i,d)
            return '?copy'
        if mn in('movk',):
            d=ops[0][1]; self.arg_use(i,d); j=self.reader(i,d)
            if j is not None and self.code[j][0]=='orr' and any((self.IN.get(j) or {}).get(r,U)[0]==('cpbase',) for r in rw(*self.code[j])[0]): return 'cp'
            return '?imm'
        if mn=='adr': 
            j=self.reader(i,ops[0][1])
            if j is not None and self.code[j][0]=='str' and self.code[j][1][1][1]=='x19': self.uses[i].add('yield')
            return '?adr'
        if mn=='b': return 'branch.next' if target(ops)==i+1 else 'branch.jump'
        if iscond(mn): return 'branch.cond'
        if mn in BR:
            k=first(ops[0][1])
            if k in('ret','stubret'): return 'ccall.ret'
            if k=='heapst': return 'alloc.check'
            if k=='ncode': return 'ret'
            if k in('tagv','hdr','hdrtag'): 
                self.use(st,ops[0][1],'hdr'); return 'type.header' if k!='tagv' else 'type.tag'
            if mn in('tbz','tbnz') and ops[1][1] in(0,1): return 'type.tag'
            return 'branch.cond'
        if mn in('bl','blr'): return 'ccall.branch'
        if mn=='br':
            k=first(ops[0][1])
            if k=='prim': return 'ccall.branch'
            return 'branch.indirect'
        if mn=='ret': return 'ccall.ret' if self.kind[i][1]=='shared' else 'branch.indirect'
        if mn in FLAG:
            ks=[first(r) for r in R]
            if 'modidx' in ks: return 'ret'
            if 'heapst' in ks or 'room' in ks: return 'alloc.check'
            if 'impft' in ks: return 'const.import'
            if 'ret' in ks or 'stubret' in ks: return 'ccall.ret'
            if 'tagv' in ks: return 'type.tag'
            if 'hdr' in ks and (im is not None):
                for r in R: self.use(st,r,'hdr')
                return 'type.header'
            if 'hdrtag' in ks or 'arity' in ks: return 'type.header'
            if mn=='tst' and im in MASKS: return 'type.tag'
            return 'work.compare'
        # arithmetic
        ks=[first(r) for r in R]; d=W[0] if W else None
        if d=='x24': return 'reductions'
        if d=='x22': return 'work.hp'
        if d=='x23': return 'frame.sp'
        if mn in('and','ands','bic'):
            if ks and ks[0]=='ret': return 'ccall.ret'
            if im in UNTAG: return 'type.untag'
            if ks and ks[0]=='cp': return 'ret'
            if im in MASKS:
                if ks[0]=='hdr': self.use(st,R[0],'hdr'); return 'type.header'
                return 'type.tag'
            if im is None and len(R)==2: return 'type.tag' if name.startswith(('is_','emit_','bif','gc_bif','select')) else 'work.arith'
        if ks and ks[0] in('aidx','aidx6'): return 'const.atom'
        if any(k in('modidx','cp','cpoff','ncode') for k in ks): return 'ret'
        if 'cpbase' in ks: return 'ret' if self.is_ret(i) else 'cp'
        if 'code' in ks: return 'ret'
        if any(k in('room','heapst') for k in ks) or set(R)=={'x22','x23'}: return 'alloc.check'
        if mn=='lsr' and im==6:
            if ks[0]=='hdr': self.use(st,R[0],'hdr'); return 'type.header'
            if ks[0]=='arity' or ks[0]=='hdrtag': return 'type.header'
        if mn=='orr' and im in(1,2): return 'work.box'
        if mn=='add' and ks and ks[0]=='newptr': return 'work.box'
        if ks and ks[0]=='ret': return 'ccall.ret'
        return 'work.arith'
    def is_ret(self,i):
        n=self.kind[i][2]; return n.split('&')[-1] in('return',) or n.startswith('return') or 'call_ext_last' in n or n.startswith('call_last')
    def arg_use(self,i,d,also=None):
        j=self.reader(i,d)
        if j is None: return
        m=self.code[j][0]
        if m in('blr','br'): self.uses[i].add('arg'); 
        if m in('bl',): self.uses[i].add('stubarg')
        if also is not None and m in('blr','br'): self.uses[also].add('arg')
if __name__=='__main__':
    from atomvm_code import load
    d=load(); tot=Counter(); out={}
    for m,x in d.items():
        c=Classifier(x); C=c.classify(); out[m]=C
        for i,k in C.items(): tot[k]+=x['counts'][i]
    write('kinds-atomvm',out)
    T=sum(tot.values()); print(T)
    for k,v in tot.most_common(): print(f'{k:20}{v/1e9:9.3f}{100*v/T:7.2f}%')
