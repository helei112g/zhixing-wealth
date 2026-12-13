"""Run only in the independent daily workspace. No HTTP client or write commands."""
import argparse
import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from rules import buy_gate, number, observed_day, price_range, recent_buys, screen, security, valuation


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


def mapped_valuation(inst, config, values):
    # The private mapping identifies verified tracking funds, never a stock proxy.
    if inst.get("type") not in {"fund", "etf", "lof"}:
        return None
    index_id = config.get("indices", {}).get(security(inst))
    return values.get(index_id)


def funding_context(dashboard, assets, cash, available):
    if any(value is not None and value <= 0 for value in (cash, available)):
        return "insufficient"
    if (dashboard["incomplete"] or dashboard["estimated"] or assets is None or assets <= 0
            or cash is None or available is None):
        return "verify"
    return "available"


def portfolio_rows(fetch, pid, dashboard, role, config, context):
    today, history, values = context
    summary = dashboard["capital_summary"]
    cash = number(summary["account_available_cash"])
    available = number(summary["available_amount"])
    assets = number(dashboard["total_assets"])
    funding = funding_context(dashboard, assets, cash, available)
    rows = []
    for h in dashboard["holdings"]:
        if h["status"] in {"已清仓", "尚未买入"}:
            continue
        require(h["status"] in {"持有中", "计划买入"}
                or (h["status"] == "待核对" and h.get("unconfirmed_split")), "持仓状态未识别")
        inst = h["instrument"]
        key = security(inst)
        detail = fetch(f"/api/portfolios/{pid}/instruments/{inst['id']}")
        quote = h.get("quote") or {}
        gate = buy_gate(history, h, today)
        if any(t["type"] in {"confirm_split", "verify_split"} for t in detail.get("todos", [])):
            gate["blocked"].append("待核实拆股")

        target = number(h["target_amount"])
        invested = number(h["net_invested_base"])
        gap = target - invested if target is not None and target > 0 and invested is not None else None
        room = 0 if funding == "insufficient" else None
        if funding == "available" and gap is not None:
            room = max(0, min(gap, available, cash))

        curves = detail.get("curves") or {}
        if inst["market"] == "FUND":
            curves = {"raw": curves.get("raw")}
        rows.append(dict(
            key=key, name=inst["name"], status=h["status"], currency=inst["currency"],
            quote=quote.get("price"), date=quote.get("date"), value=h["value_base"],
            weight=number(h["weight"]), target_pct=h["target_pct"], target=target,
            invested=invested, room=room, plan="within_plan" if gap is not None and gap > 0 else "review_plan",
            gate=gate, valuation=mapped_valuation(inst, config, values),
            range=price_range(curves, quote.get("date")),
        ))
    return dict(role=role, assets=assets, cash=cash, available=available, funding=funding,
                holdings=dashboard["securities_total"], rows=rows)


def equity_evidence(water, today):
    categories = (water.get("scores") or {}).get("categories") or {}
    equity = (categories.get("equity") or {}).copy()
    effective = [m for m in equity.get("members") or [] if m.get("score") is not None]
    dates = [observed_day(water.get("asof"))] + [observed_day(m.get("date")) for m in effective]
    score = number(equity.get("score"))
    if (score is None or not 0 <= score <= 100 or len(effective) != equity.get("included")
            or not 0 < len(effective) <= (equity.get("expected") or 0) <= 2 * len(effective)
            or any(m.get("status") != "available" for m in effective)
            or any(not d or not 0 <= (today - d).days <= 14 for d in dates)):
        equity["score"] = None
    return equity


def candidate_row(boot, candidate, role, config, context):
    today, history, values = context
    key, currency, price, day = candidate
    market, code = key.split(":")
    require(market and code and key == key.strip().upper(), "市场和代码须与账本精确匹配")
    known = [i for i in boot["instruments"] if security(i) == key]
    require(not known or (len(known) == 1 and known[0]["currency"] == currency),
            "证券身份或币种未核实")
    inst = known[0] if known else dict(market=market, code=code, currency=currency)

    # The supplied date and price are a cross-check, never a replacement quote.
    quotes = [s.get("latest") for s in boot.get("price_status", [])
              if known and s["instrument_id"] == inst["id"]]
    quote = (quotes[0] or {}) if len(quotes) == 1 else {}
    gate = buy_gate(history, dict(instrument=inst, quote=quote, quantity="0"), today)
    if quote and (day != quote.get("date") or number(price) != number(quote.get("price"))):
        gate["blocked"].append("输入日期或价格与账本最新报价不符")

    return dict(key=key, role=role, gate=gate, status="计划买入", date=quote.get("date"),
                quote=quote.get("price"), currency=currency, range={},
                valuation=mapped_valuation(inst, config, values))


def evaluate(portfolios, candidate):
    # Share security-level checks before applying each role's own valuation criteria.
    restrictions = {}
    for portfolio in portfolios.values():
        for row in portfolio["rows"]:
            restrictions.setdefault(row["key"], set()).update(row["gate"]["blocked"])
    for portfolio in portfolios.values():
        for row in portfolio["rows"]:
            row["gate"]["blocked"] = sorted(restrictions[row["key"]])
            row.update(screen(row, portfolio["role"]))
    if candidate:
        blocked = set(candidate["gate"]["blocked"])
        candidate["gate"]["blocked"] = sorted(blocked | restrictions.get(candidate["key"], set()))
        candidate.update(screen(candidate, candidate["role"]))


def review(fetch, config, candidate=None, candidate_role=None):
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
    result = dict(today=today, revision=revision, research_revision=research, water_asof=water.get("asof"),
                  scores=water.get("scores"), portfolios=output)
    if candidate:
        result["candidate"] = candidate_row(boot, candidate, candidate_role, config, context)
    equity = equity_evidence(water, today)
    result["equity_input"] = equity["score"]
    evaluate(output, result.get("candidate"))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", nargs=4, metavar=("MARKET:CODE", "CURRENCY", "PRICE", "DATE"))
    parser.add_argument("--role", choices=("core", "income", "global"), help="新增标的的目标组合角色")
    args = parser.parse_args()
    path = Path(".agents/zhixing-trade-management.json")
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        result = review(read, settings, args.candidate, args.role)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise SystemExit(f"未完成只读核验，停止生成交易提示。{exc}") from None
    print(json.dumps(result, ensure_ascii=False, default=str))
