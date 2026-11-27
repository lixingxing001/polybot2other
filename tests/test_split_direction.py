import sqlite3
from contextlib import closing

import pytest

from polybot2other.split_direction import SOURCE, TWAP, estimate, lower_probability


@pytest.fixture
def market_data(tmp_path):
    start = 1_795_000_200
    market = dict(slug=f"btc-updown-5m-{start}", condition="cond", up="u", down="d",
                  resolution_source=SOURCE, start=start, end=start+300)
    with closing(sqlite3.connect(tmp_path / "polybot2other-real-btc.sqlite3")) as db, db:
        db.execute("CREATE TABLE market_rounds(round_id,symbol,condition_id,up_token,down_token,started_at,ends_at,target_price)")
        db.execute("INSERT INTO market_rounds VALUES(?,?,?,?,?,?,?,?)",
                   (market["slug"], "BTC", "cond", "u", "d", start, start+300, 100.))
    (tmp_path / "live-accounts").mkdir()
    path = tmp_path / "live-accounts/market.references.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE reference_ticks(channel,source_ms,price,received_ms,PRIMARY KEY(channel,source_ms))")
        db.execute("CREATE TABLE reference_validation(round_id PRIMARY KEY,checked_at,verified)")
        for i in range(1, 71):
            s = start - i * 300
            db.execute("INSERT INTO reference_validation VALUES(?,?,1)", (f"btc-updown-5m-{s}", s+301))
            # i=1 closes at the current opening. Equal prices are Up.
            for ts, price in ((s+120,100.), (s+300, 100. if i % 2 else 99.)):
                db.execute("INSERT INTO reference_ticks VALUES(?,?,?,?)",
                           (TWAP, ts*1000, price, ts*1000))
        db.execute("INSERT INTO reference_ticks VALUES(?,?,100.,?)", (TWAP, (start+120)*1000, (start+120)*1000))
    return tmp_path, path, market, (start+120)*1000


def test_uses_only_verified_available_same_horizon_returns(market_data):
    directory, path, market, now = market_data
    result = estimate(directory, market, now)
    assert (result["up_wins"], result["samples"], result["seconds_left"]) == (35, 70, 180)
    start = market["start"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE reference_validation SET checked_at=? WHERE round_id=?", (now/1000+1, f"btc-updown-5m-{start-600}"))
        db.execute("UPDATE reference_validation SET verified=0 WHERE round_id=?", (f"btc-updown-5m-{start-900}",))
        db.execute("UPDATE reference_ticks SET received_ms=? WHERE source_ms=?", (now+1,(start-1200+120)*1000))
    result = estimate(directory, market, now)
    assert (result["up_wins"], result["samples"]) == (34, 67)


def test_mismatched_contract_stale_data_and_short_history_skip(market_data):
    directory, path, market, now = market_data
    assert "结算规则" in estimate(directory, {**market, "resolution_source": ""}, now)["reason"]
    assert "合约标识" in estimate(directory, {**market, "up": "x"}, now)["reason"]
    assert "超过 4 秒" in estimate(directory, market, now+4001)["reason"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM reference_validation")
    assert "只有 0" in estimate(directory, market, now)["reason"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE reference_ticks SET price=110 WHERE source_ms=?", (market["start"]*1000,))
    assert "目标价核对" in estimate(directory, market, now)["reason"]


def test_estimate_discounts_small_samples():
    assert lower_probability(0, 100) == pytest.approx(0)
    assert 0 < lower_probability(6, 10) < lower_probability(60, 100) < .6
    assert lower_probability(100, 100) < 1
