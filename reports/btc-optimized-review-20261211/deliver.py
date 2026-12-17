"""输出可核对的模拟成交明细、独立资金曲线比较及复盘报告。"""
import csv
import gzip
import hashlib
import json
from collections import Counter
from pathlib import Path
from review import ROOT, local

def read(name):
    with gzip.open(name,'rt') as file:
        return json.load(file)

def stats(entries):
    settled=sorted((t for t in entries if t['pnl'] is not None),key=lambda t:(t['settled_at'],t['id']))
    total=peak=dd=0
    for t in settled:
        assert abs(t['payout']-t['stake']-t['pnl'])<.00001
        total+=t['pnl']
        peak=max(peak,total)
        dd=max(dd,peak-total)
    return len(settled),sum(t['pnl']>0 for t in settled),total,dd

def usd(x):
    return f'＋${x:,.2f}' if x>0 else f'−${abs(x):,.2f}' if x<0 else '$0.00'

out=[]
def write(line=''):
    out.append(line)

current=read(ROOT/'ledger.json.gz')
archives=read(ROOT/'legacy.json.gz')
epochs=[('10/27 至 11/03',e) for e in archives['epochs'][:1]]
epochs.extend([('11/06 下午',archives['epochs'][1]),('11/06 至 11/20，本地',archives['epochs'][2]),('11/16 至 12/11，服务器',current)])
assert len(epochs)==4 and sum(len(e['trades']) for _,e in epochs)==1693
assert sum(stats(e['trades'])[0] for _,e in epochs)==1691
with (ROOT/'逐笔模拟成交.csv').open('w',encoding='utf-8-sig',newline='') as f:
    w=csv.writer(f)
    w.writerow(['独立账本','账本内成交编号','市场','方向','成交时间（北京）','结算时间（北京）','状态','成本（含费）','份数','成交均价','回款','净盈亏','结算来源'])
    for name,e in epochs:
        for t in e['trades']:
            w.writerow([name,t['id'],t['round_id'],t['side'],local(t['opened_at']).isoformat(),
                local(t['settled_at']).isoformat() if t['settled_at'] else '',t['status'],t['stake'],t['shares'],
                t['entry_price'],t['payout'],t['pnl'],t['settlement_source']])
write('# BTC 主账户（优化版）模拟成交复盘')
write()
write('截至北京时间 2026 年 12 月 11 日 15:03 的一致性快照。17:37 再查服务器，成交仍为 1,050 笔。当前策略的主要风险是单笔亏损比盈利大，少数盈利日承担了大部分收益。证据支持先用较小单笔额度做独立模拟对照。调整入场时机、提高模型分数或压低买价，目前都缺少跨时段的稳定收益。')
write()
write('## 历史账本')
write()
write('已核对 16 份历史归档及服务器数据，以下四个账本各有自己的本金。')
write()
write('| 账本 | 本金 | 总成交 | 已结算 | 胜率 | 已实现净盈亏 | 最大已实现回撤 |')
write('|---|---:|---:|---:|---:|---:|---:|')
for name,e in epochs:
    n,w,p,dd=stats(e['trades'])
    acc=e['account'][0] if isinstance(e['account'],list) else e['account']
    write(f"| {name} | ${acc['initial_balance']:,.2f} | {len(e['trades']):,} | {n:,} | {100*w/n:.2f}% | {usd(p)} | ${dd:.2f} |")
write()
write('最早两份归档各有一笔在归档时尚未结算，盈亏留空。本地账本有 39 笔与服务器账本的运行日期重叠。分别统计可看到各自当时的表现，把四份净值串在一起会误算回撤。最早两份保有成交记录，缺少逐次提交时的完整决策快照。')
write()
write('## 当前账户的收益来自哪里')
write()
write('| 维度 | 核对结果 |')
write('|---|---|')
write('| 执行 | 2,008 次买入委托，1,006 次全成、44 次部分成交、958 次撤销。成交覆盖 1,022 个不同市场。 |')
write('| 金额 | 初始 $100，前后单笔预算有 $5 和 $10 两种。总成交成本 $9,233.78，已计手续费 $177.73，期末 $284.29。每 $100 成交成本赚 $2.00。 |')
write('| 盈亏结构 | 702 胜、348 负。平均盈利 $4.60，平均亏损 $8.75，胜率 66.86%。按这组平均盈亏打平约需 65.54% 胜率。 |')
write('| 收益集中 | 按北京时间结算，12/10 赚 $122.45，占全期盈利 66.45%。12 月合计赚 $91.02，扣除 12/10 后亏 $31.43。全期剔除最赚钱的三个结算日后亏 $58.65。 |')
write('| 回撤 | 11/18 10:32 至 11/20 03:54，已实现权益从 $170.62 跌到 $42.95，回撤 $127.67，占高点 74.83%。 |')
write('| 方向与时点 | Up 491 笔赚 $97.20，Down 559 笔赚 $87.09。首分钟 506 笔赚 $91.88。剔除首分钟后剩余 544 笔赚 $92.40，最大回撤仍有 $124.53。 |')
write('| 概率可靠性 | 入场模型分数平均 72.06%，实际胜率 66.86%。分数至少 75% 的 323 笔合计亏 $15.87。将含费优势门槛抬到 5%，原成交中只剩 267 笔，合计亏 $78.59。 |')
write('| 成交价格 | 在原成交中只保留信号卖一不超过 60 美分的单，留下 147 笔、赚 $97.80、回撤 $63.51。其中 12/06 之后只剩 23 笔、赚 $2.37。 |')
write('| 执行摩擦 | 在份数和胜负完全不变的算术压力测试中，每份额外花 1 美分，净盈利降至 $43.02。额外花 2 美分，全期约亏 $98.24。真实滑点还会改变成交量及手续费。 |')
write()
write('回撤仅按已结算的损益计算。有一场的正式结果在市场结束约 182 小时后才入账。研究按实际结算时间更新权益；缺少成交的日期无法代表当日没有交易机会。')
write()
write('![主账户已实现权益与回撤](权益与回撤.png)')
write()
write('## 相同历史委托下改变仓位')
write()
write('在原先出现的 2,008 次委托上，按提交顺序重算预算。沿用逐档成交、手续费、最低份数、现金占用与结算时点。原金额复现了全部 1,050 笔和总盈亏。该比较限定原有机会，新策略未来可能获得其他委托；后文的盘口回放允许路径改变。')
write()
write('| 规则 | 成交 | 净盈亏 | 期末资金 | 最大已实现回撤 | 每 $100 成交成本净盈亏 |')
write('|---|---:|---:|---:|---:|---:|')
results=json.loads((ROOT/'opportunities.json').read_text())
for k,n in [('original','历史原额度'),('five','单笔最多 $5'),('equity-4','每局最多已实现权益的 4%'),('equity-5','每局最多已实现权益的 5%'),('equity-6','每局最多已实现权益的 6%'),('calibrated','用已结算样本校准概率')]:
    s=results['当前服务器'][k]['all']
    write(f"| {n} | {s['n']:,} | {usd(s['net'])} | ${100+s['net']:.2f} | ${s['dd']:.2f} | {usd(s['roi']*100)} |")
write()
write('固定 $5 后，历史原机会的最大回撤下降 47.5%，盈利也下降 51.7%。单笔降低有助于压低美元波动，单位投入收益从 2.00% 降至 1.78%。动态 5% 在亏损后预算变小，1,713 次原委托过不了最低下单门槛，仅剩 157 笔成交。')
write()
write('概率校准按决策前卖一分三档，用当时已结算的最近 200 笔原策略成交估计胜率偏差，每档加 30 个零偏差先验样本。当前账本最后一段保留 60 笔、亏 $4.18；同一方法在旧本地账本赚 $97.77。后者原策略赚 $50.88。跨期差异不支持直接替换概率模型。')
write()
write('## 逐帧回放')
write()
write('每个时段、每种规则从独立账户开始。核心比较采用 $1,000 本金、单笔 $20、滚动 24 小时 $100 亏损额度和最多两笔在险。订单到达时最多消耗可见盘口的 50%，使用提交后的报价，按每个市场参数计费，并等正式结算和回款。减少仓位的对照仅改每笔金额。日期按 UTC，三个时段均按可核查的归档覆盖选取。')
write()
write('| 时段 | 到达延迟 | 现规则 $20 | 只限信号卖一 60 美分 $20 | 低价连续确认 $20 | 现规则 $10 |')
write('|---|---:|---:|---:|---:|---:|')
r=ROOT/'replay'
def get(p,s,d):
    path=r/f'{p}-{s}-{d}s.json'
    if path.exists():
        return json.loads(path.read_text())
    assert s=='baseline' and d==3 and p in ('oct','nov')
    z=read(ROOT.parent/'btc-main-pair-20261130'/'capital-1000'/f'{p}-opt20-{d}s.json.gz')
    return dict(net=z['realized'],trades=len(z['trades']),realized_drawdown=stats(z['trades'])[3])
for p,label in [('oct','10/29 至 10/31'),('nov','11/25 至 11/29'),('dec','12/08 至 12/10')]:
    for d in (1,3):
        cells=[]
        for s in ('baseline','ask60','confirmed_price','cash1000-stake10'):
            a=get(p,s,d)
            cells.append(f"{usd(a['net'])}（{a['trades']} 笔）")
        write('| '+' | '.join([label,f'{d} 秒',*cells])+' |')
write()
write('低价连续确认在原方向信号上要求卖一不超过 60 美分，至少两次不同的新报价仍符合条件，两次横跨至少两秒，相邻有效检查最多间隔五秒。订单限价也封在 60 美分。仅限信号卖一的版本沿用原委托限价缓冲。')
write()
write('低价连续确认在 10 月和 11 月为正，11 月两种延迟都由同一笔盈利 $75.40 的交易支撑。12 月 1 秒和 3 秒分别只有 4 笔、5 笔，均为负。相同市场在两种延迟下重复测试，不能将样本合并计数。10 月和 11 月原规则在 1 秒下的逐笔结果与先前归档完全一致。')
write()
write('12 月额外冻结了 864 个市场的合约、官方结算与 79,804 帧盘口；791 个市场至少一次具备有效的双边报价和参考价。只使用当时记录的卖一深度。12 月结果出自定完候选规则后的新回放，但该月的历史账本在选规则时已经可见。10 月与 11 月用于比较多个候选，三个时段都不能替代未来的同期独立模拟。')
write()
write('## 与线上原始本金相同的逐帧验证')
write()
write('各组以 $100 起跑，采用相同入场信号、相同风控、相同盘口，只改变单笔金额。每格依次为扣费净盈亏、最大已实现回撤、成交数。')
write()
write('| 时段 | 到达延迟 | 单笔 $10 | 单笔 $5 |')
write('|---|---:|---:|---:|')
for p,label in [('oct','10/29 至 10/31'),('nov','11/25 至 11/29'),('dec','12/08 至 12/10')]:
    for d in (1,3):
        cells=[]
        for b in (10,5):
            if b==10 and p!='dec':
                z=read(ROOT.parent/'btc-main-pair-20261130'/f'{p}-opt10-{d}s.json.gz')
                # 原回放同一时间的结算合并后计算回撤。
                combined=Counter()
                for t in z['trades']: combined[t['settled_at']]+=t['pnl']
                eq=peak=dd=0
                for a in sorted(combined):
                    eq+=combined[a];peak=max(peak,eq);dd=max(dd,peak-eq)
                n,net=len(z['trades']),z['realized']
            else:
                a=get(p,f'cash100-stake{b}',d)
                n,net,dd=a['trades'],a['net'],a['realized_drawdown']
            cells.append(f'{usd(net)} / ${dd:.2f} / {n} 笔')
        write('| '+' | '.join([label,f'{d} 秒',*cells])+' |')
write()
write('## 建议与验收')
write()
write('先在 BTC 页为主账户（优化版）并行比较原额度与单笔 $5。两个模拟账户从同一时刻、同一可用本金开始，使用相同的行情、费率、风控和结算规则。原有账本继续累计。记录因最低份数、深度、限价和可用现金而放弃的机会。')
write()
write('建议满 14 天且每组至少有 100 个不同市场结算，再判断是否替换。预先比较扣费盈亏、相对同起点的回撤金额和比例、每 $100 成交成本的收益，以及去掉最佳结算日后的结果。候选需要扣费为正、最大回撤至少少 25%，并且去掉最佳日仍不亏，才能考虑替换。若提出提高单位投入收益，须与相同风险预算的对照另行比较。')
write()
write('本次只运行离线研究。按市场逐场核对官方费率和结果，2026 年 12 月的公开合约快照及计算说明见下方。')
write()
write('[逐笔模拟成交 CSV](逐笔模拟成交.csv) · [统计汇总](review.json) · [相同委托仓位对照](opportunities.json) · [逐帧结果目录](replay/) · [Polymarket 官方费用说明](https://docs.polymarket.com/trading/fees)')
(ROOT/'复盘报告.md').write_text('\n'.join(out)+'\n')
print('账本与明细',sum(len(e['trades']) for _,e in epochs),'笔')
