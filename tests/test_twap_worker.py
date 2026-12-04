from contextlib import closing
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest

from polybot2other.split_settings import write_paper_limit
from polybot2other.twap_lead import LeadLedger
from polybot2other.twap_paper import TwapWorker


def test_round_change_during_quote_read_never_executes_or_displays_old_market():
    start = 1_800_000_000
    end = (start + 300) * 1000
    now = [end - 500]
    feed = Mock()
    market = {"slug": f"btc-updown-5m-{start}", "start": start, "end": start + 300,
              "condition": "test", "up": "1", "down": "2"}
    feed.market.return_value = market, .05

    def delayed_books(*_):
        now[0] = end + 100
        return {}

    feed.books.side_effect = delayed_books
    feed.model.return_value = {"as_of_ms": end - 1000, "p_up": .9}
    with closing(LeadLedger(":memory:")) as ledger, closing(TwapWorker(ledger, feed)) as worker:
        with patch("polybot2other.twap_paper.clock_ms", side_effect=lambda: now[0]):
            report = worker.step()
        assert report["market"] == {} and not report["model"] and not report["quotes"]
        assert not report["health"]["market_ok"] and not report["health"]["model_ok"]
        assert not report["decisions"] and not report["trades"]


def test_market_unavailable_still_publishes_account_and_health():
    feed = Mock()
    feed.market.side_effect = ValueError("合约未确认")
    with closing(LeadLedger(":memory:")) as ledger, closing(TwapWorker(ledger, feed)) as worker:
        report = worker.step()
    assert report["strategy_id"] == "BTC_TWAP_LEAD_R2_PAPER_V1"
    assert report["mode"] == "PAPER_ONLY" and report["account"]["cash"] == 1000
    assert report["health"]["errors"] == ["合约 · 合约未确认"]
    assert not report["health"]["books_ok"] and not report["health"]["model_ok"]
    feed.books.assert_not_called()


@pytest.mark.parametrize(("at_intent", "at_confirmation"), [("24", "4.25"), ("4.25", "24"), ("24", "24")])
def test_l1_reloads_stake_and_honors_pending_size_and_fee_budget(tmp_path, at_intent, at_confirmation):
    start = 1_800_000_000
    ms = start * 1000
    market = dict(start=start, end=start+300, slug=f"btc-updown-5m-{start}", up="u", down="d", condition="btc")
    now = ms + 181_000
    feed = Mock()
    feed.market.return_value = market, .05

    def books(*_):
        def book(bid, ask):
            return dict(bids=[(bid, 100)], asks=[(ask, 100)], min_size=5, tick=.01, fee_rate=.05,
                        source_ms=now, received_ms=now)
        return {"u": book(.51, .54), "d": book(.45, .48)}

    feed.books.side_effect = books
    feed.model.side_effect = lambda *_: dict(p_up=.70, chainlink_p_up=.68, as_of_ms=now, lead_observed=True)
    config = tmp_path / "settings.json"
    with closing(LeadLedger(tmp_path / "twap.sqlite3")) as ledger, closing(TwapWorker(ledger, feed, settings_path=config)) as worker:
        with patch("polybot2other.twap_paper.clock_ms", side_effect=lambda: now):
            config.write_text("invalid")
            rejected = worker.step()
            assert rejected["health"]["errors"] and rejected["rules"]["max_per_round"] is None
            assert rejected["decisions"][0]["action"] == "WAIT" and not rejected["trades"]
            write_paper_limit(config, Decimal(at_intent))
            now += 1200
            first = worker.step()
            assert first["decisions"][0]["action"] == "BUY_PENDING" and not first["trades"]
            write_paper_limit(config, Decimal(at_confirmation))
            now += 1200
            result = worker.step()
            fill = result["trades"][0]
            assert result["rules"]["max_per_round"] == float(at_confirmation)
            budget = min(float(at_intent), float(at_confirmation))
            assert fill["fee"] > 0 and budget - .01 < fill["gross"] + fill["fee"] <= budget
            assert result["participation"] == dict(observed_closed=0, entered_closed=0)
            assert ledger.snapshot(ms+300_000)["participation"] == dict(observed_closed=1, entered_closed=1)
            config.write_text("invalid")
            feed.model.side_effect = lambda *_: dict(p_up=.25, chainlink_p_up=.25, as_of_ms=now, lead_observed=True)
            now += 1200
            assert worker.step()["decisions"][0]["action"] == "SELL_PENDING"
            now += 1200
            assert worker.step()["account"]["early_exits"] == 1
