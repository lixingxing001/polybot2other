"""Produce as-of L1 frames from received L2 events; verify venue-published duplicate fingerprints."""
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import csv
import gzip
import json
import math
from pathlib import Path
import sys
from october_sources import OUT,DAYS,HOUR,ensure_decoder
from freeze_market_data import HERE,curl,digest

ensure_decoder()
sys.path.insert(0,str(OUT.resolve()))
import vendor_quickstart as vendor

CLOCK_AGE=3000


def quoted(v):
    return "'"+str(v).replace("'", "''")+"'"


def prepare_venue(day,d=None):
    d=d or (OUT/day)
    contracts=json.loads((d/'official.json').read_text())
    cond_sql=','.join('unhex('+quoted(r['condition'][2:])+')' for r in contracts.values())
    source=next(d.glob('*.crypto.parquet')); prov=next(d.glob('*.crypto.provenance.parquet'))
    companion=next(d.glob('*.twin_check.parquet'))
    tokens=d/'token-map.parquet'
    if not tokens.exists():
        item=json.loads((d/'manifest.json').read_text())['canonical_token_map']
        curl('https://dl.pendulumflow.com/'+item['object'],'-o',str(tokens))
        assert digest(tokens)==item['sha256']
    c=vendor.connect('3GB',2)
    c.execute('set preserve_insertion_order=false')
    c.execute(f"set temp_directory={quoted(d/'scratch')}")
    c.execute(f"create table lean as select * from {quoted(source)} where market in ({cond_sql})")
    c.execute(f"copy lean to {quoted(d/'selected-lean.parquet')} (format parquet)")
    c.execute(f"copy (select p.* from {quoted(prov)} p semi join lean l using(row_ordinal)) to {quoted(d/'selected-prov.parquet')} (format parquet)")
    lean,prov=str(d/'selected-lean.parquet'),str(d/'selected-prov.parquet')
    stored=vendor._stored_rows_sql(lean,prov); twins=vendor._rebuilt_twins_sql(lean,prov,str(tokens))
    fingerprint_events="('book','market_resolved','tick_size_change','last_trade_price')"
    expected=c.execute(f"select market,event_type,stored_rows,stored_fingerprint,twin_rows,fingerprint from {quoted(companion)} where market in ({cond_sql}) and event_type in {fingerprint_events}").fetchall()
    for i,recipe in enumerate((stored,twins)):
        computation=vendor.twin_check_sql('select * from ('+recipe+') where event_type in '+fingerprint_events)
        have={(m,e):(n,h) for _,m,e,n,h in c.execute(computation).fetchall()}
        need={(m,e):x for m,e,sn,sh,tn,th in expected if (x:=((sn,sh) if i==0 else (tn,th)))[0]}
        assert have==need,(day,'stored or twin integrity',i, len(have),len(need))
    dest=d/'received-events.parquet'
    part=dest.with_suffix('.part')
    use="event_type in ('book','price_change','market_resolved','tick_size_change','last_trade_price')"
    inputs=' UNION ALL '.join(f"""select event_type,hex(market) market,hex(asset_id) token,epoch_ms(timestamp) src,
        epoch_us(timestamp_received)/1000.0 rec,sequence,price::double px,size::double qty,side,best_bid::double bid,
        best_ask::double ask,list_transform(bids,x->struct_pack(p:=x.price::double,q:=x.size::double)) bids,
        list_transform(asks,x->struct_pack(p:=x.price::double,q:=x.size::double)) asks,
        new_tick_size::double tick, winning_outcome winner,hex(winning_asset_id) winner_token,
        {int(i)} as rebuilt from ({recipe}) where {use}"""
        for i,recipe in enumerate((stored,twins)))
    c.execute(f"copy (select * from ({inputs})) to {quoted(part)} (format parquet, compression zstd)")
    part.replace(dest)
    c.close()
    print(day,'captured and witness-checked',flush=True)


def official_receipts(day, source, con, official, next_path=None):
    filename=f'{day}T{HOUR+1:02d}'; base=f'https://dl.pendulumflow.com/v3.1/{day}/{HOUR+1:02d}'
    path=next_path or OUT/day/'following-hour.parquet'
    if not path.exists():
        manifest=json.loads(curl(f'{base}/{filename}.manifest.json'))
        files=[f for f in manifest['files'] if f.get('category')=='crypto' and f.get('role')=='lean']
        if len(files)!=1: raise ValueError('Unexpected next-hour crypto layout')
        target=files[0]
        curl(f'{base}/{target["file"]}','-o',str(path))
        if digest(path)!=target['sha256']:raise ValueError('next-hour SHA256')
        (OUT/day/'following-hour-source.json').write_text(json.dumps(target,sort_keys=True)+'\n')
    cond={r['condition'][2:].upper():slug for slug,r in official.items()}
    allrows=con.execute(f"select market,rec,winner,winner_token from {quoted(source)} where event_type='market_resolved' union all select hex(market),epoch_ms(timestamp)+recv_lag_ms,winning_outcome,hex(winning_asset_id) from {quoted(path)} where event_type='market_resolved'").fetchall()
    result={}
    for market,receipt,winner,token in sorted(allrows,key=lambda x:x[1]):
        if market not in cond:continue
        slug=cond[market];r=official[slug]; expected=r['sides'][r['outcome_prices'].index('1')]
        if winner!=expected or int(token,16)!=int(r['tokens'][r['sides'].index(winner)]):raise ValueError('Official resolution mismatch')
        result.setdefault(slug,(winner,math.ceil(receipt)/1000))
    return result


def token_frames(c, path, market, token, start, minimum):
    key=quoted(hex(int(token))[2:].rjust(64,'0').upper())
    cond=f"market={quoted(market)} and token={key}"
    ticks=c.execute(f"select src,rec,tick from {quoted(path)} where {cond} and event_type='tick_size_change' order by src,sequence").fetchall()
    # Every cutoff uses an independently captured full-book image, then all visible subsequent deltas.
    imgs=c.execute(f"select src,sequence,rec,bids,asks from {quoted(path)} where {cond} and event_type='book' order by src,sequence").fetchall()
    changes=c.execute(f"select src,sequence,rec,side,px,qty,bid,ask from {quoted(path)} where {cond} and event_type='price_change' order by src,sequence").fetchall()
    img_times=[r[0] for r in imgs];delta_keys=[r[:2] for r in changes]
    result={}
    for t in range(start*1000,(start+300)*1000,5000):
        pos=bisect_right(img_times,t)-1
        while pos>=0 and imgs[pos][2]>t:pos-=1
        if pos<0 or t-imgs[pos][0]>10000:continue
        s,seq,rec,bi,az=imgs[pos]
        if not bi or not az:continue
        book=[{round(l['p']*10000):l['q'] for l in levels if l['q']>0} for levels in (bi,az)]
        latest=s; received=rec; quote=None
        for src,_,receive,side,px,qty,bid,ask in changes[bisect_right(delta_keys,(s,seq)):bisect_right(delta_keys,(t,2**64))]:
            if receive>t:continue
            if side not in ('BUY','SELL') or px is None or qty is None:raise ValueError('Malformed change')
            levels=book[int(side=='SELL')]; tick_px=round(px*10000)
            if qty: levels[tick_px]=qty
            else: levels.pop(tick_px,None)
            latest=src;received=max(received,receive)
            quote=(bid,ask)
        if not all(book) or t-latest>CLOCK_AGE or t-received>CLOCK_AGE:continue
        bid=max(book[0]);ask=min(book[1])
        if not 0<bid<ask<10000:continue
        if quote and (quote[0] is None or quote[1] is None or (bid,ask)!=(round(quote[0]*10000),round(quote[1]*10000))):continue
        # Initial BTC 5m grid is one cent. A visible finer level proves the finer grid.
        finer=any(px%100 for levels in book for px in levels)
        grid=next((tick for src,recv,tick in reversed(ticks) if src<=t and recv<=t),.001 if finer else .01)
        if grid is None or not grid>0:continue
        result[t]=[bid/10000,book[0][bid],ask/10000,book[1][ask],minimum,latest,received,str(grid)]
    return result


def pack_hour(d,receipts,official,rows):
    data=[]; accepted=Counter()
    path=d/'received-events.parquet'
    c=vendor.connect('2GB',2)
    twaps={int(r['source_ms']):r for r in rows if r['channel']=='price.crypto.twap'}
    for slug,r in sorted(official.items()):
        start=int(slug.rsplit('-',1)[1]); end=start+300
        if r['sides']!=['Up','Down'] or r['config']['id']!='btc-5m-twap-60' or not r['fees_enabled']:raise ValueError('market rules')
        official_target=r['official_open']; op=twaps.get(start*1000)
        winner,receipt=receipts.get(slug,(None,None))
        data.append(['m',slug,start,end,r['condition'],*r['tokens'],winner,receipt])
        if not op or abs(float(op['exact_price'])-official_target)>.01:
            accepted['opening_unavailable']+=1
            continue
        if winner is None:accepted['official_receipt_unavailable']+=1
        k=float(op['exact_price']); market=r['condition'][2:].upper()
        side=[token_frames(c,path,market,token,start,r['minimum']) for token in r['tokens']]
        times=sorted(set(side[0])&set(side[1]))
        if times:accepted['markets_with_pair']+=1
        for at in times:
            if float(op['received_ms'])>at:continue
            pair=[v[at] for v in side];data.append(['q',slug,at,k,None,None,None,None,pair]);accepted['paired_frames']+=1
    c.close()
    return data,dict(accepted)


def compile_inputs():
    data=[];all_spots=[];flags=[];counts={}
    for day in DAYS:
        d=OUT/day; path=d/'received-events.parquet'; c=vendor.connect('2GB',2)
        official=json.loads((d/'official.json').read_text()); receipts=official_receipts(day,path,c,official)
        with gzip.open(d/'oracle.csv.gz','rt') as f:rows=list(csv.DictReader(f))
        twaps={int(r['source_ms']):r for r in rows if r['channel']=='price.crypto.twap'}
        for r in rows:
            if r['channel']=='price.crypto':
                all_spots.append((int(r['source_ms']),r['received_ms'],r['exact_price']))
                if int(r['snapshot']):flags.append(int(r['source_ms']))
        accepted=Counter()
        c.close()
        data_part,accepted=pack_hour(d,receipts,official,rows)
        data.extend(data_part)
        counts[day]=dict(accepted)
        print(day,counts[day],flush=True)
    with gzip.open(OUT/'direction-input.jsonl.gz','wt') as f:
        for r in data:f.write(json.dumps(r,separators=(',',':'))+'\n')
    with gzip.open(OUT/'spot.csv.gz','wt',newline='') as f:csv.writer(f).writerows(sorted(all_spots))
    with gzip.open(OUT/'snapshot-ms.csv.gz','wt',newline='') as f:
        for millis in sorted(flags):f.write(str(millis)+'\n')
    (HERE/'october-coverage.json').write_text(json.dumps(counts,indent=2)+'\n')


if __name__=='__main__':
    for day in DAYS:
        if not (OUT/day/'received-events.parquet').exists():prepare_venue(day)
    compile_inputs()
