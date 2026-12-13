"""Run locally with Python 3.10+. Outputs only JSON or a report length check."""
import argparse
import json
from datetime import date, datetime
from itertools import combinations
from pathlib import Path
from statistics import median

from history import LOT, stages
from snapshots import market, nav_series, quarter, require

METRICS = ("price", "premium", "bp", "ytm")


def market_summary(rows):
    require(rows, "市场样本为空")
    result = {"count": len(rows)}
    for key in METRICS:
        values = [r[key] for r in rows if r[key] is not None]
        result[key] = {"n": len(values), "median": median(values) if values else None}
        if key == "ytm":
            result["nonnegative"] = sum(x >= 0 for x in values)
    return result


def weighted(rows, key):
    if not rows:
        return None
    half = sum(r["value"] for r in rows) / 2
    running = 0.
    for row in sorted(rows, key=lambda r: r[key]):
        running += row["value"]
        if running >= half:
            return row[key]


def sleeve(rows, book):
    total = sum(r["value"] for r in rows)
    return {
        "n": len(rows), "nav_pct": 100 * total / book["nav"], "cb_pct": 100 * total / book["cb_total"],
        **{key: weighted(rows, key) for key in METRICS},
    }


def usable(row, calls):
    return row["code"] not in calls and (row["months"] or 0) > 6


def look_through(book, quotes, calls):
    positions = book["holdings"]
    matched, unmatched = [], []
    for code, holding in positions.items():
        quote = quotes.get(code)
        if not quote or any(quote[k] is None for k in (*METRICS, "months", "floor")):
            unmatched.append(code)
            continue
        require(holding["name"] in quote["name"], f"转债名称不符 {code}")
        matched.append({**quote, **holding})
    eligible = [r for r in matched if usable(r, calls)]
    clean = [r for r in eligible if r["ytm"] <= 5]
    risky = [r for r in eligible if r["ytm"] > 5]
    largest = sorted(positions.values(), key=lambda r: r["value"], reverse=True)[:4]
    return {
        **book, "unmatched": unmatched, "matched": sleeve(matched, book),
        "eligible": sleeve(eligible, book), "excluding_high_yield": sleeve(clean, book),
        "high_yield_names": [r["name"] for r in risky],
        "high_yield_nav": 100 * sum(r["value"] for r in risky) / book["nav"],
        "top4_nav": 100 * sum(r["value"] for r in largest) / book["nav"],
        "details": matched,
    }


def screen(summary, fund, asof, reviewed):
    """Illustrative conservative gates. Passing only opens manual review."""
    reasons = []
    if not reviewed:
        reasons.append("申赎、信用或团队待核")
    if (asof - date.fromisoformat(fund["period"])).days > 125:
        reasons.append("季报过旧")
    if fund["matched"]["cb_pct"] < 70 or fund["eligible"]["nav_pct"] < 50:
        reasons.append("覆盖不足")
    if fund["stock_pct"] > 10 or fund["top4_nav"] > 40:
        reasons.append("股票或集中度偏高")
    if fund["high_yield_nav"] > 5:
        reasons.append("高收益率暴露待查")
    balanced = summary["balanced"]
    bp = summary["listed"]["bp"]
    if balanced is None or balanced["premium"]["n"] < 20 or bp["n"] < .9 * summary["listed"]["count"]:
        reasons.append("市场数据不足")
    elif balanced["premium"]["median"] > 30 or bp["median"] > 15:
        reasons.append("市场未达首份条件")
    clean = fund["excluding_high_yield"]
    if clean["nav_pct"] < 40 or clean["bp"] > 5 or clean["ytm"] < -1:
        reasons.append("剔除高收益率券后保护不足")
    if reasons:
        return {"stage": 0, "reasons": reasons}
    deeper = (balanced["premium"]["median"] <= 25 and bp["median"] <= 10
              and clean["bp"] <= 3 and clean["ytm"] >= 0)
    return {"stage": 2 if deeper else 1, "reasons": []}


def allocation(stage, cap_lots, held_lots, remaining, cooldown_ok):
    """One fund per call. 'remaining' is the unused shared budget in yuan."""
    require(all(type(n) is int and n >= 0 for n in (stage, cap_lots, held_lots, remaining)),
            "份数和预算须为非负整数")
    require(stage <= 2, "无效阶段")
    target = min(stage, cap_lots)
    return LOT if held_lots < target and remaining >= LOT and cooldown_ok is True else 0


def analyze(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    asof = date.fromisoformat(config["asof"])

    def read(key):
        return (path.parent / key).read_text(encoding="utf-8")

    quotes = market(read(config["market"]), asof)
    skipped, calls = set(config["exclude"]), set(config["calls"])
    require((skipped | calls) <= quotes.keys(), "排除清单中存在未知代码")
    listed = {k: v for k, v in quotes.items() if k not in skipped and (v["price"] or 0) > 0}
    balanced = [r for r in listed.values() if usable(r, calls) and 90 <= (r["cv"] or 0) <= 110]
    summary = {"raw_n": len(quotes), "listed": market_summary(list(listed.values())),
               "balanced": market_summary(balanced) if balanced else None}
    result = {"asof": str(asof), "market": summary, "funds": {}, "overlap": {}}
    if config.get("index"):
        rows = json.loads(read(config["index"]))["data"]
        require(rows and all(r["indexCode"] == "000832" and r["close"] > 0 for r in rows), "指数不符")
        index = {datetime.strptime(r["tradeDate"], "%Y%m%d").date(): r["close"] for r in rows}
        require(len(index) == len(rows) and max(index) == asof, "指数日期异常")
        result["000832"] = stages(dict(sorted(index.items())))
    for item in config.get("funds", []):
        code = item["code"]
        require(code not in result["funds"], "同一份额重复")
        book = quarter(read(item["quarter"]), item.get("main", code), asof)
        name, history = nav_series(read(item["nav"]), code, asof)
        fund = look_through(book, listed, calls)
        fund["name"] = name
        fund["stages"] = stages(history, date.fromisoformat(item["team"]) if item.get("team") else None)
        fund["screen"] = screen(summary, fund, asof, item.get("reviewed") is True)
        result["funds"][code] = fund
    for (a, x), (b, y) in combinations(result["funds"].items(), 2):
        if x["period"] != y["period"]:
            continue
        common = x["holdings"].keys() & y["holdings"].keys()
        weight = sum(min(f["holdings"][k]["value"] / f["nav"] for f in (x, y)) for k in sorted(common))
        result["overlap"][a + "/" + b] = {"common_codes": sorted(common), "nav_pct": 100 * weight}
    if "plan" in config:
        plan = config["plan"]
        fund = result["funds"][plan["code"]]
        amount = allocation(fund["screen"]["stage"], plan["cap_lots"], plan["held_lots"],
                            plan["remaining"], plan["cooldown_ok"])
        result["plan"] = {"code": plan["code"], "amount": amount, "lot": LOT}
    return result


def check_report(text, count):
    limit = 2000 if count > 1 else 1200
    require(text.strip() and len(text) <= limit, f"简报为空或超长 {len(text)}/{limit}")
    return {"characters": len(text), "limit": limit}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--check-report", type=Path)
    args = parser.parse_args()
    result = analyze(args.manifest)
    if args.check_report:
        result = check_report(args.check_report.read_text(encoding="utf-8"), len(result["funds"]))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
