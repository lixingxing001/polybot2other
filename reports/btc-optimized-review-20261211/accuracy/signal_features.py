"""候选特征全由当时已知的现价历史、选中方向和报价计算。"""
from math import log,sqrt
import statistics

NAMES=['ask','direction_score','elapsed_minutes','direction_distance_bps','twap_distance_bps',
       'favor_fraction_30','adverse_distance_15','volatility_ratio']

def values(spot,twap,target,side,ask,score,move,elapsed):
    if len(spot)<2 or not twap or not target:
        return None
    sign=1 if side=='Up' else -1
    end=spot[-1][0]
    history=[(s,p) for s,p in spot if s>=end-90000]
    if history[0][0]>end-85000 or max((b[0]-a[0] for a,b in zip(history,history[1:])),default=10000)>4000:
        return None
    d=lambda p:sign*(p/target-1)*10000
    recent=[(s,p) for s,p in history if s>=end-30000]
    past=[d(p) for s,p in recent if s>=end-15000]
    def vol(points):
        returns=[(log(b[1]/a[1])*10000)**2 for a,b in zip(points,points[1:])]
        return max(.25,sqrt(sum(returns)/((points[-1][0]-points[0][0])/1000)))
    # 同侧时间按相邻记录间隔积分，采样不齐时不会放大密集报价的影响。
    span=recent[-1][0]-recent[0][0]
    occupied=sum((b[0]-a[0]) for a,b in zip(recent,recent[1:]) if d(a[1])>0)
    return [ask,score,elapsed/60,abs(move),d(twap),occupied/span,
            max(past)-d(history[-1][1]),vol(recent)/vol(history)]

def predict(x,params):
    import math
    logits=params['intercept']+sum(b*max(-4,min(4,(v-m)/s)) for v,m,s,b in zip(x,params['mean'],params['std'],params['weight']))
    return 1/(1+math.exp(-logits))
