"""Same-round sequential BTC Up/Down taker buys. Fixed before examining the results.

From the opening of each five-minute contract, buy whichever outcome first offers
tradable shares strictly below 50 cents. Choose the cheaper side if both qualify
on the same one-second observation, breaking an exact tie toward Up. After its
fill is acknowledged, watch only the other side until expiry. Hold all shares
through official settlement. A quote or a last trade alone cannot create a fill.

Each buy is share-denominated, marketable up to the highest valid tick below
50 cents and fill-or-kill. After a confirmed rejection, allow another attempt
on a later fresh quote. Only one request can be outstanding; allow a second
one-way latency for its acknowledgement. Reprice on an updated received book
at the arrival second. An unobservable arrival stops that round: retain all
known fills and bound the unsettled order from zero fill to its full limit.

Use 19 shares on each side: even two 50-cent fills at a 0.05 fee coefficient
would cost at most $19.475, including fees. Require each order's venue minimum.
Reserve a basket's budget from a real simulated cash balance; cash earned at
resolution becomes spendable only on the recorded settlement receipt.

The first-tick comparison restricts the first-leg signal to its first fresh
two-sided observation after the open. The fee-aware comparison requires the
actual cost of the first leg plus the second-leg order limit including fees to
remain below $1 per pair. All comparison knobs are fixed, with no fitted model.
"""
from datetime import datetime, timezone

START_USD = 1000
BASKET_USD = 20
SHARES = 19
MAX_BOOK_AGE_MS = 3000
SCENARIOS = {"base": (1, .5), "stress": (3, .25)}
POLICIES = ("original", "opening_quote", "after_fees")
WINDOWS = (
    ("october", "2026-10-29T00:00:00", "2026-11-01T00:00:00"),
    ("november", "2026-11-25T00:00:00", "2026-11-30T12:00:00"),
    ("last_four_hours", "2026-11-30T12:00:00", "2026-11-30T16:00:00"),
)


def hours():
    for name, start, end in WINDOWS:
        first, stop = [int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())
                       for s in (start, end)]
        for stamp in range(first, stop, 3600):
            yield name, stamp
