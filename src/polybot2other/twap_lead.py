"""Independent L1 Paper candidate using observed, completed BTCUSDT one-second bars."""
import json
import math
import threading

from .split_feed import clock_ms
from .split_paper import FEED_ERRORS
from .tail_market import BINANCE, SCALE, public_json, units
from .twap_feed import TwapFeed
from .twap_ledger import INTENT_TTL_MS, SIDES, TwapLedger, _book, sweep

STRATEGY = "BTC_TWAP_LEAD_R2_PAPER_V1"
EDGE = 60_000


class ClosedSeconds:
    def __init__(self):
        self.lock = threading.Lock()
        self.bars = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.collect, daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=7)

    def record(self, rows, start_ms, received):
        updates = {}
        for row in rows:
            opened, close_ms, price = int(row[0]), int(row[6]), float(row[4])
            # A bar already complete when the request left can never be a partial close.
            if (opened % 1000 == 0 and close_ms == opened+999 and close_ms < start_ms <= received
                    and received-opened <= 25_000 and math.isfinite(price) and price>0):
                updates[opened//1000] = (price, received)
        with self.lock:
            for second, bar in updates.items():
                self.bars.setdefault(second, bar)
            self.bars = {t:bar for t,bar in self.bars.items() if t*1000>=received-30_000}

    def collect(self):
        while not self.stop.is_set():
            start = clock_ms()
            try:
                rows = public_json(BINANCE+"/klines", {"symbol":"BTCUSDT","interval":"1s","limit":12})
                self.record(rows,start,clock_ms())
            except FEED_ERRORS:
                pass
            self.stop.wait(max(.1,(start+1000-clock_ms())/1000))

    def correct(self, model, now):
        if "p_up" not in model:
            return model
        base = model["as_of_ms"]//1000-1
        latest = (now-500)//1000-1
        with self.lock:
            anchor = self.bars.get(base)
            bar = self.bars.get(latest)
        visible = (anchor and bar and max(anchor[1],bar[1])<=now)
        result = {**model,"chainlink_p_up":model["p_up"],"lead_observed":bool(visible)}
        if not visible:
            return result
        move = bar[0]/anchor[0]-1 if latest>base else 0.
        delta = model["spot"]*move*min(1.,model["tau_minutes"])
        z = (model["projected_final_twap"]+delta-model["target_price"])/model["remaining_sigma_dollars"]
        p = .5*math.erfc(-z/math.sqrt(2))
        result.update(p_up=p,p_down=1-p,lead_received_ms=bar[1],lead_source_ms=1000*(latest+1)-1,
                      lead_change=move,lead_delta_dollars=delta)
        return result


class LeadFeed(TwapFeed):
    def __init__(self):
        super().__init__()
        self.seconds = ClosedSeconds()
        self.seconds.start()

    def model(self, market, now):
        return self.seconds.correct(super().model(market,now),now)


class LeadLedger(TwapLedger):
    def __init__(self,path):
        super().__init__(path, entry_edge=EDGE)

    def observe(self, market, books, model, now_ms):
        slug=market["slug"]
        row=self.db.execute("SELECT shares,pending FROM rounds WHERE slug=?", (slug,)).fetchone()
        holding=bool(row and row["shares"])
        pending=json.loads(row["pending"]) if row and row["pending"] else None
        if pending and now_ms-pending["at"]>INTENT_TTL_MS:
            pending=None
        # Match the L1 history. Deeper levels never expand executable volume.
        top={key:{**b,"asks":sorted(b["asks"])[:1],"bids":sorted(b["bids"],reverse=True)[:1]}
             for key,b in books.items()}
        left=market["end"]-now_ms/1000
        reason=""
        if left>120 or (left<15 and not holding and not pending):
            reason="等待截止前 15 至 120 秒的入场窗口"
        elif not holding and "p_up" in model:
            normalized={side:_book(top.get(market[side.lower()]),now_ms) for side in SIDES}
            if all(normalized.values()):
                plans=[]
                budget = self.available_entry_budget()
                for side,b in normalized.items():
                    prob=model["p_up"] if side=="Up" else 1-model["p_up"]
                    plan=sweep(b,side,units(prob),True,budget,entry_edge=EDGE)
                    if plan:plans.append(plan)
                if plans:
                    best=max(plans,key=lambda plan:plan.edge)
                    b=normalized[best.side]
                    ask,bid=b["asks"][0][0],b["bids"][0][0]
                    uplift=(model["p_up"]-model["chainlink_p_up"])*(1 if best.side=="Up" else -1)
                    if not (pending and pending["side"]==best.side):
                        if not model.get("lead_observed"):
                            reason="等待决策时已收到的币安完整一秒收盘价"
                        elif not (15<=left<=120 and .12*SCALE<=ask<=.88*SCALE and ask-bid<=.04*SCALE):
                            reason="报价区间、价差或剩余时间未达到入场条件"
                        elif uplift<.005:
                            reason="短时价格变动对该方向的概率提升不足 0.5 个百分点"
        return super().observe(market,top,{**model,**({"reason":reason} if reason else {})},now_ms)
