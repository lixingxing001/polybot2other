"""Regenerate the read-only research section in the existing EdgePulse dashboard."""

import argparse
from html import escape
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
INDEX = HERE.parents[1]/"src/polybot2other/static/index.html"
BEGIN, END = "<!-- btc-band-report-begin -->", "<!-- btc-band-report-end -->"
POST = "https://x.com/imnotmiller_eth/status/2127318767122190337"
PROFILE = "https://polymarket.com/@g-penis-monster"


def signed(value):
    css, sign = ("loss","−") if value < 0 else ("gain","+")
    return f'<span class="{css}">{sign}${abs(value):,.2f}</span>'


def table(label, columns, rows):
    head = "".join(f'<th scope="col">{escape(h)}</th>' for h in columns)
    body = "\n".join("<tr>"+"".join(f"<td>{c}</td>" for c in row)+"</tr>" for row in rows)
    return f'<div class="table-wrap" role="region" tabindex="0" aria-label="{label}"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def section():
    october = json.loads((HERE/"results.json").read_bytes())
    november = json.loads((HERE/"november-results.json").read_bytes())
    wallet = json.loads((HERE/"wallet-day.json").read_bytes())
    profile = json.loads((HERE/"wallet-profile.json").read_bytes())
    cases = []
    for label,r in (("10 月 · 吃单，1 秒",october["scenarios"][0]),
                    ("10 月 · 吃单，3 秒",october["scenarios"][1]),
                    ("10 月 · 挂单，1 秒",october["scenarios"][2]),
                    ("11 月 · 吃单，1 秒",november["scenarios"][0])):
        v = r["overall"]
        cases.append((label, f'{v["wins"]} / {v["fills"]:,}',f'${r["ending_cash"]:,.2f}',
                      signed(v["net"]), f'${v["settled_drawdown"]:,.2f}'))
    summary = table("各成交假设下的组合结果", ["期间与执行方式","赢单 / 成交","期末现金","扣费净盈亏","已结算最大回撤"],cases)
    legs = []
    for k,name in (("5m/tail","5 分钟 · 1–2¢"),("5m/regular","5 分钟 · 33–43¢"),
                   ("15m/tail","15 分钟 · 1–2¢"),("15m/regular","15 分钟 · 33–43¢")):
        first, second = october["standalone"][k],november["standalone"].get(k)
        legs.append((name,f'{first["wins"]} / {first["fills"]}',signed(first["net"]),
                     f'{second["wins"]} / {second["fills"]}' if second else '无此周期数据',
                     signed(second["net"]) if second else '—'))
    compare = table("独立资金逐价区测试", ["周期与买价","10 月赢单 / 成交","10 月净盈亏","11 月赢单 / 成交","11 月净盈亏"],legs)
    base = october["scenarios"][0]["per_leg"]["tail"]
    return f'''<section id="bands-page" class="app-page is-hidden" data-page="bands" aria-labelledby="nav-bands" aria-hidden="true">
        <section class="panel">
          <div class="panel-head"><h2>BTC 双价区 · 历史回测</h2></div>
          <p>首次出现 1–2¢ 卖价时尝试买入 $50，首次出现 33–43¢ 卖价时尝试买入 $650，每场每档一次，持有至官方结算。模拟本金 $10,000。</p>
          <p>10 月组合的低价档成交 {base["fills"]} 笔，赢 {base["wins"]} 笔，扣费净盈亏 {signed(base["net"])}。</p>
          {summary}
          <p class="bands-note">10 月 29 至 31 日回放 5 和 15 分钟市场，11 月 25 至 27 日复测 5 分钟市场，日期均为 UTC。各行独立起算。最大回撤从期间已结算资金的最高点起算。</p>
          <details><summary>查看成交假设</summary>
            <p class="bands-note">吃单在延迟后读取一份新盘口，限价取信号时的卖一，数量受可见卖一深度和现金限制。挂单等实际卖量穿过限价才分配其中 25%，最多等待 30 秒，返佣按零计。两种方式都按当期合约费率计算。</p>
            <p class="bands-note">10 月有 1,136 场取得新鲜盘口。11 月有 862 场，每 5 秒最多采一组报价，归档截至收盘前 10 秒。<a href="https://archive.pendulumflow.com/formats/v3.1" target="_blank" rel="noopener noreferrer">10 月盘口来源</a></p>
          </details>
        </section>
        <section class="panel">
          <div class="panel-head"><h2>单独测试每个价区</h2></div>
          <p class="bands-note">每行独立使用 $10,000，吃单延迟 1 秒。</p>
          {compare}
        </section>
        <section class="panel">
          <div class="panel-head"><h2>原钱包实际交易</h2></div>
          <p>11 月 30 日 15:00（北京），钱包公开收益曲线为 +${profile["profile_curve"][0]["pnl_usd"]:,.2f}。这个数字涵盖整个钱包，公开记录无法拆出两档买价各自贡献的利润。</p>
          <p>11 月 29 日（UTC）的 {wallet["all_fills"]:,} 笔公开成交中有 {wallet["maker_fills"]:,} 笔挂单成交。钱包买过 {wallet["btc_markets_bought"]} 个 BTC 五分钟或十五分钟市场，其中 {wallet["btc_markets_bought_both"]} 个两边都买过。帖子未披露选场、双边持仓和撤单规则。</p>
          <p class="bands-note"><a href="{POST}" target="_blank" rel="noopener noreferrer">原帖与视频</a> · <a href="{PROFILE}" target="_blank" rel="noopener noreferrer">Polymarket 账户</a></p>
        </section>
      </section>'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index",type=Path,default=INDEX)
    parser.add_argument("--check",action="store_true")
    args=parser.parse_args()
    original=args.index.read_text()
    if original.count(BEGIN)!=1 or original.count(END)!=1:
        raise ValueError("Dashboard report markers missing or ambiguous")
    before, rest = original.split(BEGIN)
    _, after = rest.split(END)
    updated=before+BEGIN+"\n      "+section()+"\n      "+END+after
    if args.check:
        if original != updated:
            raise SystemExit("Dashboard output differs from the current replay")
    else:
        args.index.write_text(updated)


if __name__ == "__main__":
    main()
