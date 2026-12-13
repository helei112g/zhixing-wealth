"""All returns in percent. The drawdown experiment never uses today's holdings."""
from calendar import monthrange
from datetime import date, timedelta
from math import isclose

from snapshots import require

LOT = 2000


def percentage(end, start):
    return 100 * (end / start - 1)


def performance(values):
    peak = values[0]
    worst = 0.
    for x in values:
        peak = max(x, peak)
        worst = min(worst, percentage(x, peak))
    return {"return": percentage(values[-1], values[0]), "mdd": worst, "drawdown": percentage(values[-1], peak)}


def experiment(series, thresholds=(10, 15)):
    """Start flat. Observe close t, buy at most one lot at t+1, hold cash at 0%."""
    require(thresholds and all(0 < t < 100 for t in thresholds)
            and list(thresholds) == sorted(set(thresholds)), "回撤档位应严格递增")
    cash = budget = LOT * len(thresholds)
    units = peak = 0.
    orders, balances = [], []
    pending = False
    for day, nav in series.items():
        if pending:
            cash -= LOT
            units += LOT / nav
            orders.append({"date": str(day), "amount": LOT})
        balances.append(cash + units * nav)
        peak = max(nav, peak)
        pending = False
        if len(orders) < len(thresholds):
            trigger = peak * (1 - thresholds[len(orders)] / 100)
            pending = nav <= trigger or isclose(nav, trigger, rel_tol=1e-12)
    return dict(performance(balances), budget=budget, cash=cash, orders=orders)


def rolling(series, months):
    """Month-end windows, skipping the last incomplete calendar month."""
    last = max(series)
    ends = {}
    for d, value in series.items():
        if d.month == last.month and d.year == last.year and last.day != monthrange(last.year, last.month)[1]:
            continue
        ends[d.year * 12 + d.month] = value
    returns = [percentage(v, ends[k - months]) for k, v in ends.items() if k - months in ends]
    if returns:
        return dict(positive=sum(v > 0 for v in returns), count=len(returns), worst=min(returns))


def stages(series, manager=None):
    end = max(series)
    year = end.year
    result = {}

    def stage(label, start, stop=end, long=False):
        stop = min(end, stop)
        before = [d for d in series if d <= start]
        if not before:
            return
        first = max(before)
        if (start - first).days > 10 or first >= stop:
            return
        sample = {d: x for d, x in series.items() if first <= d <= stop}
        if len(sample) < 2 or (stop - max(sample)).days > 10:
            return
        row = dict(performance(list(sample.values())), start=str(first), end=str(max(sample)))
        if long:
            row["dd_only"] = experiment(sample)
            row["rolling36"] = rolling(sample, 36)
            row["rolling60"] = rolling(sample, 60)
        result[label] = row

    for n in (1, 3, 5, 10):
        start = date(year - n, end.month, min(end.day, monthrange(year - n, end.month)[1]))
        stage(f"{n}Y", start, long=n >= 3)
    for y in range(year - 5, year):
        stage(str(y), date(y - 1, 12, 31), date(y, 12, 31))
    stage("YTD", date(year - 1, 12, 31))
    stage("H1", date(year - 1, 12, 31), date(year, 6, 30))
    stage("Q3", date(year, 6, 30), date(year, 9, 30))
    stage("Q4", date(year, 9, 30))
    if manager:
        require(manager <= end, "经理任职日期晚于估值日")
        stage("team", manager if manager == min(series) else manager - timedelta(days=1))
    return result
