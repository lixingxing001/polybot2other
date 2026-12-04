import sqlite3

import pytest

from polybot2other.kelly_model import KellyModel, POLICY, kelly_fraction


START = 1_800_000_000.


@pytest.fixture
def model(tmp_path):
    clock = [START]
    instance = KellyModel(tmp_path / "probability.sqlite3", clock=lambda: clock[0])
    yield instance, clock
    instance.close()


def add(instance, clock, index, *, won=True, score=.9, side="Up", family="MAIN", step=1800):
    clock[0] = START + index*step
    row = instance.observe(f"r{index}", side, score, 200, clock[0], clock[0]+200,
                           .65, signal_family=family, snapshot_id=f"snapshot-{index}")
    clock[0] += 201
    instance.resolve(f"r{index}", side if won else ("Down" if side == "Up" else "Up"), clock[0])
    return row


def test_binary_formula_and_fraction_caps():
    assert kelly_fraction(.55, .52, fraction=1, max_fraction=1) == pytest.approx(.0625)
    assert kelly_fraction(.55, .52, fraction=.25, max_fraction=1) == pytest.approx(.015625)
    assert kelly_fraction(.55, .52) == .005
    assert kelly_fraction(.9, .95) == 0
    assert kelly_fraction(.08, .05, fraction=1, max_fraction=1) == pytest.approx(.03/.95)
    assert kelly_fraction(1, .2, fraction=1, max_fraction=1) == 1
    assert kelly_fraction(0, .2) == 0
    assert kelly_fraction(.9, .2, max_fraction=0) == 0


@pytest.mark.parametrize("field,value", [(key, value) for key in ("p", "c", "fraction", "max_fraction")
    for value in (True, None, "0.6", float("nan"), float("inf"), -1, 1.1)] + [("c",0), ("c",1), ("fraction",0)])
def test_formula_rejects_invalid_numbers(field, value):
    args = {"p": .7, "c": .6, "fraction": .25, "max_fraction": .005}
    args[field] = value
    with pytest.raises(ValueError):
        kelly_fraction(**args)


def test_cold_start_never_uses_raw_score_as_probability(model):
    m, clock = model
    prediction = m.predict("Up", .9, 200, clock[0])
    assert prediction["ready"] is False
    assert prediction["p_est"] is None
    assert prediction["p_conservative"] is None
    assert prediction["training"]["markets"] == 0


def test_training_and_prospective_validation_are_separate(model):
    m, clock = model
    for i in range(60):
        assert add(m, clock, i)["p_est"] is None
    clock[0] += 1
    p = m.predict("Up", .9, 200, clock[0])
    assert p["training"]["sufficient"] is True
    assert p["p_est"] == pytest.approx(61/62)
    assert 0 < p["p_conservative"] < p["p_est"]
    assert p["ready"] is False
    assert p["validation"]["markets"] == 0
    for i in range(60,90):
        assert add(m, clock, i)["p_est"] is not None
    clock[0] += 1
    p = m.predict("Up", .9, 200, clock[0])
    assert p["ready"] is True
    assert p["validation"]["markets"] == 30
    assert p["validation"]["brier_est"] < p["validation"]["brier_raw"]
    assert m.get("r0")["prediction"]["p_est"] is None
    assert m.get("r60")["prediction"]["ready"] is False


def test_validation_can_degrade_and_stop_using_probability(model):
    m, clock = model
    for i in range(90):
        add(m, clock, i)
    clock[0] += 1
    assert m.predict("Up", .9, 200, clock[0])["ready"]
    for i in range(90,110):
        add(m, clock, i, won=False)
    clock[0] += 1
    p = m.predict("Up", .9, 200, clock[0])
    assert not p["ready"]
    assert not p["validation"]["passed"]


def test_price_residual_uses_current_quote_and_old_predictions_never_validate_new_rule(model):
    import json
    from polybot2other.kelly_model import LEGACY_VERSION, POLICY_VERSION
    m,clock=model
    for i in range(91):
        add(m,clock,i,won=i%4 != 0)
    with m.conn:
        m.conn.execute("""UPDATE kelly_probability_observations SET prediction_json =
            json_set(prediction_json,'$.policy_version',?)""",(LEGACY_VERSION,))
        old=json.dumps({**POLICY,"version":LEGACY_VERSION},sort_keys=True,ensure_ascii=False,separators=(",",":"))
        m.conn.execute("UPDATE kelly_probability_identity SET policy_json=?",(old,))
    baseline=m.get("r90")
    clock[0]+=1
    other=KellyModel(m.path,clock=lambda:clock[0])
    try:
        low=other.predict("Up",.9,200,clock[0],quote_cost=.45)
        high=other.predict("Up",.9,200,clock[0],quote_cost=.65)
        assert high["price_estimate"]-low["price_estimate"] == pytest.approx(.2)
        assert high["training"]["markets"]==91 and high["price_validation"]["markets"]==0
        assert high["bucket_validation"]["markets"]==31
        assert high["estimator"]=="bucket" and high["p_est"]==low["p_est"] and high["ready"]
        assert high["policy_version"]==POLICY_VERSION and other.get("r90")==baseline
        assert other.conn.execute("SELECT policy_json FROM kelly_probability_identity").fetchone()[0]==old
    finally:
        other.close()


def test_labels_only_become_known_at_actual_receipt_and_strict_cutoff(model):
    m, clock = model
    m.observe("r", "Up", .7, 200, clock[0], clock[0]+200, .6)
    clock[0] += 300
    label = m.resolve("r", "Up", START+201)
    assert label["label_observed_at"] == clock[0]
    assert m.predict("Up", .7, 200, START+250)["training"]["markets"] == 0
    assert m.predict("Up", .7, 200, clock[0])["training"]["markets"] == 0
    clock[0] += 1
    assert m.predict("Up", .7, 200, clock[0])["training"]["markets"] == 1
    assert m.predict("Up", .7, 200, clock[0], exclude_round="r")["training"]["markets"] == 0


def test_first_candidate_snapshot_is_immutable_across_directions(model):
    m, clock = model
    first = m.observe("r", "Up", .7, 200, clock[0], clock[0]+200, .6,
                      provenance={"basis": "source-before-decision"})
    clock[0] += 1
    second = m.observe("r", "Down", .9, 100, clock[0], clock[0]+100, .2)
    assert second == first
    second["prediction"]["p_est"] = 1
    assert m.get("r")["p_est"] is None
    assert m.snapshot()["observations"] == 1
    clock[0] += 500
    assert m.observe("r", "Down", .9, 100, clock[0], START+200, .2) == first


def test_families_sides_score_and_remaining_buckets_are_isolated(model):
    m, clock = model
    add(m, clock, 0, score=.7)
    clock[0] += 1
    assert m.predict("Up", .79, 121, clock[0])["training"]["markets"] == 1
    for side, score, left, family in (("Down",.7,200,"MAIN"),("Up",.8,200,"MAIN"),
                                     ("Up",.7,120,"MAIN"),("Up",.7,200,"FAST")):
        assert m.predict(side,score,left,clock[0],signal_family=family)["training"]["markets"] == 0


def test_market_count_does_not_replace_required_time_span(model):
    m, clock = model
    for i in range(60):
        add(m, clock, i, step=600)
    clock[0] += 1
    p = m.predict("Up", .9, 200, clock[0])
    assert p["training"]["markets"] == 60
    assert p["training"]["blocks"] >= 12
    assert p["p_est"] is None


def test_thirty_day_rolling_window_expires_old_evidence(model):
    m, clock = model
    add(m, clock, 0)
    clock[0] += POLICY["window_seconds"]+1
    assert m.predict("Up", .9, 200, clock[0])["training"]["markets"] == 0


def test_official_labels_are_monotone_and_cannot_precede_end(model):
    m, clock = model
    m.observe("r", "Up", .8, 200, clock[0], clock[0]+200, .6)
    with pytest.raises(ValueError):
        m.resolve("r", "Up", clock[0])
    clock[0] += 201
    for source, outcome in (("binance","Up"),("Gamma:outcomePrices","Unknown")):
        with pytest.raises(ValueError):
            m.resolve("r",outcome,clock[0],source)
    first = m.resolve("r", "Up", clock[0])
    clock[0] += 3
    assert m.resolve("r", "Up", clock[0]) == first
    with pytest.raises(ValueError):
        m.resolve("r", "Down", clock[0])
    with pytest.raises(ValueError):
        m.resolve("missing", "Up", clock[0])


def test_historical_or_future_candidates_cannot_be_forged_as_forward(model):
    m, clock = model
    with pytest.raises(ValueError):
        m.observe("old", "Up", .8, 200, START-1, START+200, .6)
    with pytest.raises(ValueError):
        m.observe("future", "Up", .8, 200, START+1, START+200, .6)
    clock[0] += 500
    with pytest.raises(ValueError):
        m.observe("ended", "Up", .8, 200, START, START+200, .6)


def test_pending_snapshot_and_reopen_do_not_rewrite_predictions(model):
    m, clock = model
    m.observe("r", "Down", .8, 200, clock[0], clock[0]+200, .6)
    assert m.pending_rounds() == []
    clock[0] += 201
    assert m.pending_rounds() == ["r"]
    before = m.get("r")
    changes = m.conn.total_changes
    snapshot = m.snapshot()
    assert m.conn.total_changes == changes
    assert snapshot["observations"] == 1 and snapshot["pending"] == 1
    second = KellyModel(m.path, clock=lambda: clock[0])
    try:
        assert second.get("r") == before
        assert second.snapshot()["last_prediction"] == before["prediction"]
    finally:
        second.close()


def test_foreign_databases_symlinks_hardlinks_and_changed_policy_rejected(tmp_path):
    path = tmp_path/"foreign.sqlite3"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE account(cash REAL)")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        KellyModel(path)
    assert path.read_bytes() == before
    link = tmp_path/"linked.sqlite3"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        KellyModel(link)
    hard = tmp_path/"hard.sqlite3"
    hard.hardlink_to(path)
    with pytest.raises(ValueError):
        KellyModel(hard)
    valid = KellyModel(tmp_path/"valid.sqlite3")
    with valid.conn:
        valid.conn.execute("UPDATE kelly_probability_identity SET policy_json='{}'")
    valid.close()
    with pytest.raises(ValueError):
        KellyModel(tmp_path/"valid.sqlite3")


def test_candidate_validation_and_transaction_rollback(model):
    m, clock = model
    args = dict(round_id="r",side="Up",raw_score=.8,time_left=200,decision_at=START,ends_at=START+200,quote_cost=.6)
    for key, value in (("raw_score",float("nan")),("raw_score",True),("time_left",0),
                       ("quote_cost",1),("side","UP"),("round_id",""),("provenance",{"bad":float("inf")})):
        with pytest.raises(ValueError):
            m.observe(**{**args,key:value})
    assert m.snapshot()["observations"] == 0
    assert not m.conn.in_transaction
