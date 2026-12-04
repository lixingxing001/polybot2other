"""Production TWAP and causally available book/spot features for 5-minute BTC."""
from bisect import bisect_left, bisect_right
from collections import deque
from math import log

from polybot2other.split_direction import MAX_AGE_MS
from polybot2other.twap_feed import MINUTE, SIGMA_CHANGES, forecast
from replay_twap import FLAGS, SPOT, load_spot


def limit(x, bound):
    return min(bound, max(-bound, x))


def logit(p):
    p = min(.995, max(.005, p))
    return log(p/(1-p))


def fresh_spot(stamps, ticks, cutoff):
    i = bisect_right(stamps, cutoff)-1
    while i >= 0 and cutoff-stamps[i] <= MAX_AGE_MS:
        stamp, price, recv, snapshot = ticks[i]
        if recv <= cutoff:
            return None if snapshot else price
        i -= 1
    return None


def prepare(markets, events, start, end):
    stamps, ticks = load_spot(SPOT, FLAGS)
    prev_slug, history = None, deque()
    records = []
    for at, kind, slug, payload in events:
        m = markets[slug]
        if kind or not start <= m['start'] < end:
            continue
        if prev_slug != slug:
            history.clear()
            prev_slug = slug
        k, pair = payload
        up, down = pair
        q = (up[0]+up[2]+2-down[0]-down[2])/4
        prior_q = None
        while history and at-history[0][0]>16000:
            history.popleft()
        for old_at, old_q in reversed(history):
            if old_at<=at-10000:
                prior_q=old_q
                break
        history.append((at,q))
        left = bisect_left(stamps, at-(SIGMA_CHANGES+1)*MINUTE-2*MAX_AGE_MS)
        right = bisect_right(stamps,at)
        model = forecast(k, m['end'], at,ticks[left:right])
        p=model.get('p_up')
        f = ext = None
        if p is not None:
            z=logit(q)
            f=(limit(z,3),limit(logit(p)-z,2))
            old_price=fresh_spot(stamps,ticks,model['as_of_ms']-10000)
            if prior_q is not None and old_price is not None:
                move=limit((model['spot']-old_price)/model['remaining_sigma_dollars'],2)
                def imbalance(b):
                    return (b[1]-b[3])/(b[1]+b[3])
                ext=f+(move,limit(z-logit(prior_q),1),(imbalance(up)-imbalance(down))/2)
        records.append((at,slug,q,f,ext,model.get('as_of_ms'),model.get('tau_minutes'),pair))
    return records
