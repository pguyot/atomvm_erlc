#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Parse arm64 assembly and tell what an instruction reads and writes.
# paths.py tells where the inputs are.

"""Parse arm64 assembly of objdump and of asmjit's logger to one form, and tell
what an instruction reads and writes."""
import re
from functools import lru_cache
REG=re.compile(r'^(?:[xw](?:\d+|zr)|sp|wsp|[dsqvhb]\d+(?:\.\w+)?)$')
def norm(r):
    if r in('sp','wsp'): return 'sp'
    if r in('xzr','wzr'): return 'xzr'
    return 'x'+r[1:] if r[0] in 'xw' else r
def num(s):
    s=s.lstrip('#')
    try: return int(s,0)
    except ValueError: return None
@lru_cache(None)
def parse_ops(text):
    """tuple of ('r',reg,is32) ('i',n) ('m',base,off,index,shift,mode) ('l',label) ('s',shift,n)"""
    parts=[]; depth=0; cur=''
    for ch in text:
        if ch in '[{': depth+=1
        if ch in ']}': depth-=1
        if ch==',' and depth==0: parts.append(cur.strip()); cur=''
        else: cur+=ch
    if cur.strip(): parts.append(cur.strip())
    out=[]; i=0
    while i<len(parts):
        p=parts[i]
        if p.startswith('['):
            mode='!' if p.endswith('!') else ''
            inner=p[1:p.index(']')]; q=[x.strip() for x in inner.split(',')]
            base=norm(q[0]); off=0; idx=None; sh=0
            if len(q)>1:
                f=q[1].split()
                if REG.match(f[0]):
                    idx=norm(f[0]); s=(' '.join(q[1:])).split()
                    if len(s)>2: sh=num(s[-1]) or 0
                else: off=num(f[0])
            if i+1<len(parts) and num(parts[i+1]) is not None and mode=='': mode='post'; off=num(parts[i+1]); i+=1
            out.append(('m',base,off,idx,sh,mode))
        elif REG.match(p): out.append(('r',norm(p),p[0]=='w'))
        elif num(p) is not None: out.append(('i',num(p)))
        else:
            f=p.split()
            if len(f)==2 and f[0] in('lsl','lsr','asr','uxtw','sxtw','ror','uxtx','sxtx') and num(f[1]) is not None: out.append(('s',f[0],num(f[1])))
            elif len(f)==3 and REG.match(f[0]): out.append(('r',norm(f[0]),False)); out.append(('s',f[1],num(f[2])))
            elif p in('uxtw','sxtw','lsl'): out.append(('s',p,0))
            else: out.append(('l',p))
        i+=1
    return tuple(out)
STORE=('str','stp','stur','strb','strh','stlr','stlrb','sturb','sturh','stlur')
LOAD=('ldr','ldp','ldur','ldrb','ldrh','ldrsw','ldar','ldarb','ldapr','ldurb','ldurh','ldrsb','ldrsh','ldaprb','ldursw')
FLAG=('cmp','cmn','tst','ccmp','ccmn','fcmp','fcmpe')
BR=('cbz','cbnz','tbz','tbnz')
def iscond(mn): return mn.startswith('b.')
def isbranch(mn): return mn in('b','br','ret','bl','blr') or mn in BR or iscond(mn)
@lru_cache(None)
def rw(mn,ops):
    """(reads, writes) as tuples of register names, memory base included"""
    R=[];W=[]
    if mn in STORE:
        for o in ops:
            if o[0]=='r': R.append(o[1])
            elif o[0]=='m':
                R.append(o[1]); 
                if o[3]: R.append(o[3])
                if o[5]: W.append(o[1])
    elif mn in LOAD:
        for o in ops:
            if o[0]=='r': W.append(o[1])
            elif o[0]=='m':
                R.append(o[1])
                if o[3]: R.append(o[3])
                if o[5]: W.append(o[1])
    elif mn in FLAG or mn in BR: R=[o[1] for o in ops if o[0]=='r']
    elif mn in('b','nop','bl') or iscond(mn): pass
    elif mn in('br','blr','ret'): R=[o[1] for o in ops if o[0]=='r']
    else:
        r=[o[1] for o in ops if o[0]=='r']
        if r: W=[r[0]]; R=r[1:]
        if mn in('movk','bfi','bfxil','bfm') and r: R=[r[0]]+R
    return tuple(x for x in R if x!='xzr'),tuple(x for x in W if x!='xzr')
