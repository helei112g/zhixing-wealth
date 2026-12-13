"""Deterministic evidence for a read-only review. All fractions are ratios."""
from datetime import date, timedelta
from decimal import Decimal

D = Decimal


def number(value):
    if value is None:
        return None
    result = D(str(value))
    return result if result.is_finite() else None


def security(instrument):
    return instrument["market"] + ":" + instrument["code"]


def recent_buys(rows, today):
    """Sequence is local to one portfolio. Keep same-day ties across portfolios."""
    latest = {}
    changes = {}
    for row in rows:
        e = row["event"]
        if e["kind"] not in {"BUY", "SPLIT", "OPENING_POSITION"}:
            continue
        day = date.fromisoformat(e["date"])
        if day > today or e.get("deleted") or e.get("cancelled"):
            continue
        key = security(row["instrument"])
        if e["kind"] != "BUY":
            changes[key] = max(day, changes.get(key, date.min))
            continue

        local = latest.setdefault(key, {})
        pid = e["portfolio_id"]
        order = (day, e["sequence"], e["id"])
        if pid not in local or order > local[pid][0]:
            local[pid] = (order, number(row["facts"]["unit_price"]), e["currency"])

    result = {}
    for key, local in latest.items():
        day = max(order[0] for order, _, _ in local.values())
        matches = [(price, currency) for order, price, currency in local.values() if order[0] == day]
        result[key] = (day, matches)
    return result, changes


def buy_gate(history, holding, today):
    latest, changes = history
    inst = holding["instrument"]
    key = security(inst)
    quote = holding.get("quote") or {}
    price = number(quote.get("price"))
    quoted = date.fromisoformat(quote["date"]) if quote.get("date") else None
    blockers = []
    if (not quoted or not 0 <= (today - quoted).days <= 7 or not price or price <= 0
            or quote.get("kind") != "raw" or quote.get("manual")):
        blockers.append("报价缺失、过期或口径不符")
    if holding.get("unconfirmed_split"):
        blockers.append("送转待核实")
    gate = {"blocked": blockers}
    if key not in latest:
        if key in changes or (number(holding.get("quantity")) or 0) > 0:
            blockers.append("缺少真实买入基准")
        return gate

    day, matches = latest[key]
    elapsed = (today - day).days
    gate.update(last=day, days=elapsed)
    if elapsed < 60:
        blockers.append("距买入未满60天")
    if (changes.get(key, date.min) >= day or not quoted or quoted < day
            or any(not p or p <= 0 or c != inst["currency"] for p, c in matches)):
        blockers.append("买入价不可比")
    elif price and price > 0:
        # Requiring the drop from the lowest tied price protects every possible last fill.
        base = min(p for p, _ in matches)
        gate.update(base=base, drop=1 - price / base, tied=len(matches))
        if price > base * D("0.96"):
            blockers.append("较上次买入跌幅不足4%")
    return gate


def price_range(curves, end):
    if not end:
        return {}
    end = date.fromisoformat(end)
    start = end - timedelta(days=365)
    partial = {}
    for basis in ("adjusted", "raw"):
        rows = {date.fromisoformat(x["date"]): number(x["price"]) for x in curves.get(basis, [])}
        rows = {d: p for d, p in rows.items() if p and p > 0 and d <= end}
        if end not in rows:
            continue
        days = sorted(d for d in rows if d > start)
        high = max(rows[d] for d in days)
        low = min(rows[d] for d in days)
        full = (min(rows) <= start and len(days) >= 200 and
                all((b - a).days <= 16 for a, b in zip([start] + days, days)))
        stats = dict(basis=basis, start=days[0], end=end, count=len(days), full=full,
                     drawdown=rows[end] / high - 1, above_low=rows[end] / low - 1,
                     new_low=full and all(rows[end] < rows[d] for d in days[:-1]))
        if full:
            return stats
        if len(days) > partial.get("count", 0):
            partial = stats
    return partial


def valuation(item, today):
    metric = item["profile"].get("primary_valuation")
    ranks = {}
    current = {}
    for key, info in item["valuation"].items():
        value = number(info.get("current"))
        if not info.get("date") or value is None or value <= 0:
            continue
        if not 0 <= (today - date.fromisoformat(info["date"])).days <= 7:
            continue
        current[key] = [value, info["date"]]
        for window in ("5", "10"):
            observation = info["windows"].get(window, {})
            rank = number(observation.get("rank"))
            if observation.get("status") == "available" and rank is not None and 0 <= rank <= 1:
                ranks[key + window] = 1 - rank if key == "dividend_yield" else rank
    return dict(index=item["id"], metric=metric, current=current, ranks=ranks)


def screen(row, role, equity):
    """Review queues only. The final decision also needs the strategy and issuer checks."""
    gate, prices, val = row["gate"], row["range"], row["valuation"]
    if not prices.get("full") or not val or not val["metric"]:
        return "hold"
    ranks = val["ranks"]
    primary = "dividend_yield" if role == "income" else val["metric"]
    pos = ranks.get(primary + "5")
    if pos is None or not prices.get("end") or val["current"][primary][1] != str(prices["end"]):
        return "hold"
    dd = prices["drawdown"]
    if row["weight"] and pos >= D(".80") and dd >= D("-.05"):
        return "check_income" if role == "income" else "check_sale"
    if gate["blocked"] or pos > D(".35"):
        return "hold"

    if role == "global" or pos > D(".20"):
        return "watch"
    water = number(equity["score"])
    if (water is None or not 0 <= water < 80 or not 0 < equity["included"] <= equity["expected"]
            or equity["included"] * 2 < equity["expected"]):
        return "watch"
    if water >= 60 and pos > D(".10"):
        return "watch"
    if dd > D("-.08") and prices["above_low"] > D(".05"):
        return "watch"
    secondary = "pe" if primary in {"pb", "dividend_yield"} else "pb"
    if (ranks.get(secondary + "5", D(1)) > D(".50") or ranks.get(primary + "10", 0) > D(".50")
            or val["current"][secondary][1] != str(prices["end"])):
        return "watch"
    if row["room"] is None or row["room"] <= 0:
        return "review_plan"
    return "check_buy"
