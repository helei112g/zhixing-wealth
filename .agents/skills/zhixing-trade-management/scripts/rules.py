"""Deterministic evidence for a read-only review. All fractions are ratios."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

D = Decimal
BASIS_CHANGES = {"SPLIT", "OPENING_POSITION", "ADJUSTMENT"}
UNIT_CHANGES = {"REINVEST", "SELL", "REDEEM_PENDING"}


def number(value):
    if value is None:
        return None
    try:
        result = D(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def observed_day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def security(instrument):
    return instrument["market"] + ":" + instrument["code"]


def recent_buys(rows, today):
    """Sequence is local to one portfolio. Keep same-day ties across portfolios."""
    latest = {}
    changes = {}
    non_buy_units = {}
    for row in rows:
        e = row["event"]
        kind = e["kind"]
        if kind != "BUY" and kind not in BASIS_CHANGES and kind not in UNIT_CHANGES:
            continue
        day = date.fromisoformat(e["date"])
        if day > today or e.get("deleted") or e.get("cancelled"):
            continue
        key = security(row["instrument"])
        pid = e["portfolio_id"]
        if kind in BASIS_CHANGES:
            # The ledger applies splits and openings before trades on the same day.
            # Manual adjustments have no such ordering across portfolios.
            change = (day, kind == "ADJUSTMENT")
            changes[key] = max(change, changes.get(key, change))
            continue

        # These movements only verify empty holdings in the absence of a BUY or basis change.
        if kind in UNIT_CHANGES:
            effective = observed_day(e.get("reinvest_date")) if kind == "REINVEST" else day
            if effective and effective > today:
                continue
            qty = number(e.get("reinvest_quantity" if kind == "REINVEST" else "quantity"))
            balance = non_buy_units.get((key, pid), D(0))
            if effective is None or qty is None or qty <= 0 or balance is None:
                non_buy_units[key, pid] = None
            else:
                non_buy_units[key, pid] = balance + qty if kind == "REINVEST" else balance - qty
            continue

        local = latest.setdefault(key, {})
        order = (day, e["sequence"], e["id"])
        if pid not in local or order > local[pid][0]:
            local[pid] = (order, number((row.get("facts") or {}).get("unit_price")), e["currency"])

    result = {}
    for key, local in latest.items():
        day = max(order[0] for order, _, _ in local.values())
        matches = [(price, currency) for order, price, currency in local.values() if order[0] == day]
        result[key] = (day, matches)
    unconfirmed_empty = {key for (key, _), units in non_buy_units.items() if units != 0}
    return result, changes, unconfirmed_empty


def buy_gate(history, holding, today):
    latest, changes, unconfirmed_empty = history
    inst = holding["instrument"]
    key = security(inst)
    quote = holding.get("quote") or {}
    price = number(quote.get("price"))
    quoted = observed_day(quote.get("date"))
    blockers = []
    if (not quoted or not 0 <= (today - quoted).days <= 7 or not price or price <= 0
            or quote.get("kind") != "raw" or quote.get("manual") or quote.get("fallback")
            or quote.get("currency", inst["currency"]) != inst["currency"]):
        blockers.append("报价缺失、过期或口径不符")
    if holding.get("unconfirmed_split"):
        blockers.append("送转待核实")
    gate = {"blocked": blockers, "first": False}
    if key not in latest:
        if key in changes or key in unconfirmed_empty or number(holding.get("quantity")) != 0:
            blockers.append("缺少真实买入基准")
        else:
            gate["first"] = True
        return gate

    day, matches = latest[key]
    elapsed = (today - day).days
    gate.update(last=day, days=elapsed)
    if elapsed < 60:
        blockers.append("距买入未满60天")
    changed_on, manual = changes.get(key, (date.min, False))
    if (changed_on > day or (manual and changed_on == day) or not quoted or quoted < day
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
    end = observed_day(end)
    if not end:
        return {}
    start = end - timedelta(days=365)
    partial = {}
    for basis in ("adjusted", "raw"):
        rows = {observed_day(x.get("date")): number(x.get("price")) for x in curves.get(basis) or []}
        rows = {d: p for d, p in rows.items() if d and p and p > 0 and d <= end}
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
    metric = (item.get("profile") or {}).get("primary_valuation")
    ranks = {}
    current = {}
    sources = {}
    for key, info in (item.get("valuation") or {}).items():
        if not info or info.get("frequency") != "daily" or not info.get("source"):
            continue
        value = number(info.get("current"))
        day = observed_day(info.get("date"))
        if value is None or value <= 0 or not day or not 0 <= (today - day).days <= 7:
            continue
        current[key] = [value, info["date"]]
        sources[key] = info["source"]
        windows = info.get("windows") or {}
        for window in ("5", "10"):
            if window not in windows:
                continue
            observation = windows.get(window) or {}
            status = observation.get("status")
            if status == "insufficient_history" and observation.get("rank") is None:
                continue
            rank = number(observation.get("rank"))
            if status != "available" or rank is None or not 0 <= rank <= 1:
                # A failed or inconsistent window is not an absent window.
                ranks[key + window] = None
            else:
                ranks[key + window] = 1 - rank if key == "dividend_yield" else rank
    return dict(index=item["id"], metric=metric, current=current, ranks=ranks, sources=sources)


def valuation_check(val, role, quote_date):
    """Compare the mapped index to the quote day, independently of price history."""
    if role not in {"core", "global", "income"}:
        return dict(reason="目标组合角色待核实")
    if not val or val["metric"] not in {"pe", "pb", "ps", "dividend_yield"}:
        return dict(reason="缺少可核实的指数估值或主指标")

    primary = "dividend_yield" if role == "income" else val["metric"]
    secondary = "pe" if primary in {"pb", "dividend_yield"} else "pb"
    ranks = val["ranks"]
    result = dict(primary=primary, secondary=secondary)
    position = ranks.get(primary + "5")
    if position is None or val["current"][primary][1] != quote_date:
        return dict(result, reason="主指标五年位置缺失、过期或与报价不同日")

    result["position"] = position
    if position > D(".20"):
        return dict(result, reason="主指标五年位置高于20%")
    auxiliary = ranks.get(secondary + "5")
    if auxiliary is None or val["current"][secondary][1] != quote_date:
        return dict(result, reason="辅助指标五年位置缺失、过期或与报价不同日")
    if auxiliary > D(".50"):
        return dict(result, reason="辅助指标五年位置高于50%")
    long_key = primary + "10"
    if long_key in ranks:
        if ranks[long_key] is None:
            return dict(result, reason="主指标十年位置异常")
        if ranks[long_key] > D(".50"):
            return dict(result, reason="主指标十年位置高于50%")
    return dict(result, reason=None)


def screen(row, role):
    """Return a role-specific buy gate and a review queue, never a trade order."""
    check = valuation_check(row["valuation"], role, row["date"])
    history = row["gate"]
    blocked = list(history["blocked"])
    if check["reason"]:
        blocked.append(check["reason"])
    gate = dict(history, blocked=blocked, eligible=not blocked, valuation=check)

    position = check.get("position")
    prices = row["range"]
    queue = "hold"
    if (row["status"] == "持有中" and position is not None and position >= D(".80")
            and prices.get("full") and prices["drawdown"] >= D("-.05")):
        queue = "check_income" if role == "income" else "check_sale"
    elif gate["eligible"]:
        queue = "check_buy"
    elif not history["blocked"] and position is not None and position <= D(".35"):
        queue = "watch"
    return dict(gate=gate, queue=queue)
