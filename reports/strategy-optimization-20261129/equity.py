"""Plot settlement-based balances from the historical ledgers."""

from datetime import datetime, timezone
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib import font_manager

HERE = Path(__file__).resolve().parent


def path(rows, timestamp, gain, scale):
    balance = 100.0
    ordered = sorted(rows, key=lambda row: row[timestamp])
    first = datetime.fromtimestamp(ordered[0][timestamp] / scale, timezone.utc)
    dates, balances = [first], [balance]
    for row in ordered:
        dates.append(datetime.fromtimestamp(row[timestamp] / scale, timezone.utc))
        balance += row[gain]
        balances.append(balance)
    return dates, balances


def main():
    font = Path("/System/Library/Fonts/STHeiti Light.ttc")
    if font.exists():
        font_manager.fontManager.addfont(font)
        plt.rcParams["font.family"] = font_manager.FontProperties(fname=font).get_name()
    else:
        plt.rcParams["font.family"] = ["Noto Sans CJK SC", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    validation = json.loads((HERE / "tail/validation.json").read_text())["winter-fine"]
    tail = [validation["base"], validation["stress"]]
    btc = json.loads((HERE / "consensus/confirmed.json").read_text())["continuous"]
    fig, axes = plt.subplots(2, 1, figsize=(10.4, 6.8), layout="constrained")
    for ax, scenarios, key, gain, scale, title, labels in [
        (
            axes[0],
            tail,
            "closed",
            "net",
            1,
            "日度尾部策略  ·  1–5 月与 10–11 月验证",
            ["全部可见穿价量", "25% 可见穿价量"],
        ),
        (
            axes[1],
            btc,
            "settled_us",
            "pnl",
            1_000_000,
            "BTC 高价侧  ·  8 月 16–21 日连续验证",
            ["常规延迟", "延迟及一档滑点"],
        ),
    ]:
        for case, label, color in zip(scenarios, labels, ["#2458a6", "#ac531d"]):
            times, equity = path(case["records"], key, gain, scale)
            assert abs(equity[-1] - (100 + case["net"])) < 0.00002
            ax.step(
                times,
                equity,
                where="post",
                color=color,
                linewidth=1.6,
                label=f"{label}   ${equity[-1]:.2f}",
            )
        ax.axhline(100, color="#68717a", linestyle="--", linewidth=0.8)
        ax.set_title(title, loc="left", fontsize=12)
        ax.set_ylabel("已结算权益（美元）")
        ax.legend(loc="upper left" if ax is axes[0] else "lower left", frameon=False)
        ax.grid(axis="y", color="#d7dde2", linewidth=0.6)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d", tz=timezone.utc))
        ax.spines[["right", "top"]].set_visible(False)
    axes[-1].set_xlabel("按官方结果入账日（UTC）")
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    stop = datetime(2026, 10, 1, tzinfo=timezone.utc)
    axes[0].axvspan(start, stop, color="#677988", alpha=0.08)
    axes[0].text(
        datetime(2026, 8, 1, tzinfo=timezone.utc),
        0.82,
        "开发期，排除",
        transform=axes[0].get_xaxis_transform(),
        ha="center",
        color="#526372",
    )
    fig.savefig(HERE / "equity.png", dpi=165)
    plt.close(fig)


if __name__ == "__main__":
    main()
