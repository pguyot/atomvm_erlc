#!/usr/bin/env python3
#
# SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
#
# Check that counts only change after a branch or at the target of one.
# paths.py tells where the inputs are.

"""Do the counts fit the code? A count may change only after a branch or at a branch target."""
from atomvm_code import load
import beam_code as beam
from arm64_operands import *
def check_atom():
    d=load(); bad=0; pairs=0; badw=0
    for m,x in d.items():
        code={i:(c[0],parse_ops(c[1])) for i,c in x['code'].items() if c[0]!='<unknown>'}
        cnt=x['counts']; tg=set()
        for i,(mn,ops) in code.items():
            if isbranch(mn) and mn not in('br','blr','ret'):
                for o in ops:
                    if o[0]=='i': t=o[1]//4
                tg.add(t)
            if mn=='adr': tg.add(ops[1][1]//4)
        for i,e in cnt.items():
            if i+1 not in code: continue
            pairs+=1
            mn=code[i][0]
            if isbranch(mn): continue
            if i+1 in tg: continue
            if cnt.get(i+1,0)!=e: bad+=1; badw+=abs(cnt.get(i+1,0)-e); 
            if cnt.get(i+1,0)!=e and bad<8: print(m,hex(i*4),mn,e,cnt.get(i+1,0))
    # sums at joins: count(i)=fallthrough+branches (only for b, which have a known count)
    print('atomvm pairs',pairs,'bad',bad,'weight',badw)
check_atom()
def check_beam():
    d=beam.load(); bad=pairs=badw=0
    for m,x in d.items():
        s=x['shift']//4; seq=[]; labels=set()
        for o,k,v in x['listing']:
            if k=='l': labels.add(o//4+s)
            elif k=='i': seq.append((o//4+s,v[0]))
        cnt=x['counts']
        for (i,mn),(j,_) in zip(seq,seq[1:]):
            if j!=i+1 or i not in cnt and j not in cnt: continue
            pairs+=1
            if isbranch(mn) or j in labels: continue
            if cnt.get(i,0)!=cnt.get(j,0):
                bad+=1; badw+=abs(cnt.get(i,0)-cnt.get(j,0))
                if bad<8: print(m,hex(i*4),mn,cnt.get(i,0),cnt.get(j,0))
    print('beam pairs',pairs,'bad',bad,'weight',badw)
check_beam()
