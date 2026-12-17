"""在原始已提交机会中，按历史时钟对比仓位和分档概率校准。"""
from collections import Counter, defaultdict, deque
import gzip
import heapq
import json
import math
import sys

from review import ROOT, calc, cut, local

sys.path.insert(0, str(ROOT.parents[1] / 'src'))
from polybot2other.paper_execution import buy_terms, sweep_book


def unpack(ledger):
    decisions = {}
    for entry in ledger['order_phases']:
        payload = entry['payload']
        decisions[entry['order_id']] = json.loads(payload) if isinstance(payload, str) else payload
    trades = {t['id']: t for t in ledger['trades']}
    account = ledger['account']
    if isinstance(account, list):
        account = account[0]
    return account, decisions, trades


def replay(ledger, mode):
    account, decisions, trades = unpack(ledger)
    cash = equity = account['initial_balance']
    start = equity
    events, known = [], []
    exposure = defaultdict(float)
    recent = deque(maxlen=200)
    closed = []
    skipped = Counter()
    rows = []
    for order in sorted(ledger['orders'], key=lambda o:(o['created_at'],o['id'])):
        now = order['created_at']
        while events and events[0][0] <= now:
            _, _, event, amount, market = heapq.heappop(events)
            if event == 'settled':
                net, cost = amount
                equity += net
                exposure[market] -= cost
            elif event == 'refund':
                budget, cost = amount
                exposure[market] -= budget-cost
                cash += budget-cost
            else:
                cash += amount
        while known and known[0][0] < now:
            _, _, band, residual = heapq.heappop(known)
            recent.append((band, residual))
        p = decisions[order['id']]
        assert p['action'] == 'BUY'
        signal = p['signal']
        ask = signal['entry_price']
        band = 0 if ask < .60 else 1 if ask < .70 else 2
        t = trades.get(order['trade_id'])
        if t:
            assert t['settled_at'] > now and t['status'] == 'SETTLED'
            heapq.heappush(known,(t['settled_at'],order['id'],band,int(t['payout']>0)-signal['confidence']))
        if mode=='calibrated':
            same = [delta for b,delta in recent if b==band]
            correction = sum(same)/(len(same)+30)
            edge = float(signal['reason'].split('优势 ')[-1])
            if edge + max(0,min(1,signal['confidence']+correction))-signal['confidence'] < .02-1e-9:
                skipped['calibration'] += 1
                continue
        market = order['round_id']
        original = p['amount']
        budget = original
        if mode.startswith('equity-'):
            share = float(mode.split('-')[1])/100
            budget = min(original, max(0, equity*share-exposure[market]))
        elif mode == 'five':
            budget = min(5,original)
        budget = math.floor((budget+1e-9)*100)/100
        if budget > cash+1e-6 or budget<=0:
            skipped['cash_or_round'] += 1
            continue
        info = p['info']
        # 原委托已通过提交前盘口深度检查，候选最多使用原金额。用同一费率和最小份数重算。
        book = dict(tick_size=info['tick_size'], min_order_size=p['minimum_shares'],best_ask=ask,
                    asks=[dict(price=ask,size=original/ask+1)])
        try:
            terms = buy_terms(budget,p['limit'],info,book)
        except ValueError as exc:
            if '最小' not in str(exc) and '低于' not in str(exc):
                raise
            skipped['minimum'] += 1
            continue
        cash -= budget
        exposure[market] += budget
        matched = p.get('fill')
        cost=0
        if t:
            assert matched and abs(t['stake']-matched['cash'])<2e-6
            if abs(budget-original)<1e-8:
                fill = matched
            else:
                # 原成交档已经扣除了盘口深度折扣和同盘口消耗。缩小单笔只消费这些档位。
                levels = [{'price':z['price'],'size':z['shares']} for z in matched['levels']]
                fill = sweep_book({'asks':levels},'BUY',p['limit'],info,notional_budget=terms['notional_budget'])
            cost, qty, fee = fill['cash'],fill['shares'],fill['fee']
            assert 0 < cost <= budget+.000002 and qty <= t['shares']+2e-6
            payout = qty if t['payout']>0 else 0
            profit = round(payout-cost,6)
            closed.append((t['settled_at'],t['id'],profit))
            heapq.heappush(events,(t['settled_at'],order['id'],'settled',(profit,cost),market))
            if payout:
                heapq.heappush(events,(t['settled_at']+60,order['id'],'released',payout,market))
            rows.append(dict(trade_id=t['id'],day=str(local(now).date()),closed=t['settled_at'],win=payout>0,qty=qty,
                             basis=cost,pnl=profit,model=signal['confidence'],ask=ask,fee=fee))
        heapq.heappush(events,(order['updated_at'],order['id'],'refund',(budget,cost),market))
    if mode=='original':
        assert len(rows)==len(trades) and abs(sum(r['pnl'] for r in rows)-account['realized_pnl'])<.0001, (mode,len(rows),len(trades),skipped)
    return dict(all=calc(rows), periods={s: calc([r for r in rows if cut(r)==s]) for s in ('开发','验证','留出')},
                skipped=dict(skipped), points=[[at,net] for at,_,net in sorted(closed)], start=start)


def main():
    current, legacy = [json.loads(gzip.decompress((ROOT/f'{name}.json.gz').read_bytes())) for name in ('ledger','legacy')]
    epochs={'当前服务器':current,'旧本地独立模拟':legacy['epochs'][-1]}
    results={}
    for label,data in epochs.items():
        results[label]={}
        for mode in ('original','equity-4','equity-5','equity-6','five','calibrated'):
            result=replay(data,mode)
            results[label][mode]=result
            line=result['all']
            print(label, mode,line['n'],round(line['net'],2),round(line['dd'],2),round(line['roi']*100,2),result['skipped'],
                  {k:(s['n'],round(s.get('net',0),2)) for k,s in result['periods'].items()})
    (ROOT/'opportunities.json').write_text(json.dumps(results,ensure_ascii=False,separators=(',',':')))


if __name__=='__main__':
    main()
