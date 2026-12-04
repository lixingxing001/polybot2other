"""Plot both cash-limited historical accounts on one settlement-time axis."""

import csv
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

HERE = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Shanghai")


def main():
    plt.rcParams["font.sans-serif"] = [
        "Hiragino Sans GB",
        "PingFang SC",
        "Noto Sans CJK SC",
        "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False
    start = datetime(2026, 11, 24, 14, 15, 15, 696000, tzinfo=TZ)
    cutoff = datetime(2026, 11, 28, 23, 50, tzinfo=TZ)
    with (HERE / "direction-equity.csv").open() as f:
        rows = list(csv.DictReader(f))
    figure, axis = plt.subplots(figsize=(9.3, 4.1), layout="constrained")
    for account, label, color in [
        ("immediate", "按决策时盘口立即成交", "#007990"),
        ("next_quote", "等下一份独立报价", "#bb4b24"),
    ]:
        selected = [r for r in rows if r["account"] == account]
        dates = (
            [start]
            + [
                datetime.fromisoformat(r["settled_at_utc"]).astimezone(TZ)
                for r in selected
            ]
            + [cutoff]
        )
        balances = [100] + [float(r["settled_balance_usd"]) for r in selected]
        axis.step(
            dates,
            balances + [balances[-1]],
            where="post",
            label=f"{label} · ${balances[-1]:.2f}",
            color=color,
            lw=1.8,
        )
        axis.scatter([cutoff], [balances[-1]], s=23, color=color, zorder=3)
    axis.axhline(100, color="#677887", lw=1, ls="--", alpha=0.65)
    axis.yaxis.set_major_formatter(FuncFormatter(lambda y, _: f"${y:.0f}"))
    axis.xaxis.set_major_locator(mdates.DayLocator(tz=TZ))
    axis.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=TZ))
    axis.set_title("BTC 自主方向 · 两个 $100 模拟账户", loc="left", fontsize=16, pad=14)
    axis.set_ylabel("初始资金加累计已结盈亏")
    axis.set_xlabel("官方结算到账时间（北京）")
    axis.spines[["top", "right"]].set_visible(False)
    axis.grid(axis="y", alpha=0.15)
    axis.legend(loc="upper right", frameon=False)
    figure.savefig(HERE / "direction-equity.png", dpi=170)
    plt.close(figure)


if __name__ == "__main__":
    main()
