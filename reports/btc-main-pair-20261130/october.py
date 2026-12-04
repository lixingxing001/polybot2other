"""Rebuild source/receipt-time checked one-second books from the existing validated CLOB archive."""
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
import gzip
import json
import os
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
SOURCE=ROOT/'data/backtest-cache/twap-r2/october-full'
CACHE=ROOT/'data/backtest-cache/btc-main-pair-20261130'


def reconstruct(c, path, cond, token, start, minimum, *, full_depth=False):
    args=[str(path),cond,format(int(token),'064X'),start-10000,start+300000]
    where=" from read_parquet(?) where market=? and token=? and src between ? and ? "
    clocks=c.execute("select src,sequence,rec "+where+" and event_type='book' order by src,sequence",args).fetchall()
    if not clocks:
        return {}
    times=[x[0] for x in clocks]
    chosen={}
    for t in range(start,start+300000,1000):
        i=bisect_right(times,t)-1
        while i>=0 and clocks[i][2]>t:
            i-=1
        if i>=0 and t-clocks[i][0]<=10000:
            chosen[t]=clocks[i]
    if not chosen:
        return {}
    c.execute('drop table if exists grid')
    c.execute('create temporary table grid(t bigint, anchor bigint, seq bigint)')
    c.executemany('insert into grid values(?,?,?)',[(t,x[0],x[1]) for t,x in chosen.items()])
    images=c.execute("select src,sequence,bids,asks "+where+" and event_type='book' and (src,sequence) in (select anchor,seq from grid)",args).fetchall()
    snapshots={(s,seq):({round(v['p']*10000):v['q'] for v in bid or [] if v['q']>0},
                         {round(v['p']*10000):v['q'] for v in ask or [] if v['q']>0}) for s,seq,bid,ask in images}
    # Delta events after each chosen snapshot can only enter the grid once locally received.
    sql=("with d as (select src,sequence,rec,side,px,qty,bid,ask "+where+" and event_type='price_change') "
         "select g.t,d.src,d.rec,d.side='SELL',d.px,d.qty,d.bid,d.ask from grid g join d on d.src>=g.anchor and d.src<=g.t "
         "and (d.src>g.anchor or d.sequence>g.seq) and d.rec<=g.t order by g.t,d.src,d.sequence")
    updates=c.execute(sql,args).fetchall()
    ticks=c.execute("select src,rec,tick "+where.replace('src between ? and ?','src<=?')+" and event_type='tick_size_change' order by src,sequence",
                    [*args[:3],args[-1]]).fetchall()
    i=0
    result={}
    for t,(s,seq,rec) in chosen.items():
        bids,asks=(dict(levels) for levels in snapshots[s,seq])
        latest=s
        top=None
        while i<len(updates) and updates[i][0]==t:
            _,latest,recv,sell,p,q,b,a=updates[i]
            levels=asks if sell else bids
            price=round(p*10000)
            if q>0:
                levels[price]=q
            else:
                levels.pop(price,None)
            rec=max(rec,recv)
            top=b,a
            i+=1
        if not bids or not asks or t-latest>3000 or t-rec>3000:
            continue
        bid,ask=max(bids),min(asks)
        if not 0<bid<ask<10000 or (top is not None and (None in top or (bid,ask)!=tuple(round(v*10000) for v in top))):
            continue
        grid=next((z for src,recv,z in reversed(ticks) if max(src,recv)<=t),None)
        if grid is None:
            grid=.001 if any(x%100 for levels in (bids,asks) for x in levels) else .01
        if full_depth:
            result[t] = [bid/10000, bids[bid], ask/10000, asks[ask], minimum, latest, rec, str(grid),
                         [[p/10000, asks[p]] for p in sorted(asks)],
                         [[p/10000, bids[p]] for p in sorted(bids, reverse=True)]]
            continue
        depth=[]
        cost=0.
        for p in sorted(asks):
            if p>7200 and depth:
                break
            depth.append([p/10000,asks[p]])
            cost+=p/10000*asks[p]
            if cost>=42:
                break
        result[t]=[bid/10000,bids[bid],ask/10000,asks[ask],minimum,latest,rec,str(grid),depth]
    return result


def hour(d, *, destination=None, full_depth=False):
    import duckdb
    dest=(destination or CACHE)/(d.parent.name+'T'+d.name+'.gz')
    if dest.exists():
        return dest.name
    c=duckdb.connect(config={'threads':'1','memory_limit':'650MB'})
    contracts=json.loads((d/'official.json').read_bytes())
    path=d/'received-events.parquet'
    part=dest.with_suffix('.part')
    with gzip.open(part,'wt',compresslevel=2) as f:
        for slug,m in sorted(contracts.items()):
            assert m['sides']==['Up','Down'] and m['config']['id']=='btc-5m-twap-60'
            start=int(slug.rsplit('-',1)[1])*1000
            books=[reconstruct(c,path,m['condition'][2:].upper(),tok,start,m['minimum'],full_depth=full_depth)
                   for tok in m['tokens']]
            for t in sorted(set(books[0])|set(books[1])):
                f.write(json.dumps([slug,t,*[b.get(t) for b in books]],separators=(',',':'))+'\n')
    c.close()
    os.replace(part,dest)
    return dest.name


if __name__=='__main__':
    CACHE.mkdir(parents=True,exist_ok=True)
    files=sorted(x.parent for x in SOURCE.glob('2026-10-*/*/received-events.parquet'))
    if len(sys.argv)>1:
        files=files[:int(sys.argv[1])]
    with ProcessPoolExecutor(4) as pool:
        for i,name in enumerate(pool.map(hour,files),1):
            print(i,len(files),name,flush=True)
