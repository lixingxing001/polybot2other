"""Recover missing historical settlement labels from confirmed Polygon CTF events."""
import argparse
import concurrent.futures
from datetime import datetime
import json
from pathlib import Path
from urllib.parse import urlencode

import polars as pl
import inventory
import replay
from fetch import curl

HERE=Path(__file__).parent
CONTRACT='0x4d97dcd97ec945f40cf65f87097ace5ea0476045'
TOPIC='0xb44d84d3289691f71497564b85d4233648d9dbae8cbdbb4329f301c3a0185894'
RPC='https://polygon.drpc.org'
VERIFY='https://polygon.gateway.tenderly.co'


def rpc(url,method,args):
    msg=json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':args})
    reply=json.loads(curl(url,'-H','Content-Type: application/json','--data',msg))
    if reply.get('error'):
        raise ValueError(str(reply['error']))
    return reply['result']


def load_one(m):
    close=int(datetime.fromisoformat(m['closedTime']).timestamp())
    cid=m['conditionId'].lower()
    if m['umaResolutionStatus']!='resolved' or not m['closed']:
        raise ValueError('official state not resolved')
    anchor=json.loads(curl(f'https://coins.llama.fi/block/polygon/{close}'))['height']
    if m['outcomes']!='["Up", "Down"]' and json.loads(m['outcomes'])!=['Up','Down']:
        raise ValueError('invalid token map')
    events=[]
    for lo,hi in ((anchor-42,anchor+55),(anchor-140,anchor-43),(anchor+56,anchor+153)):
        events=rpc(RPC,'eth_getLogs',[{'fromBlock':hex(lo),'toBlock':hex(hi),'address':CONTRACT,'topics':[TOPIC,cid]}])
        if events:break
    if len(events)!=1:
        raise ValueError(f"{m['slug']}: {len(events)} matching events")
    event=events[0]
    if event['removed'] or event['topics'][:2]!=[TOPIC,cid] or event['address'].lower()!=CONTRACT:
        raise ValueError('wrong log')
    words=[int(event['data'][i:i+64],16) for i in range(2,len(event['data']),64)]
    if words[:3]!=[2,64,2] or sorted(words[3:])!=[0,1] or words[3:]!=[int(p) for p in json.loads(m['outcomePrices'])]:
        raise ValueError('payout mismatch')
    receipt=rpc(VERIFY,'eth_getTransactionReceipt',[event['transactionHash']])
    if (receipt['status']!='0x1' or receipt['blockHash']!=event['blockHash'] or not
            any(l['logIndex']==event['logIndex'] and l['topics']==event['topics'] and l['data']==event['data'] for l in receipt['logs'])):
        raise ValueError('second RPC receipt mismatch')
    number=int(event['blockNumber'],16)
    block=rpc(VERIFY,'eth_getBlockByHash',[event['blockHash'],False])
    confirmed=rpc(VERIFY,'eth_getBlockByNumber',[hex(number+128),False])
    block_time=int(block['timestamp'],16)
    release=int(confirmed['timestamp'],16)+30
    if not int(m['slug'].rsplit('-',1)[1])+300<=block_time<release:
        raise ValueError('noncausal settlement')
    return dict(slug=m['slug'],condition_id=cid,tx=event['transactionHash'],log_index=int(event['logIndex'],16),
                block=number,block_hash=event['blockHash'],block_seconds=block_time,gamma_closed_seconds=close,
                confirmed_block_hash=confirmed['hash'],release_seconds=release,winner='yes' if words[3] else 'no',payout=words[3:])


def fetch(root):
    data=pl.read_parquet(root/'markets.parquet')
    missing=data.filter(pl.col('winning_outcome').is_null() & pl.col('start_time').dt.strftime('%Y-%m-%d')
                      .is_in(inventory.TRAIN+inventory.TEST))['market_slug'].to_list()
    markets=[]
    for i in range(0,len(missing),20):
        query=urlencode({'closed':'true','limit':50,'slug':missing[i:i+20]},doseq=True)
        markets.extend(json.loads(curl('https://gamma-api.polymarket.com/markets?'+query)))
    if sorted(m['slug'] for m in markets)!=sorted(missing):
        raise ValueError('missing Gamma markets')
    records=[]
    failed=[]
    def safe(m):
        try:return load_one(m),None
        except Exception as exc:return None,{'slug':m['slug'],'error':str(exc)}
    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        for record,err in pool.map(safe,markets):
            if err:failed.append(err)
            else:records.append(record)
    replay.write('confirmed-settlements.json',dict(records=sorted(records,key=lambda r:r['slug']),failed=failed))
    print('Recovered',len(records),'failed',failed,flush=True)


def rerun(root):
    verified=json.loads((HERE/'confirmed-settlements.json').read_text())
    data={r['slug']:r for r in verified['records']}
    days={d:replay.daily_data(root,d) for d in inventory.TRAIN+inventory.TEST}
    for markets in days.values():
        for m in markets:
            r=data.get(m.slug)
            if r:
                if m.winner is not None:
                    raise ValueError('attempt to overwrite collection evidence')
                m.winner=r['winner']
                m.settled=max(m.settled or 0,r['release_seconds']*1_000_000)
    first=replay.SplitQuoteRule(**json.loads((HERE/'frozen.json').read_text())['rule'])
    second=inventory.InventoryRule(**json.loads((HERE/'inventory-frozen.json').read_text())['rule'])
    out={}
    for label,rule,runner,window in (('single_train',first,replay.portfolio,[replay.TRAIN]),
                                      ('single_test',first,replay.portfolio,replay.HELD),
                                      ('inventory_train',second,inventory.run_account,inventory.TRAIN),
                                      ('inventory_test',second,inventory.run_account,inventory.TEST)):
        markets=[m for day in window for m in days[day]]
        out[label]=[runner(markets,rule,s,label.endswith("_test")) for s in (False,True)]
    replay.write('confirmed-replay.json',out)
    print({k:[r.get('terminal_net_bounds',r.get('terminal_pnl_bounds')) for r in value] for k,value in out.items()})


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    p.add_argument('stage',choices=('fetch','replay'))
    args=p.parse_args()
    (fetch if args.stage=='fetch' else rerun)(args.root)
