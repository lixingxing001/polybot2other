"""Plot settled equity at the official receipt time, extending flat balances to the end."""
import argparse
from collections import defaultdict
from datetime import datetime,timedelta,timezone
import gzip
import json
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.dates as dates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

HERE=Path(__file__).resolve().parent
parser=argparse.ArgumentParser()
parser.add_argument('--result-dir',type=Path,default=HERE)
result_dir=parser.parse_args().result_dir
BJT=timezone(timedelta(hours=8))
font=Path('/System/Library/Fonts/STHeiti Light.ttc')
if font.is_file():
    from matplotlib import font_manager
    font_manager.fontManager.addfont(str(font))
    plt.rcParams['font.family']=FontProperties(fname=str(font)).get_name()
plt.rcParams['axes.unicode_minus']=False
scenarios=[('main20','主账户 · 每笔 $20','#9d3d28'),('opt20','优化版 · 每笔 $20','#087f5b'),
           ('opt10','优化版 · 每笔 $10','#087f5b'),('main10','主账户对照 · 每笔 $10','#20549a')]
scenarios=[entry for entry in scenarios if (result_dir/f'oct-{entry[0]}-1s.json.gz').is_file()]
with gzip.open(result_dir/f'oct-{scenarios[0][0]}-1s.json.gz') as f:
    initial_balance=json.load(f).get('initial_balance',100.)
fig,axes=plt.subplots(1,2,figsize=(12,4.6),sharey=True)
for ax,period,day,period_days in zip(axes,('oct','nov'),('2026-10-29','2026-11-25'),(3,5)):
    start=datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    end=start+timedelta(days=period_days)
    curves=[]
    last_receipt=end
    for scenario,label,color in scenarios:
        with gzip.open(result_dir/f'{period}-{scenario}-1s.json.gz') as f:
            run=json.load(f)
        assert run.get('initial_balance',100.)==initial_balance
        tr=run['trades']
        pnl=defaultdict(float)
        for t in tr:
            pnl[t['settled_at']]+=t['pnl']
        x=[start]
        y=[initial_balance]
        for t,val in sorted(pnl.items()):
            x.append(datetime.fromtimestamp(t,timezone.utc));y.append(y[-1]+val)
        curves.append((x,y,label,color))
        last_receipt=max(last_receipt,x[-1])
    chart_end=last_receipt+(end-start)*.012
    for x,y,label,color in curves:
        x.append(chart_end);y.append(y[-1])
        ax.step(x,y,where='post',lw=1.8,color=color,label=label,alpha=.95)
    ax.axhline(initial_balance,color='#777',linestyle=':',linewidth=1,zorder=0)
    ax.set_xlim(start,chart_end)
    ax.set_title('10 月回放' if period=='oct' else '11 月回放',loc='left',fontsize=14,pad=9)
    ticks=[start+timedelta(days=i) for i in range(period_days+1)]
    ax.set_xticks(ticks);ax.xaxis.set_major_formatter(dates.DateFormatter('%m/%d',tz=BJT))
    ax.grid(axis='y',color='#dcdcdc',linewidth=.7)
    for spine in ('top','right'):
        ax.spines[spine].set_visible(False)
    if initial_balance==100.:
        ax.set_ylim(bottom=0)
axes[0].set_ylabel('初始本金 + 累计已实现盈亏（美元）')
fig.legend(*axes[0].get_legend_handles_labels(),loc='upper center',bbox_to_anchor=(.5,.989),ncol=3,frameon=False)
fig.text(.5,.035,f'北京时间每日 08:00 的日期刻度 · 每段独立从 ${initial_balance:,.0f} 开始 · 最低成交延迟 1 秒',ha='center',fontsize=10,color='#414141')
fig.subplots_adjust(top=.82,bottom=.17,wspace=.13,left=.075,right=.98)
fig.savefig(result_dir/'equity.png',dpi=160,facecolor='white')
