"""Re-evaluate the deployed MAIN-R1 selector from locked regimes and timestamped shadow outcomes."""

from collections import Counter
import gzip
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

from polybot2other.main_r1_selector import MainR1Selector, CANDIDATES

HERE = Path(__file__).parent


def main():
    with gzip.open(HERE / "main-input.json.gz", "rt") as f:
        snapshot = json.load(f)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    store = SimpleNamespace(conn=conn, _lock=threading.RLock())
    selector = MainR1Selector(
        store, history_reader=lambda *_: (), config=snapshot["config"]
    )
    # _training enforces available_at < decision_at, ends_at < decision_at, closed
    # time blocks, regime, distinct market and the original lookback on every call.
    for available, row in snapshot["cohorts"]:
        conn.execute(
            "insert into main_r1_selector_cohorts values(?,?,?,?,?,?,?,?,?)",
            (
                row["round_id"],
                row["started_at"],
                row["ends_at"],
                row["regime"],
                row["feature_time"],
                available,
                selector.config_hash,
                "",
                json.dumps(row),
            ),
        )
    state = json.loads(
        conn.execute("select state_json from main_r1_selector_meta").fetchone()[0]
    )
    reasons, mismatches, selected = Counter(), [], 0
    for slug, start, at, regime, recorded, recorded_reason in snapshot["decisions"]:
        if regime is None:
            candidate, reason = None, "features_unavailable"
            selector._clear_pending(state)
        else:
            training = selector._training(regime, at, slug)
            scores, rewards, blocks = selector._scores(training)
            candidate, reason = selector._select_regime(
                state, scores, rewards, blocks, regime, start
            )
        selected += candidate is not None
        reasons[reason] += 1
        if (candidate, reason) != (recorded, recorded_reason):
            mismatches.append(slug)
    comparison = {}
    for arm in CANDIDATES:
        observations = [item["arms"][arm] for _, item in snapshot["cohorts"]]
        entered = [r for r in observations if r["status"] == "SETTLED"]
        comparison[arm] = dict(
            settled=len(entered), net_usd=round(sum(r["pnl"] for r in entered), 4)
        )
    result = dict(
        campaign=snapshot["campaign"],
        cutoff=snapshot["cutoff"],
        locked_markets=len(snapshot["decisions"]),
        complete_common_cohorts=len(snapshot["cohorts"]),
        selected=selected,
        actual_orders=snapshot["paper_orders"],
        reproduced_reason_counts=reasons,
        source_decision_mismatches=mismatches,
        four_arm_results_on_common_cohorts=comparison,
    )
    (HERE / "main-results.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
