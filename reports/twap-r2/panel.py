"""Construct the TWAP dashboard's historical summary from checked replay artifacts."""
import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(path):
    return json.loads(path.read_text())


def build(october):
    windows = [
        ("11/24–26 开发（北京）", HERE/"lead/train.json"),
        ("11/27–28 留出（北京）", HERE/"lead/test.json"),
        ("10/18 全天（UTC）", HERE/"lead/oct18/results.json"),
        ("10/29–31 三个完整日（UTC）", october),
        ("11/28 23:50–11/29 02:50 追加历史（北京）", HERE/"lead/forward/results.json"),
    ]
    rows = []
    for period, path in windows:
        data = load(path)
        candidates = [v for v in data["results"] if v["rule"] == "L1" and not v["control"]]
        assert {v["scenario"] for v in candidates} == {"base", "stress"} and len(candidates) == 2
        for value in candidates:
            row = {k:value[k] for k in ("entries","early_exits","settled","realized","fees","max_realized_drawdown")}
            row.update(period=period,scenario="基础" if value["scenario"] == "base" else "压力")
            rows.append(row)
    return {"strategy_id": "BTC_TWAP_LEAD_R2_PAPER_V1", "rows": rows, "note": (
        "每段独立从 $1,000 开始，每场含费最多 $10。历史秒线按收盘后 0.5 秒或 1.5 秒可见计，前向账户按实际接收时钟判断。"
        "压力情景需等至少 6 秒，最多取一档可见量的 25%。11/27 基础赚 $160.73，次日亏 $13.69。"
        "10 月三个完整日共 864 场，其中 719 场有可核对的开盘价和双边盘口。"
        "追加的三小时历史窗口有 34 场取得双边行情和模型，7 个基础入场意向均未成交。"
    )}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("october_three_days", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    args.output.write_text(json.dumps(build(args.october_three_days),ensure_ascii=False,indent=2)+"\n")
