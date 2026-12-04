"""Paper research rules for the last minute of a BTC 60-second TWAP contract."""
from dataclasses import dataclass
from math import ceil, erf, isfinite, sqrt
from statistics import fmean


@dataclass(frozen=True)
class Terminal:
    mark: float
    sigma: float
    up: float


def closing_twap(target, published, seconds_left, spot_window):
    """Forecast a rolling 60s average using only 180 spot ticks visible at decision.

    The level anchors to the published TWAP. Known spot samples leaving its
    window are replaced by the last spot, the random-walk conditional mean.
    """
    if not 1 <= seconds_left <= 60 or len(spot_window) != 180:
        return None
    if not all(isfinite(p) and p > 0 for p in (*spot_window, target, published)):
        return None
    recent = spot_window[-60:]
    last = recent[-1]
    expiry = published + sum(last - x for x in recent[:seconds_left]) / 60
    rms = sqrt(fmean((b-a)**2 for a, b in zip(spot_window, spot_window[1:])))
    diffusion = rms * sqrt(seconds_left*(seconds_left+1)*(2*seconds_left+1)/6) / 60
    tracking = abs(published-fmean(recent))
    sigma = max(0.01, sqrt(diffusion**2 + tracking**2))
    return Terminal(expiry, sigma, (1 + erf((expiry-target)/(sigma*sqrt(2))))/2)


def candidate_intent(rule, left, target, projection, n, wins, books, fee_rate):
    """Return (side, maximum price) based on the as-of tick alone."""
    if not 15 <= left <= (35 if rule == 'C' else 60):
        return None
    if rule == 'A':
        if n < 60:
            return None
        up = wins/n
        penalty = 2 * sqrt(up*(1-up)/n)
    elif rule in ('B','C'):
        if projection is None:
            return None
        if rule == 'C' and abs(projection.mark-target) < 2 * projection.sigma:
            return None
        up, penalty = projection.up, 0.
    else:
        raise ValueError(rule)
    options = []
    for i, book in enumerate(books):
        if book is None:
            continue
        bid, _, ask, _, _, _, _, tick = book
        if not .50 <= ask <= .95 or (rule == 'C' and bid < .75):
            continue
        tick = float(tick)
        limit = round((ceil((ask-1e-10)/tick) + int((.02+1e-10)/tick))*tick, 6)
        if not 0 < limit < 1:
            continue
        edge = (up if i == 0 else 1-up)-penalty-limit-fee_rate*limit*(1-limit)
        if edge >= (.08 if rule == 'C' else .05):
            options.append((edge, i, limit))
    if options:
        _, side, limit = max(options)
        return side, limit
    return None


def book_pressure_intent(rule, elapsed, current, previous):
    """Observe the executable Up token only; require two independently timed quotes."""
    if previous is None or current is None or not 25 <= elapsed <= 255:
        return None
    bid,bid_size,ask,ask_size,_,src,received,tick = current
    prev_bid,prev_bid_size,prev_ask,prev_ask_size,_,prev_src,prev_recv,_ = previous
    if not 3000 <= src-prev_src <= 15000 or not 3000 <= received-prev_recv <= 15000:
        return None
    if not .20 <= ask <= .80 or ask-bid > .0200001 or bid_size < 2*ask_size:
        return None
    change=(bid+ask-prev_bid-prev_ask)/2
    if rule == 'D':
        matches=change>=.05-1e-9
    elif rule == 'E':
        matches=change<=-.05+1e-9
    elif rule == 'F':
        matches=abs(change)<=.01+1e-9 and bid_size>=3*ask_size and prev_bid_size>=3*prev_ask_size
    else:
        raise ValueError(rule)
    if matches:
        return 0, round(ask+float(tick),6)
    return None


def final_seconds_limit(target, projection, ask, rate):
    """Buy Up near fixing only where the forecast clears both cost and uncertainty."""
    if projection is None or not .10 <= ask <= .98 or projection.mark-target < 3*projection.sigma:
        return None
    limit=min(.99,round(ask+.01,6))
    if projection.up-limit-rate*limit*(1-limit)<.03:
        return None
    return limit


def high_fixing_limit(target, terminal, spot, left, ask, tick):
    """Test a late Up bid after a 20bp immediate spot drop and a five-sigma haircut."""
    if terminal is None or not .90 <= ask <= .999 or not 0 < left <= 11:
        return None
    stressed = terminal.mark - 5*terminal.sigma - .002*spot*left/60
    if stressed <= target:
        return None
    cap_ticks=int((.999+1e-9)/tick)
    quoted_ticks=round(ask/tick)
    if abs(quoted_ticks*tick-ask)>1e-6:
        return None
    return round(min(cap_ticks,quoted_ticks+1)*tick,6)
