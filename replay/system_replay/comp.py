import json,glob,collections,sys
G={'edge':'first','instant':'first','recovery':'switch','chop_sell':'switch','spike_sell':'switch','rebalance':'switch','over_sell':'switch','late':'late','s2':'s2'}
def comp(r, part=None):
    c=collections.defaultdict(float)
    for w in r['windows']:
        if part and (w['day']<='2026-11-25')!=(part=='train'): continue
        for e in w.get('events',[]):
            g=G.get(e['rule'],'other'); win=e['side']==w['winner']
            if e['action']=='BUY': c[g]+=(e['qty'] if win else 0)-e['usd']-e['fee']
            else: c[g]+=e['usd']-e['fee']-(e['qty'] if win else 0)
    return c
if __name__=='__main__':
    for f in sorted(glob.glob(sys.argv[1]+'/*.json')):
        if 'summary' in f or 'combos' in f: continue
        r=json.load(open(f)); a=comp(r,'train'); b=comp(r,'hold')
        print(f"{r['name']:20}", ' '.join(f"{g}:{a[g]:+7.1f}/{b[g]:+7.1f}" for g in ('first','switch','late','s2')))
