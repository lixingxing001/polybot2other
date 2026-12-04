"""Produce the human report and an auditable trade ledger from the frozen runs."""
from collections import Counter,defaultdict
import csv
from datetime import datetime,timedelta,timezone
import gzip
import hashlib
import json
from pathlib import Path
from statistics import mean,median

HERE=Path(__file__).resolve().parent
BJT=timezone(timedelta(hours=8))
START=datetime(2026,11,25,tzinfo=timezone.utc).timestamp()
END=START+5*86400
CUT=END+13*3600+45*60
SCENARIOS={'main20':'主账户 $20','opt10':'主账户（优化版）$10','main10':'主账户 $10 对照'}
PERIODS={'oct':('10/29–10/31',864),'nov':('11/25–11/29',1440)}


def bj(t):
    return datetime.fromtimestamp(t,BJT).strftime('%Y-%m-%d %H:%M:%S')


def money(v):
    return ('−' if v<0 else '+')+f'${abs(v):,.2f}'


def stats(trades, initial_balance=100.):
    buckets=defaultdict(float)
    days=defaultdict(float)
    for t in trades:
        buckets[t['settled_at']]+=t['pnl']
        days[datetime.fromtimestamp(t['opened_at'],timezone.utc).date().isoformat()]+=t['pnl']
    balance=peak=initial_balance
    dd=pct=0.
    for stamp,pnl in sorted(buckets.items()):
        balance+=pnl
        peak=max(balance,peak)
        dd=max(dd,peak-balance)
        pct=max(pct,(peak-balance)/peak)
    wins=[x['pnl'] for x in trades if x['pnl']>0]
    losses=[-x['pnl'] for x in trades if x['pnl']<=0]
    avgwin,avgloss=mean(wins),mean(losses)
    return dict(n=len(trades),markets=len({x['round_id'] for x in trades}),wins=len(wins),hit=len(wins)/len(trades),
                net=balance-initial_balance,cash=balance,dd=dd,dd_pct=pct,fees=sum(x['fee'] for x in trades),
                spend=sum(x['stake'] for x in trades),avg_win=avgwin,avg_loss=avgloss,
                breakeven_rate=avgloss/(avgwin+avgloss),daily=days,last_open=bj(max(t['opened_at'] for t in trades)))


def observed():
    data=defaultdict(list)
    for ln in gzip.open(HERE/'nov-ledger.jsonl.gz','rt'):
        name,ident,slug,side,opened,settled,status,stake,qty,payout,pnl,src,fee,budget=json.loads(ln)
        data[name].append(dict(id=ident,round_id=slug,side=side,opened_at=opened,settled_at=settled,
                               stake=stake,shares=qty,payout=payout,pnl=pnl,fee=fee,budget=budget,src=src))
    output={}
    for name,rows in data.items():
        assert len({r['id'] for r in rows})==len(rows)
        known=[r for r in rows if r['settled_at'] is not None and r['settled_at']<=CUT]
        assert all(r['src']=='polymarket_official' and abs(r['pnl']-r['payout']+r['stake'])<.000002 for r in known)
        inside=[r for r in known if START<=r['opened_at']<END]
        before=[r for r in known if r['settled_at']<=START]
        assert not any(r['opened_at']<START and (r['settled_at'] is None or r['settled_at']>START) for r in rows)
        assert all(r['settled_at'] is not None and r['settled_at']<=CUT for r in rows if START<=r['opened_at']<END)
        output[name]=dict(window=dict(n=len(inside),net=sum(r['pnl'] for r in inside),
                fees=sum(r['fee'] for r in inside),budgets=Counter(r['budget'] for r in inside),
                hit=sum(r['pnl']>0 for r in inside)/len(inside),opening_realized_balance=100+sum(r['pnl'] for r in before)),
                to_cutoff=dict(n=len(known),net=sum(r['pnl'] for r in known),
                               unsettled=sum(r['settled_at'] is None or r['settled_at']>CUT for r in rows)))
    return output


def main():
    framework=json.loads((HERE/'framework-check.json').read_bytes())
    runs={}
    counters={}
    all_rows=[]
    for period,(_,expected) in PERIODS.items():
        for scenario in SCENARIOS:
            for delay in (1,3):
                key=f'{period}-{scenario}-{delay}s'
                obj=json.load(gzip.open(HERE/(key+'.json.gz')))
                assert obj['calendar_markets']==expected
                m=stats(obj['trades'])
                assert abs(m['net']-obj['realized'])<.0001 and abs(m['cash']-obj['cash'])<.0001
                assert m['n']==framework[key]['fills'] and abs(m['net']-framework[key]['net'])<.01
                m['orders']=obj['orders'];runs[key]=m
                counters[period]={k:obj[k] for k in ('calendar_markets','frames','reference_ready','observed_markets','ready_with_both_sides')}
                for t in obj['trades']:
                    all_rows.append(dict(window=period,account=scenario,arrival_seconds=delay,**t,
                                         submitted_beijing=bj(t['submitted']),settled_beijing=bj(t['settled_at'])))
    with (HERE/'trades.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=all_rows[0]);w.writeheader();w.writerows(all_rows)
    actual=observed()
    perday={k:json.loads((HERE/f'nov-{k}-days.json').read_bytes()) for k in SCENARIOS}
    manifest={}
    for p in sorted(HERE.glob('nov-*')):
        if p.name in ('nov-frames.jsonl.gz','nov-references.jsonl.gz','nov-labels.jsonl.gz','nov-ledger.jsonl.gz','nov-official.json'):
            with p.open('rb') as f:manifest[p.name]=hashlib.file_digest(f,'sha256').hexdigest()
    summary=dict(periods=counters,runs=runs,independent_days=perday,forward_paper=actual,
                 november_input_sha256=manifest,framework_commit='363b57256a7ec8fb7707a6ad8fc14e53dba6caa8')
    (HERE/'results.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    content=[
        '# BTC 主账户与主账户（优化版）回测',
        '',
        '每个窗口、每种配置各用独立的 $100 模拟本金。10 月按相同的 $10 单笔预算回放，两种策略均盈利。11 月的连续回放中，两者都在第一个 UTC 日跌到下一笔预算以下。',
        '',
        '## 扣费结果',
        '',
        '日期按 UTC。10 月窗口为北京时间 10 月 29 日 08:00 至 11 月 1 日 08:00，11 月窗口为 11 月 25 日 08:00 至 11 月 30 日 08:00。按原规则等待官方结算和回款。下列 6 次回放的期末持仓、挂单和待领取回款均为零。',
        '',
        '| 窗口 | 策略与单笔预算 | 已结笔数 | 胜率 | 手续费 | 扣费净盈亏 | 期末资金 | 最大已实现回撤 |',
        '|---|---|---:|---:|---:|---:|---:|---:|']
    for period,(label,_) in PERIODS.items():
        for k,n in SCENARIOS.items():
            s=runs[f'{period}-{k}-1s']
            content.append(f"| {label} | {n} | {s['n']} | {s['hit']:.1%} | ${s['fees']:.2f} | {money(s['net'])} | ${s['cash']:.2f} | ${s['dd']:.2f} |")
    content+=['','回撤按官方结果到达顺序，合并同一时刻的结算，以起始 $100 和后续每个已实现资金高点为参照。峰值可高于 $100，因此最大回撤金额也可能超过 $100。期中逐秒持仓估值另需完整的可卖买盘。',
        '','## 盈亏来自哪里','','两种策略的退出路径都是持有到官方结算。11 月，主账户按 $20 回放，赢一笔平均赚 $7.41，亏一笔平均损失 $17.41。优化版按 $10 回放，对应为 $4.25 与 $8.67。以本次实际盈亏幅度计算，分别需要 70.15% 和 67.08% 的胜率才能打平，本次只有 57.14% 和 56.76%。把手续费加回去，两者仍分别亏 $82.57 和 $88.06。','',
        '11 月连续账户耗尽可开仓资金后会空仓。为观察剩余几天的信号，另外每天独立从 $100 起跑，按当天开仓、最终结算计算。下表各天各用一份本金。','',
        '| UTC 日期 | 主账户 $20 | 优化版 $10 | 主账户 $10 对照 |','|---|---:|---:|---:|']
    for day in sorted(perday['main20']):
        d=datetime.fromtimestamp(int(day)*86400,timezone.utc).strftime('%m/%d')
        fields=[f"{money(perday[k][day][1])}（{perday[k][day][0]} 笔）" for k in SCENARIOS]
        content.append('| '+' | '.join([d,*fields])+' |')
    content+=['','11 月 27 日三个账户都盈利。独立重启五天，主账户两种预算各有一天盈利，优化版有两天盈利。','',
              '## 成交延迟','',
              '把到达盘口的最低等待从 1 秒改到 3 秒，其他条件相同。表中为各账户扣费净盈亏。11 月归档的观测时点不规则，实际模拟成交要等到窗口内的第一份观测。','',
              '| 窗口 | 最低到达延迟 | 主账户 $20 | 优化版 $10 | 主账户 $10 对照 |','|---|---:|---:|---:|---:|']
    for period,(label,_) in PERIODS.items():
        for delay in (1,3):
            content.append('| '+' | '.join([label,f'{delay} 秒']+[money(runs[f'{period}-{k}-{delay}s']['net']) for k in SCENARIOS])+' |')
    content+=['','## BTC 页面的实际前向模拟账本','',
              '同样取 11 月 25–29 日 UTC 开仓的交易，并跟到官方结算。窗口开始时两个历史账户均无未结持仓，下表列出各自已实现资金。','',
              '| 账户 | 窗口起始已实现资金 | 原单笔预算 | 已结笔数 | 胜率 | 手续费 | 扣费净盈亏 |','|---|---:|---|---:|---:|---:|']
    for key,name in [('MAIN','主账户'),('MAIN_OPTIMIZED','主账户（优化版）')]:
        a=actual[key]['window'];stakes='、'.join(f'${b:g} × {n} 笔' for b,n in sorted(a['budgets'].items()))
        content.append(f"| {name} | ${a['opening_realized_balance']:.2f} | {stakes} | {a['n']} | {a['hit']:.1%} | ${a['fees']:.2f} | {money(a['net'])} |")
    content+=['','前向账户此前积累了本金，用当时服务读取的盘口和原有仓位继续运行。历史回放统一从 $100 起步，11 月只使用归档买卖一档。两个实验能承受的连亏、可见深度和成交机会不同。','',
              '## 行情、规则与核验','',
              '- 从 BTC 页对应的 Paper 账户读取 MAIN 与 MAIN_OPTIMIZED 的当前运行参数。主账户单笔 $20、滚动 24 小时亏损上限 $300，优化版分别为 $10、$100，最多两笔在险。等额对照把主账户也设为 $10、$100。两个账户均按固定金额开仓，现金不足整笔预算时停止新开仓。','',
              '- 历史决策调用当前部署对应的 LiveSignals，执行调用 PaperExecution 和 TradeStore 的下单、延迟成交、确认与结算逻辑。代码核对覆盖两个信号分支。研究时钟驱动滚动 24 小时风控。各场胜负只在官方结果的记录时间入账，盈利回款再等待 60 秒。每轮至少间隔 2 秒评估，预检及提交复核使用当时同一份已见盘口。单独 REST 网络往返耗时没有归档。','',
              '- 原限价提交后，订单到达时必须有提交后的新鲜报价。按到达盘口每档最多取可见量的 50%，允许部分成交，超过两秒轮询宽限即撤单。提交后最早 12 秒确认。按每档真实成交价和各合约费率扣费。10 月 864 场的系数为 0.01，11 月 1,440 场为 0.05，指数均为 1。','',
              f"- 10 月从已核对来源指纹的 PendulumFlow CLOB 盘口快照和增量更新逐秒恢复买卖盘，同时按 Chainlink 现价和 TWAP 的实际接收时间供给策略。{counters['oct']['calendar_markets']} 个市场中，{counters['oct']['ready_with_both_sides']} 个至少有一帧同时满足参考价和双边盘口要求。与独立冻结的五秒档交叉核对，33,336 个双边时点共 66,672 侧的价格、数量及时间戳完全一致。",'',
              f"- 11 月从保存的中性行情观测中读取 {counters['nov']['frames']:,} 帧，{counters['nov']['ready_with_both_sides']:,}/{counters['nov']['calendar_markets']:,} 个市场有可用参考价和双边盘口。使用每场真实卖一数量，不补深档。正式结算记录的市场、两侧 token 和赢家与官方 Gamma 合约匹配。缺失、过期或时间晚于决策的证据跳过。两个窗口各自从零持仓开始，日期是按现有归档覆盖选取的。",'',
              '- OutcomeTick 用原持仓的份数、限价、独立读取的到达盘口及官方赢家重新撮合结算，覆盖主回放 784 笔，含延迟压力对照共 1,476 笔。单笔净额最大差异小于 $0.00001，来自逐档取整。信号生成、未成交订单、仓位和资金路径由生产 Paper 引擎回放。','',
              '## 复现与明细','',
              '在仓库根目录运行。october.py 使用 DuckDB，replay.py 和 days.py 使用本项目 Python 环境。framework.py 使用现有 OutcomeTick 回测环境。公开行情、模拟盘投影、逐笔结果与输入摘要均保存在研究目录。','',
              '```sh',
              'R=reports/btc-main-pair-20261130',
              'data/backtest-cache/twap-r2/validation-venv/bin/python "$R/october.py"',
              'for period in oct nov; do',
              '  for scenario in main20 opt10 main10; do',
              '    for latency in 1 3; do',
              '      PYTHONPATH=src python3.11 "$R/replay.py" "$period" "$scenario" --delay "$latency"',
              '    done',
              '  done',
              'done',
              'for scenario in main20 opt10 main10; do PYTHONPATH=src python3.11 "$R/days.py" "$scenario"; done',
              'python3.11 "$R/verify.py"',
              'data/backtest-cache/replay-venv/bin/python "$R/framework.py"',
              'python3.11 "$R/report.py"',
              'data/backtest-cache/replay-venv/bin/python "$R/plot.py"',
              '```','',
              '[Polymarket 合约与费率示例](https://gamma-api.polymarket.com/markets?slug=btc-updown-5m-1795564800) · [十月行情来源清单](https://dl.pendulumflow.com/v3.1/2026-10-29/09/2026-10-29T09.manifest.json) · [OutcomeTick 固定版本](https://github.com/outcometick/polymarket-backtest/tree/363b57256a7ec8fb7707a6ad8fc14e53dba6caa8)','','[两段资金曲线](equity.png) · [逐笔成交 CSV](trades.csv) · [汇总与输入 SHA-256](results.json) · [盘口核验](verification.json) · [独立引擎核验](framework-check.json)']
    (HERE/'README.md').write_text('\n'.join(content)+'\n')


if __name__=='__main__':
    main()
