"""Run only in the independent daily workspace. No HTTP client or write commands."""
import argparse
import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from rules import buy_gate, number, price_range, recent_buys, screen, security, valuation


def read(path):
    response = subprocess.run(["./zhixing", "read", path], capture_output=True, check=True)
    return json.loads(response.stdout, parse_float=Decimal)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def transactions(fetch, portfolios, revision):
    for portfolio in portfolios:
        pid = portfolio["id"]
        page, seen, count = 1, set(), None
        while True:
            batch = fetch(f"/api/portfolios/{pid}/transactions?page={page}&page_size=100")
            require(batch["revision"] == revision and batch["portfolio_id"] == pid
                    and batch["page"] == page, "流水版本、作用域或页码已变化")
            if count is None:
                count = batch["total"]
            require(count == batch["total"] and batch["page_count"] == max(1, (count + 99) // 100),
                    "流水页数不一致")
            for row in batch["items"]:
                event = row["event"]
                require(event["portfolio_id"] == pid and event["id"] not in seen,
                        "流水作用域错误或跨页重复")
                seen.add(event["id"])
                yield row
            if page == batch["page_count"]:
                require(len(seen) == count, "流水不完整")
                break
            page += 1


def indices(fetch, revision, today):
    result = {}
    page = 1
    while True:
        data = fetch(f"/api/research/indices?method=mcw&valuation_group=all&page={page}")
        require(data["research_revision"] == revision and data["method"] == "mcw"
                and data["page"] == page, "估值快照已变化")
        for item in data["items"]:
            result[item["id"]] = valuation(item, today)
        if page * data["page_size"] >= data["total"]:
            require(len(result) == data["total"], "指数覆盖不完整")
            return result
        page += 1


def portfolio_rows(fetch, pid, dashboard, role, config, context):
    today, history, values = context
    summary = dashboard["capital_summary"]
    cash = number(summary["account_available_cash"])
    available = number(summary["available_amount"])
    assets = number(dashboard["total_assets"])
    rows = []
    for h in dashboard["holdings"]:
        if h["status"] == "已清仓":
            continue
        require(h["status"] in {"持有中", "计划买入"}, "持仓状态未识别")
        inst = h["instrument"]
        key = security(inst)
        detail = fetch(f"/api/portfolios/{pid}/instruments/{inst['id']}")
        quote = h.get("quote") or {}
        gate = buy_gate(history, h, today)
        if any(t["type"] in {"confirm_split", "verify_split"} for t in detail.get("todos", [])):
            gate["blocked"].append("待核实拆股")
        if dashboard["incomplete"] or dashboard["estimated"] or not assets:
            gate["blocked"].append("组合数据不完整或暂估")
        target = number(h["target_amount"])
        invested = number(h["net_invested_base"])
        room = None
        if None not in (target, invested, available, cash) and target > 0:
            room = max(0, min(target - invested, available, cash))
        index_id = config.get("indices", {}).get(key)
        row = dict(key=key, name=inst["name"], status=h["status"], currency=inst["currency"],
                   quote=quote.get("price"), date=quote.get("date"), value=h["value_base"],
                   weight=number(h["weight"]), target_pct=h["target_pct"], target=target,
                   invested=invested, room=room, gate=gate, valuation=values.get(index_id),
                   range=price_range(detail["curves"], quote.get("date")))
        rows.append(row)
    return dict(role=role, assets=assets, cash=cash, available=available,
                holdings=dashboard["securities_total"], rows=rows)


def equity_evidence(water, today):
    equity = water["scores"]["categories"]["equity"].copy()
    effective = [m for m in equity["members"] if m["score"] is not None]
    dates = [water["asof"]] + [m["date"] for m in effective]
    if (len(effective) != equity["included"] or any(m["status"] != "available" for m in effective)
            or any(not d or not 0 <= (today - date.fromisoformat(d)).days <= 14 for d in dates)):
        equity["score"] = None
    return equity


def evaluate(portfolios, candidate, equity):
    # A candidate or a second portfolio must not bypass another row's safety check.
    restrictions = {}
    for portfolio in portfolios.values():
        for row in portfolio["rows"]:
            restrictions.setdefault(row["key"], set()).update(row["gate"]["blocked"])
    for portfolio in portfolios.values():
        for row in portfolio["rows"]:
            row["gate"]["blocked"] = sorted(restrictions[row["key"]])
            row["queue"] = screen(row, portfolio["role"], equity)
    if candidate:
        blocked = set(candidate["gate"]["blocked"])
        candidate["gate"]["blocked"] = sorted(blocked | restrictions.get(candidate["key"], set()))


def review(fetch, config, candidate=None):
    health = fetch("/api/health")
    require(health["application"] == "portfolio-journal" and health["environment"] == "production",
            "非日常正式客户端")
    fetch("/api/capabilities")
    boot = fetch("/api/bootstrap")
    today = date.fromisoformat(boot["today"])
    revision = boot["revision"]
    portfolios = boot["portfolios"]
    roles = config["portfolios"]
    active = [p for p in portfolios if not p["archived"]]
    names = [p["name"] for p in active]
    require(len(set(names)) == len(names) and set(names) == set(roles)
            and all(r in {"core", "global", "income", "ignore"} for r in roles.values()),
            "请核对本地策略映射与活跃组合名称，不能猜测角色")
    history = recent_buys(transactions(fetch, portfolios, revision), today)
    water = fetch("/api/market-waterlevel/facts?method=mcw")
    research = water["research_revision"]
    values = indices(fetch, research, today)
    scores = water["scores"]
    context = today, history, values
    output = {}
    for portfolio in active:
        name, pid = portfolio["name"], portfolio["id"]
        role = roles[name]
        if role == "ignore":
            continue
        dashboard = fetch(f"/api/portfolios/{pid}/dashboard?view=summary")
        require(dashboard["portfolio"]["id"] == pid and dashboard["date"] == boot["today"],
                "持仓日期或组合不一致")
        output[name] = portfolio_rows(fetch, pid, dashboard, role, config, context)

    end = fetch("/api/bootstrap")
    check = fetch("/api/market-waterlevel/facts?method=mcw")
    require(end["revision"] == revision and end["today"] == boot["today"]
            and check["research_revision"] == research and check["analysis_id"] == water["analysis_id"],
            "读取期间账本或研究已变化，请重新读取")
    result = dict(today=today, revision=revision, research_revision=research, water_asof=water["asof"],
                  scores=scores, portfolios=output)
    if candidate:
        key, currency, price, day = candidate
        market, code = key.split(":")
        require(market and code and key == key.strip().upper(), "市场和代码须与账本精确匹配")
        known = [i for i in boot["instruments"] if security(i) == key]
        require(not known or (len(known) == 1 and known[0]["currency"] == currency),
                "证券身份或币种未核实")
        instrument = dict(market=market, code=code, currency=currency)
        candidate_quote = dict(price=price, date=day, kind="raw")
        gate = buy_gate(history, dict(instrument=instrument, quote=candidate_quote), today)
        result["candidate"] = dict(key=key, gate=gate)
    equity = equity_evidence(water, today)
    result["equity_input"] = equity["score"]
    evaluate(output, result.get("candidate"), equity)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", nargs=4, metavar=("MARKET:CODE", "CURRENCY", "PRICE", "DATE"))
    args = parser.parse_args()
    path = Path(".agents/zhixing-trade-management.json")
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        result = review(read, settings, args.candidate)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise SystemExit(f"未完成只读核验，停止生成交易提示。{exc}") from None
    print(json.dumps(result, ensure_ascii=False, default=str))
