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
FUND = dict(market="FUND", code="000001", currency="CNY", type="fund", id="i", name="样例")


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
        return dict(date=str(TODAY), current="1", source="synthetic", frequency="daily",
                    windows={"5": dict(status="available", rank=rank)})
    return dict(id="csi:example", profile=dict(primary_valuation="pe"),
                valuation=dict(pe=metric(".15"), pb=metric(".20"), dividend_yield=metric(".88")))


def decide(item, role="core", **changes):
    row = dict(status="持有中", date=str(TODAY), range={}, gate=dict(blocked=[]),
               valuation=valuation(item, TODAY))
    row.update(changes)
    return screen(row, role)


class GateTests(unittest.TestCase):
    def check_gate(self, events, **kwargs):
        return buy_gate(recent_buys(events, TODAY), holding(**kwargs), TODAY)["blocked"]

    def test_both_boundaries_without_rounding(self):
        self.assertFalse(self.check_gate([event(60)]))
        self.assertTrue(self.check_gate([event(59)], price="10"))
        self.assertTrue(self.check_gate([event(61)], price="96.00000000001"))
        self.assertEqual(len(self.check_gate([event(2)], price="101")), 2)

    def test_only_same_currency_raw_price_and_unadjusted_fill(self):
        buy = event(60)
        buy["facts"]["unit_after_costs"] = "105"
        self.assertTrue(self.check_gate([buy], price="97"))
        history = recent_buys([buy], TODAY)
        for change in (dict(kind="adjusted"), dict(manual=True), dict(fallback=True),
                       dict(currency="USD"), dict(date=str(TODAY - timedelta(days=8)))):
            h = holding()
            h["quote"].update(change)
            self.assertTrue(buy_gate(history, h, TODAY)["blocked"])
        buy["event"]["currency"] = "USD"
        self.assertTrue(self.check_gate([buy]))

    def test_other_portfolio_after_sale_and_excluded_transactions(self):
        events = [event(100), event(5, pid="b"), event(2, pid="b", kind="SELL")]
        self.assertTrue(self.check_gate(events, quantity="0"))
        ignored = [event(1, kind="REINVEST"), event(2, cancelled=True), event(3, deleted=True), event(-1)]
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

    def test_only_active_buy_sets_date_and_price(self):
        reinvest = event(2, "70", pid="b", kind="REINVEST", reinvest_date=str(TODAY),
                         reinvest_quantity="1")
        for days in (59, 60):
            buy = event(days, confirmation_date=str(TODAY))
            events = [reinvest, event(1, kind="DIVIDEND"), buy]
            gate = buy_gate(recent_buys(events, TODAY), holding(), TODAY)
            self.assertEqual(gate["days"], days)
            self.assertEqual(gate["base"], D("100"))
            self.assertEqual(gate["drop"], D(".04"))
            self.assertEqual(bool(gate["blocked"]), days == 59)

    def test_reinvested_units_only_affect_first_purchase_if_not_sold(self):
        reinvest = event(20, kind="REINVEST", reinvest_date=str(TODAY - timedelta(days=10)),
                         reinvest_quantity="1.5")
        for kind, sold, first in (("SELL", "1", False), ("SELL", "1.5", True),
                                  ("REDEEM_PENDING", "1", False), ("REDEEM_PENDING", "1.5", True)):
            sale = event(1, kind=kind, quantity=sold)
            gate = buy_gate(recent_buys([sale, reinvest], TODAY), holding(quantity="0"), TODAY)
            self.assertEqual(gate["first"], first)
            self.assertNotIn("days", gate)
            self.assertNotIn("base", gate)
        for changes in (dict(cancelled=True), dict(deleted=True),
                        dict(reinvest_date=str(TODAY + timedelta(days=1)))):
            excluded = dict(reinvest, event=dict(reinvest["event"], **changes))
            self.assertFalse(self.check_gate([excluded], quantity="0"))
        incomplete = dict(reinvest, event=dict(reinvest["event"], reinvest_quantity=None))
        self.assertTrue(self.check_gate([incomplete], quantity="0"))

    def test_basis_changes_never_reset_the_buy_date(self):
        for kind in ("ADJUSTMENT", "SPLIT", "OPENING_POSITION"):
            for age in (59, 60, 61):
                events = [event(age, kind=kind, pid="b"), event(60)]
                gate = buy_gate(recent_buys(events, TODAY), holding(price="50"), TODAY)
                self.assertEqual(gate["days"], 60)
                blocked = age < 60 or (kind == "ADJUSTMENT" and age == 60)
                self.assertEqual("买入价不可比" in gate["blocked"], blocked)
                self.assertEqual("drop" in gate, not blocked)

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

    def test_fixed_valuation_boundaries_and_roles(self):
        item = index()
        metrics = item["valuation"]
        metrics["pe"]["windows"]["5"]["rank"] = ".20"
        metrics["pb"]["windows"]["5"]["rank"] = ".50"
        metrics["pe"]["windows"]["10"] = dict(status="available", rank=".50")
        metrics["dividend_yield"]["windows"]["5"]["rank"] = ".80"
        for role in ("core", "global", "income"):
            self.assertEqual(decide(item, role)["queue"], "check_buy")
        self.assertEqual(valuation(item, TODAY)["ranks"]["dividend_yield5"], D(".20"))

        metrics["pe"]["windows"]["10"]["rank"] = ".5000001"
        self.assertEqual(decide(item)["queue"], "watch")
        self.assertEqual(decide(item, "income")["queue"], "check_buy")
        metrics["pe"]["windows"]["10"] = dict(status="insufficient_history", rank=None)
        self.assertNotIn("pe10", valuation(item, TODAY)["ranks"])
        self.assertTrue(decide(item)["gate"]["eligible"])
        metrics["pb"]["windows"]["5"]["rank"] = ".5000001"
        self.assertEqual(decide(item)["queue"], "watch")
        metrics["pb"]["windows"]["5"]["rank"] = ".15"
        for rank, queue in [(".2000001", "watch"), (".35", "watch"), (".3500001", "hold")]:
            metrics["pe"]["windows"]["5"]["rank"] = rank
            result = decide(item)
            self.assertEqual(result["queue"], queue)
            self.assertFalse(result["gate"]["eligible"])

        item["profile"]["primary_valuation"] = "pb"
        self.assertTrue(decide(item)["gate"]["eligible"])
        metrics["pe"]["windows"]["5"]["rank"] = ".51"
        self.assertFalse(decide(item)["gate"]["eligible"])
        self.assertFalse(decide(item, "income")["gate"]["eligible"])

    def test_quote_day_is_independent_of_the_drawdown_window(self):
        for age, eligible in [(7, True), (8, False)]:
            item = index()
            quoted = str(TODAY - timedelta(days=age))
            for info in item["valuation"].values():
                info["date"] = quoted
            h = holding()
            h["quote"]["date"] = quoted
            gate = buy_gate(recent_buys([event(60)], TODAY), h, TODAY)
            self.assertEqual(decide(item, date=quoted, gate=gate)["gate"]["eligible"], eligible)

    def test_invalid_valuations_never_pass_even_on_first_purchase(self):
        first = buy_gate(recent_buys([], TODAY), holding(quantity="0"), TODAY)
        self.assertTrue(first["first"])
        self.assertTrue(decide(index(), gate=first)["gate"]["eligible"])
        for metric in ("pe", "pb"):
            for change in (
                dict(date=str(TODAY - timedelta(days=1))), dict(date=str(TODAY - timedelta(days=8))),
                dict(date=str(TODAY + timedelta(days=1))), dict(date=None), dict(source=None),
                dict(frequency="monthly"), dict(current=None), dict(current="0"), dict(current="-1"),
                dict(windows={}), dict(windows={"5": dict(status="insufficient_history", rank=".1")}),
                dict(windows={"5": dict(status="available", rank="NaN")}),
                dict(windows={"5": dict(status="available", rank="-0.01")}),
            ):
                with self.subTest(metric=metric, change=change):
                    item = index()
                    item["valuation"][metric].update(change)
                    result = decide(item, gate=first)
                    self.assertFalse(result["gate"]["eligible"])
                    self.assertTrue(result["gate"]["valuation"]["reason"])
        item = index()
        for status, rank in (("available", None), ("error", None), ("unknown", ".10"),
                             ("insufficient_history", ".10")):
            item["valuation"]["pe"]["windows"]["10"] = dict(status=status, rank=rank)
            self.assertFalse(decide(item)["gate"]["eligible"])
        item = index()
        del item["valuation"]["dividend_yield"]
        self.assertFalse(decide(item, "income")["gate"]["eligible"])
        item["profile"]["primary_valuation"] = None
        self.assertFalse(decide(item)["gate"]["eligible"])

    def test_sale_review_is_independent_of_buy_gate(self):
        item = index()
        item["valuation"]["pe"]["windows"]["5"]["rank"] = ".80"
        item["valuation"]["dividend_yield"]["windows"]["5"]["rank"] = ".20"
        prices = dict(full=True, drawdown=D("-.05"))
        blocked = dict(blocked=["限制"])
        for role, expected in (("core", "check_sale"), ("income", "check_income"), ("global", "check_sale")):
            result = decide(item, role, gate=blocked, range=prices)
            self.assertEqual(result["queue"], expected)
            self.assertFalse(result["gate"]["eligible"])
        self.assertEqual(decide(item, status="计划买入", range=prices)["queue"], "hold")
        self.assertEqual(decide(item, range=dict(prices, full=False))["queue"], "hold")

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

    def snapshots(self):
        portfolios = [dict(name=p, id=p, archived=p == "c") for p in "abc"]
        data = {
            "/api/health": dict(application="portfolio-journal", environment="production"),
            "/api/capabilities": {},
            "/api/bootstrap": dict(today=str(TODAY), portfolios=portfolios, revision=1, instruments=[FUND],
                                   price_status=[dict(instrument_id="i", latest=holding("85")["quote"])]),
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
        return data, config

    def test_read_only_review_excludes_ignored_portfolio_but_checks_its_buys(self):
        data, config = self.snapshots()
        result = review.review(data.__getitem__, config, ["FUND:000001", "CNY", "85", str(TODAY)], "core")
        self.assertEqual(list(result["portfolios"]), ["a"])
        row = result["portfolios"]["a"]["rows"][0]
        self.assertEqual(row["gate"]["days"], 5)
        self.assertEqual(row["room"], D(80))
        self.assertEqual(row["queue"], "hold")
        self.assertEqual(result["candidate"]["gate"]["days"], 5)
        self.assertFalse(result["candidate"]["gate"]["eligible"])
        data["/api/portfolios/b/transactions?page=1&page_size=100"]["items"][0]["event"]["cancelled"] = True
        rows = review.review(data.__getitem__, config)["portfolios"]["a"]["rows"]
        self.assertEqual(rows[0]["gate"]["days"], 30)
        self.assertFalse(rows[0]["gate"]["eligible"])
        with self.assertRaises(ValueError):
            review.review(data.__getitem__, dict(portfolios=dict(a="core")))

    def test_stale_or_incomplete_water(self):
        member = dict(score="32", status="available", date=str(TODAY))
        category = dict(score="32", included=1, expected=1, members=[member])
        water = dict(asof=str(TODAY), scores=dict(categories=dict(equity=category)))
        self.assertEqual(review.equity_evidence(water, TODAY)["score"], "32")
        member["date"] = str(TODAY - timedelta(days=15))
        self.assertIsNone(review.equity_evidence(water, TODAY)["score"])

    def test_reference_factors_only_change_context(self):
        data, config = self.snapshots()
        for pid in "abc":
            batch = data[f"/api/portfolios/{pid}/transactions?page=1&page_size=100"]
            batch["items"] = [event(60, pid=pid)]
        dashboard = data["/api/portfolios/a/dashboard?view=summary"]
        dashboard["holdings"] = [holding()]
        h = dashboard["holdings"][0]
        detail = data["/api/portfolios/a/instruments/i"]
        scores = data["/api/market-waterlevel/facts?method=mcw"]["scores"]

        def run():
            result = review.review(data.__getitem__, config)
            portfolio = result["portfolios"]["a"]
            row = portfolio["rows"][0]
            self.assertEqual(row["queue"], "check_buy")
            self.assertTrue(row["gate"]["eligible"])
            self.assertEqual(row["gate"]["drop"], D(".04"))
            self.assertEqual(row["gate"]["days"], 60)
            return portfolio, row

        raw = history()
        raw[-1]["price"] = "96"
        raw[-10]["price"] = "88"
        detail["curves"] = dict(raw=raw, adjusted=history())
        member = dict(score="90", status="available", date=str(TODAY))
        scores["categories"]["equity"] = dict(score="90", included=1, expected=1, members=[member])
        portfolio, row = run()
        self.assertEqual(row["range"]["basis"], "raw")
        self.assertEqual(row["range"]["drawdown"], D("-.04"))
        self.assertGreater(row["range"]["above_low"], D(".05"))
        self.assertEqual(row["room"], D("80"))
        self.assertEqual(portfolio["funding"], "available")
        self.assertEqual(row["plan"], "within_plan")

        detail["curves"] = dict(raw=raw[-5:])
        scores["categories"]["equity"]["expected"] = 4
        self.assertFalse(run()[1]["range"]["full"])
        detail.clear()
        scores.clear()
        self.assertEqual(run()[1]["range"], {})
        h.update(weight=None, target_amount="100")
        _, row = run()
        self.assertEqual(row["plan"], "review_plan")
        self.assertEqual(row["room"], 0)
        h["target_amount"] = None
        self.assertIsNone(run()[1]["room"])
        h["target_amount"] = "200"
        dashboard.update(incomplete=True, estimated=True, total_assets=None)
        portfolio, row = run()
        self.assertEqual(portfolio["funding"], "verify")
        self.assertIsNone(row["room"])
        dashboard.update(incomplete=False, estimated=False, total_assets="1000")
        for field in ("available_amount", "account_available_cash"):
            funds = dashboard["capital_summary"]
            funds[field] = "-1"
            portfolio, row = run()
            self.assertEqual(portfolio["funding"], "insufficient")
            self.assertEqual(row["plan"], "within_plan")
            self.assertEqual(row["room"], 0)
            funds[field] = None
            self.assertEqual(run()[0]["funding"], "verify")
            funds[field] = "80"

    def first_plan(self, inst=FUND):
        data, config = self.snapshots()
        for pid in "abc":
            batch = data[f"/api/portfolios/{pid}/transactions?page=1&page_size=100"]
            batch.update(items=[], total=0)
        plan = dict(holding(quantity="0"), instrument=inst, net_invested_base="0")
        data["/api/portfolios/a/dashboard?view=summary"]["holdings"] = [plan]
        boot = data["/api/bootstrap"]
        boot["instruments"] = [inst]
        boot["price_status"][0]["latest"] = plan["quote"].copy()
        key = inst["market"] + ":" + inst["code"]
        config["indices"] = {key: "csi:example"}
        return data, config, [key, "CNY", "96", str(TODAY)]

    def test_candidate_requires_role_identity_and_valuation(self):
        data, config, args = self.first_plan()
        result = review.review(data.__getitem__, config, args)
        self.assertTrue(result["portfolios"]["a"]["rows"][0]["gate"]["eligible"])
        self.assertFalse(result["candidate"]["gate"]["eligible"])
        self.assertTrue(review.review(data.__getitem__, config, args, "global")["candidate"]["gate"]["eligible"])
        for changes in (dict(indices={}), dict(indices={"FUND:000001": "unknown"})):
            result = review.review(data.__getitem__, dict(config, **changes), args, "core")
            self.assertFalse(result["candidate"]["gate"]["eligible"])
            self.assertFalse(result["portfolios"]["a"]["rows"][0]["gate"]["eligible"])
        data["/api/bootstrap"]["instruments"] = [dict(FUND, type="stock")]
        self.assertFalse(review.review(data.__getitem__, config, args, "core")["candidate"]["gate"]["eligible"])

    def test_candidate_checks_ledger_quote_without_an_active_holding(self):
        data, config, args = self.first_plan()
        data["/api/portfolios/a/dashboard?view=summary"]["holdings"] = []
        batch = data["/api/portfolios/b/transactions?page=1&page_size=100"]
        batch.update(items=[event(60, pid="b")], total=1)
        status = data["/api/bootstrap"]["price_status"][0]

        def candidate():
            return review.review(data.__getitem__, config, args, "core")["candidate"]

        status["latest"] = holding("99")["quote"]
        result = candidate()
        self.assertEqual(result["queue"], "hold")
        self.assertEqual(result["gate"]["drop"], D(".01"))
        self.assertEqual(result["quote"], "99")
        status["latest"] = holding("96.00")["quote"]
        self.assertEqual(candidate()["queue"], "check_buy")
        for price, day in (("95", TODAY), ("96", TODAY - timedelta(days=1)),
                           ("96", TODAY + timedelta(days=1))):
            args[2:] = [price, str(day)]
            self.assertFalse(candidate()["gate"]["eligible"])
        args[2:] = ["96", str(TODAY)]
        for change in (dict(manual=True), dict(kind="adjusted"), dict(currency="USD"), dict(fallback=True)):
            status["latest"] = dict(holding()["quote"], **change)
            self.assertFalse(candidate()["gate"]["eligible"])
        status["latest"] = None
        self.assertFalse(candidate()["gate"]["eligible"])

    def test_reinvestment_in_ignored_or_archived_portfolio_is_not_first_purchase(self):
        for pid in ("b", "c"):
            data, config, args = self.first_plan()
            batch = data[f"/api/portfolios/{pid}/transactions?page=1&page_size=100"]
            reinvest = event(2, pid=pid, kind="REINVEST", reinvest_date=str(TODAY), reinvest_quantity="1")
            batch.update(items=[reinvest], total=1)
            result = review.review(data.__getitem__, config, args, "core")
            for row in (result["candidate"], result["portfolios"]["a"]["rows"][0]):
                self.assertFalse(row["gate"]["first"])
                self.assertNotIn("days", row["gate"])
                self.assertEqual(row["gate"]["blocked"], ["缺少真实买入基准"])
                self.assertEqual(row["queue"], "hold")

    def test_only_verified_tracking_lof_uses_index_valuation(self):
        lof = dict(FUND, market="SZ", code="160001", type="lof")
        data, config, args = self.first_plan(lof)
        for mapping, expected in ((config["indices"], "check_buy"), ({}, "hold")):
            result = review.review(data.__getitem__, dict(config, indices=mapping), args, "core")
            for row in (result["candidate"], result["portfolios"]["a"]["rows"][0]):
                self.assertEqual(row["queue"], expected)

    def test_extra_lof_without_plan_and_pending_split_are_checked_separately(self):
        data, config, args = self.first_plan(dict(FUND, market="SZ", code="160001", type="lof"))
        holdings = data["/api/portfolios/a/dashboard?view=summary"]["holdings"]
        holdings[0]["status"] = "尚未买入"
        other = dict(FUND, market="SH", code="600001", type="stock", id="j")
        holdings.append(dict(holding(), instrument=other, status="待核对", unconfirmed_split=True))
        data["/api/portfolios/a/instruments/j"] = {}
        result = review.review(data.__getitem__, config, args, "core")
        self.assertTrue(result["candidate"]["gate"]["eligible"])
        rows = result["portfolios"]["a"]["rows"]
        self.assertEqual([r["key"] for r in rows], ["SH:600001"])
        self.assertIn("送转待核实", rows[0]["gate"]["blocked"])

    def test_only_security_blockers_shared_across_roles_and_candidate(self):
        item = index()
        item["valuation"]["dividend_yield"]["windows"]["5"]["rank"] = ".7"

        def evidence(*reasons):
            return dict(key="FUND:000001", gate=dict(blocked=list(reasons)), range={}, status="计划买入",
                        date=str(TODAY), valuation=valuation(item, TODAY))

        for reasons in ([], ["待核实拆股"], ["缺少真实买入基准"]):
            income, core = evidence(*reasons), evidence()
            candidate = dict(evidence(), role="core")
            review.evaluate(dict(a=dict(role="income", rows=[income]),
                                 b=dict(role="core", rows=[core])), candidate)
            self.assertFalse(income["gate"]["eligible"])
            for row in (core, candidate):
                self.assertEqual(row["gate"]["blocked"], reasons)
                self.assertEqual(row["gate"]["eligible"], not reasons)

    def test_packaging(self):
        files = source_check.collect()
        for name in ("rules.py", "review.py"):
            self.assertIn(SKILL / "scripts" / name, files)
        self.assertFalse(source_check.allowed(SKILL / "scripts" / "private.json"))
