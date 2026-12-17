"""绘制冻结模拟账本的结算权益与回撤。"""
import gzip
import json
from itertools import accumulate, groupby
from datetime import datetime
import matplotlib
matplotlib.use('Agg')
from matplotlib import dates as mdates, pyplot as plt
from matplotlib.font_manager import FontProperties
from review import ROOT, local, TZ

font='/System/Library/Fonts/STHeiti Medium.ttc'
prop=FontProperties(fname=font)
ds=json.loads(gzip.decompress((ROOT/'ledger.json.gz').read_bytes()))
trades=sorted(ds['trades'],key=lambda t:t['settled_at'])
times=[local(ds['account'][0]['created_at'])]
balance=[ds['account'][0]['initial_balance']]
for at,group in groupby(trades,key=lambda t:t['settled_at']):
    times.append(local(at))
    balance.append(balance[-1]+sum(t['pnl'] for t in group))
peaks=list(accumulate(balance,max))
draw=[e-p for e,p in zip(balance,peaks)]
trough=draw.index(min(draw));peak=balance[:trough].index(peaks[trough])
assert abs(draw[trough]+127.673237)<1e-5 and abs(balance[-1]-284.285574)<1e-5
fig,(ax,dd)=plt.subplots(2,1,sharex=True,figsize=(10.8,5.8),dpi=155,gridspec_kw={'height_ratios':[2,1]})
fig.subplots_adjust(left=.095,right=.97,bottom=.12,top=.89,hspace=.20)
fig.suptitle('BTC 主账户（优化版）｜实际模拟成交',fontproperties=prop,size=16,x=.095,ha='left')
ax.step(times,balance,where='post',lw=1.55,color='#17686e')
dd.fill_between(times,draw,0,step='post',color='#be5846',alpha=.76)
for a in (ax,dd):
    a.spines[['top','right']].set_visible(False);a.grid(axis='y',alpha=.19);a.set_axisbelow(True)
ax.annotate(f'${balance[-1]:.2f}',(times[-1],balance[-1]),xytext=(-8,7),textcoords='offset points',ha='right',color='#17686e')
ax.scatter([times[peak],times[trough]],[balance[peak],balance[trough]],s=20,c='#a24c3e',zorder=4)
dd.annotate(f'−${-draw[trough]:.2f}',(times[trough],draw[trough]),xytext=(8,1),textcoords='offset points',color='#703223')
ax.set_ylabel('已实现权益（美元）',fontproperties=prop)
dd.set_ylabel('距高点回撤（美元）',fontproperties=prop)
dd.xaxis.set_major_locator(mdates.AutoDateLocator(tz=TZ,minticks=5,maxticks=9))
dd.xaxis.set_major_formatter(mdates.DateFormatter('%m/%d',tz=TZ))
dd.set_xlabel('按实际结算时间，北京时间',fontproperties=prop)
fig.savefig(ROOT/'权益与回撤.png',facecolor='white')
