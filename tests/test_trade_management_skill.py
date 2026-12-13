"""Synthetic portfolio and market snapshots, never access the daily workspace."""
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal as D
from unittest.mock import patch

from scripts import source_check

SKILL = source_check.ROOT / ".agents/skills/zhixing-trade-management"
with patch.object(sys, "path", [str(SKILL / "scripts"), *sys.path]):
    import review
    from rules import buy_gate, price_range, recent_buys, screen, valuation


TODAY = date(2025, 5, 30)
FUND = dict(market="FUND", code="000001", currency="CNY", id="i", name="样例")


def event(days, price="100", pid="a", sequence=1, kind="BUY", **extra):
    day = TODAY - timedelta(days=days)
    data = dict(id=f"{pid}-{days}-{sequence}", kind=kind, sequence=sequence, date=str(day),
                portfolio_id=pid, currency="CNY", **extra)
    return dict(event=data, instrument=FUND, facts=dict(unit_price=price))


def holding(price="96", quantity="1"):
    return dict(instrument=FUND, status="持有中" if quantity != "0" else "计划买入",
                quote=dict(price=price, kind="raw", date=str(TODAY)),
                quantity=quantity, value_base=price, weight=".10" if quantity != "0" else "0",
                target_amount="200", target_pct="20", net_invested_base="100")


def history():
    return [{"date": str(TODAY - timedelta(days=i)), "price": "100" if i else "85"}
            for i in range(365, -1, -1)]


def index():
    def metric(rank):
        return dict(date=str(TODAY), current="1",
                    windows={"5": dict(status="available", rank=rank)})
    return dict(id="csi:example", profile=dict(primary_valuation="pe"),
                valuation=dict(pe=metric(".15"), pb=metric(".20"), dividend_yield=metric(".88")))


class GateTests(unittest.TestCase):
    def check_gate(self, events, **kwargs):
        return buy_gate(recent_buys(events, TODAY), holding(**kwargs), TODAY)["blocked"]

    def test_both_boundaries_without_rounding(self):
        self.assertFalse(self.check_gate([event(60)]))
        self.assertTrue(self.check_gate([event(59)], price="10"))
        self.assertTrue(self.check_gate([event(61)], price="96.00000000001"))
        self.assertEqual(len(self.check_gate([event(2)], price="101")), 2)

    def test_other_portfolio_after_sale_and_excluded_transactions(self):
        events = [event(100), event(5, pid="b"), event(2, pid="b", kind="SELL")]
        self.assertTrue(self.check_gate(events, quantity="0"))
        ignored = [event(1, kind="REINVEST"), event(2, cancelled=True), event(-1)]
        self.assertFalse(self.check_gate([event(100)] + ignored))
        other = dict(event(10), instrument=dict(FUND, market="SZ"))
        self.assertFalse(self.check_gate([other], quantity="0"))

    def test_first_purchase_missing_or_incomparable(self):
        self.assertFalse(self.check_gate([], quantity="0"))
        self.assertTrue(self.check_gate([]))
        self.assertTrue(self.check_gate([event(62, price=None)]))
        self.assertTrue(self.check_gate([event(62), event(3, kind="SPLIT")]))
        self.assertTrue(self.check_gate([event(120, kind="OPENING_POSITION")], quantity="0"))
        self.assertTrue(self.check_gate([event(62)], price=None))

    def test_order_and_ties(self):
        local = [event(60, "100", sequence=2), event(60, "92")]
        self.assertFalse(self.check_gate(local))
        tied = local + [event(60, "99", "b")]
        self.assertTrue(self.check_gate(tied))
        self.assertTrue(self.check_gate(list(reversed(tied))))


class ReviewTests(unittest.TestCase):
    def test_window_and_adjusted_fallback(self):
        raw = history()
        prices = price_range(dict(raw=raw, adjusted=raw[:-1]), str(TODAY))
        self.assertEqual(prices["basis"], "raw")
        self.assertEqual(prices["drawdown"], D("-.15"))
        self.assertTrue(prices["new_low"])
        short = price_range(dict(raw=raw[-90:]), str(TODAY))
        self.assertFalse(short["full"])
        self.assertFalse(short["new_low"])

    def test_valuation_and_role_decisions(self):
        v = valuation(index(), TODAY)
        self.assertEqual(v["ranks"]["dividend_yield5"], D(".12"))
        self.assertNotIn("pe10", v["ranks"])
        row = dict(weight=D(".1"), room=100, gate=dict(blocked=[]), valuation=v,
                   range=price_range(dict(raw=history()), str(TODAY)))
        water = dict(score="55", included=6, expected=7)
        self.assertEqual(screen(row, "core", water), "check_buy")
        self.assertEqual(screen(row, "global", water), "watch")
        self.assertEqual(screen(row, "income", water), "check_buy")
        self.assertEqual(screen(row, "core", dict(water, score="72")), "watch")
        self.assertEqual(screen(row, "core", dict(water, included=2)), "watch")
        self.assertEqual(screen(row, "core", dict(water, included=0, expected=0)), "watch")
        self.assertEqual(screen(dict(row, room=0), "core", water), "review_plan")
        row["gate"]["blocked"].append("限制")
        self.assertEqual(screen(row, "core", water), "hold")
        row["range"]["drawdown"] = D("-.01")
        v["ranks"].update(pe5=D(".92"), dividend_yield5=D(".95"))
        self.assertEqual(screen(row, "core", water), "check_sale")
        self.assertEqual(screen(row, "income", water), "check_income")
        self.assertEqual(screen(dict(row, weight=D(0)), "core", water), "hold")

    def test_paging_rejects_drift_and_incomplete_results(self):
        pages = [dict(page=i, page_count=2, total=101, portfolio_id="a", revision=1, items=items)
                 for i, items in enumerate(([event(d) for d in range(100)], [event(100)]), 1)]

        def collect():
            fetch = lambda path: pages[int(path.split("page=")[1].split("&")[0]) - 1]
            return list(review.transactions(fetch, [dict(id="a")], 1))

        self.assertEqual(len(collect()), 101)
        for changes in (dict(revision=2), dict(items=[]), dict(items=[event(1)])):
            pages[1]["revision"] = 1
            pages[1].update(changes)
            with self.assertRaises(ValueError):
                collect()

    def test_read_only_review_excludes_ignored_portfolio_but_checks_its_buys(self):
        portfolios = [dict(name=p, id=p, archived=p == "c") for p in "abc"]
        data = {
            "/api/health": dict(application="portfolio-journal", environment="production"),
            "/api/capabilities": {},
            "/api/bootstrap": dict(today=str(TODAY), portfolios=portfolios, revision=1, instruments=[FUND]),
            "/api/market-waterlevel/facts?method=mcw": dict(
                asof=str(TODAY), research_revision=2, analysis_id="s",
                scores=dict(categories=dict(equity=dict(score=None, included=0, expected=7, members=[])))),
            "/api/research/indices?method=mcw&valuation_group=all&page=1": dict(
                research_revision=2, method="mcw", page=1, page_size=20, total=1, items=[index()]),
            "/api/portfolios/a/dashboard?view=summary": dict(
                portfolio=portfolios[0], date=str(TODAY), total_assets="1000", securities_total="85",
                capital_summary=dict(account_available_cash="80", available_amount="90"),
                incomplete=False, estimated=False, holdings=[holding("85")]),
            "/api/portfolios/a/instruments/i": dict(curves=dict(raw=history())),
        }
        for p, days in zip("abc", (90, 5, 30)):
            data[f"/api/portfolios/{p}/transactions?page=1&page_size=100"] = dict(
                revision=1, page=1, total=1, page_count=1, portfolio_id=p, items=[event(days, pid=p)])
        config = dict(portfolios=dict(a="core", b="ignore"), indices={"FUND:000001": "csi:example"})
        result = review.review(data.__getitem__, config, ["FUND:000001", "CNY", "85", str(TODAY)])
        self.assertEqual(list(result["portfolios"]), ["a"])
        row = result["portfolios"]["a"]["rows"][0]
        self.assertEqual(row["gate"]["days"], 5)
        self.assertEqual(row["room"], D(80))
        self.assertEqual(row["queue"], "hold")
        self.assertTrue(result["candidate"]["gate"]["blocked"])
        with self.assertRaises(ValueError):
            review.review(data.__getitem__, dict(portfolios=dict(a="core")))

    def test_stale_or_incomplete_water(self):
        member = dict(score="32", status="available", date=str(TODAY))
        category = dict(score="32", included=1, expected=1, members=[member])
        water = dict(asof=str(TODAY), scores=dict(categories=dict(equity=category)))
        self.assertEqual(review.equity_evidence(water, TODAY)["score"], "32")
        member["date"] = str(TODAY - timedelta(days=15))
        self.assertIsNone(review.equity_evidence(water, TODAY)["score"])

    def test_blocker_shared_across_plans_and_new_candidate(self):
        def evidence(reasons):
            return dict(key="FUND:000001", gate=dict(blocked=reasons), range={}, valuation=None)
        for reason in ("待核实拆股", "缺少真实买入基准"):
            blocked, plan, candidate = evidence([reason]), evidence([]), evidence([])
            review.evaluate(dict(a=dict(role="core", rows=[blocked]),
                                 b=dict(role="income", rows=[plan])), candidate, {})
            self.assertEqual(plan["gate"]["blocked"], [reason])
            self.assertEqual(candidate["gate"]["blocked"], [reason])

    def test_packaging(self):
        files = source_check.collect()
        for name in ("rules.py", "review.py"):
            self.assertIn(SKILL / "scripts" / name, files)
        self.assertFalse(source_check.allowed(SKILL / "scripts" / "private.json"))
