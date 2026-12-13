"""Synthetic convertible research samples only."""
import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts import source_check

SKILL = source_check.ROOT / ".agents/skills/zhixing-convertible"
sys.path.insert(0, str(SKILL / "scripts"))
try:
    import analyze
    import history
    import snapshots
finally:
    sys.path.pop(0)


ASOF = date(2025, 5, 16)
QUARTER = """2025年第1季度报告 2025年3月31日 基金管理人
报告送出日期：2025年4月18日 基金主代码009999
4.期末基金资产净值600.00400.005.期末基金份额净值
5.2.1报告 合计 200.00 20.00 注：无。5.2.2报告 未持有港股通股票 5.3期末
5.4报告 可转债（可交换债）800.00 80.00
5.10.4 报告期末持有的处于转股期的可转换债券明细 占基金资产净值比例（%）
1 111111 甲 22 转债 400.00 40.00
2 111112 乙转债 200.00 20.00
3 111113 丙转债 100.00 10.00
5.10.5 其他"""


def nav_text(cash="分红：每份派现金0.10元"):
    stamps = [1747267200000, 1747353600000]
    daily = [{"x": stamps[0], "y": 1, "unitMoney": ""}, {"x": stamps[1], "y": .99, "unitMoney": cash}]
    cum = [[stamps[0], 1], [stamps[1], 1.09]]
    return (f'var fS_code="009999";var fS_name="合成";var Data_netWorthTrend={json.dumps(daily)};'
            f'var Data_ACWorthTrend={json.dumps(cum)};')


def market_text():
    def row(text):
        return "<tr>" + "".join(f"<td>{v}</td>" for v in text.split()) + "</tr>"
    return ("采集日期2025-05-16转债数量3" +
            row("代码 转债名称 现价 转股价值 转股溢价率 剩余月 到期收益率 纯债价值 纯债溢价率 评级") +
            row("111111 甲22转债 110 100 10% 20月 1% 100 10% AA") +
            row("111112 乙转债 100 100 0% 16月 6% 100 0% AA") +
            row("111113 丙转债 120 100 20% 3月 -8% -- -- AA"))


class ConvertibleSkillTests(unittest.TestCase):
    def test_packaging(self):
        files = set(source_check.collect())
        for f in ("scripts/analyze.py", "scripts/history.py", "scripts/snapshots.py", "references/method.md"):
            self.assertIn(SKILL / f, files)
        self.assertFalse(source_check.allowed(SKILL / "scripts/private.py"))

    def test_complete_snapshot_and_partial_coverage(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            config = {"asof": str(ASOF), "market": "market", "exclude": [], "calls": [],
                      "funds": [{"code": "009999", "quarter": "quarter", "nav": "nav"}],
                      "plan": {"code": "009999", "cap_lots": 2, "held_lots": 0,
                               "remaining": 4000, "cooldown_ok": True}}
            for name, text in {"market": market_text(), "quarter": QUARTER, "nav": nav_text(),
                               "manifest": json.dumps(config)}.items():
                (base / name).write_text(text, encoding="utf-8")
            result = analyze.analyze(base / "manifest")
        self.assertEqual(result["market"]["listed"]["bp"]["n"], 2)
        f = result["funds"]["009999"]
        self.assertEqual((f["stock_pct"], f["cb_pct"]), (20, 80))
        self.assertEqual(f["unmatched"], ["111113"])
        self.assertEqual(f["matched"]["cb_pct"], 75)
        self.assertEqual(f["eligible"]["price"], 110)
        self.assertEqual(f["high_yield_nav"], 20)
        self.assertEqual(f["excluding_high_yield"]["nav_pct"], 40)
        self.assertEqual(result["plan"]["amount"], 0)

    def test_report_and_market_integrity(self):
        for text in (QUARTER.replace("009999", "009998"), QUARTER.replace("4月18", "6月18"),
                     QUARTER.replace("2 111112", "2 111111"), QUARTER.replace("3 111113", "4 111113"),
                     QUARTER.replace("800.00", "450.00")):
            with self.assertRaises(ValueError):
                snapshots.quarter(text, "009999", ASOF)
        for text in (market_text().replace("05-16", "05-15"), market_text().replace("数量3", "数量4"),
                     market_text().replace("111112", "111111")):
            with self.assertRaises(ValueError):
                snapshots.market(text, ASOF)

    def test_calls_and_maturity(self):
        quotes = snapshots.market(market_text(), ASOF)
        self.assertFalse(analyze.usable(quotes["111113"], set()))
        self.assertFalse(analyze.usable(quotes["111111"], {"111111"}))

    def test_nav_dividend_and_identity(self):
        _, values = snapshots.nav_series(nav_text(), "009999", ASOF)
        self.assertAlmostEqual(values[ASOF], 1.1)
        for marker in ("", "分红：每份派现金0.03元", "份额折算"):
            with self.assertRaises(ValueError):
                snapshots.nav_series(nav_text(marker), "009999", ASOF)
        with self.assertRaises(ValueError):
            snapshots.nav_series(nav_text(), "009998", ASOF)

    def test_drawdown_next_day_whole_lots_and_cash(self):
        sample = {1: 1.63, 2: 1.467, 3: 1.2, 4: 1.2}
        result = history.experiment(sample)
        self.assertEqual(result["orders"], [{"date": "3", "amount": 2000}, {"date": "4", "amount": 2000}])
        self.assertEqual(result["cash"], 0)
        self.assertEqual(history.experiment({1: 1, 2: .8})["cash"], 4000)
        partial = history.experiment({1: 1, 2: .8, 3: 1, 4: 1.2})
        self.assertEqual(partial["cash"], 2000)
        self.assertAlmostEqual(partial["return"], 10)

    def test_windows_no_future_start_or_incomplete_month(self):
        series = {date(2016, 12, 9): 1.05, date(2016, 12, 12): 1, date(2026, 12, 11): 1}
        self.assertAlmostEqual(history.stages(series)["10Y"]["return"], -100 / 21)
        del series[date(2016, 12, 9)]
        self.assertNotIn("10Y", history.stages(series))
        self.assertIsNone(history.rolling(series, 120))

    def test_screen_and_budget(self):
        m = {"balanced": {"premium": {"n": 20, "median": 25}},
             "listed": {"count": 100, "bp": {"n": 90, "median": 10}}}
        f = dict(period="2025-03-31", matched={"cb_pct": 72}, eligible={"nav_pct": 60},
                 excluding_high_yield={"nav_pct": 52, "bp": 3, "ytm": 0},
                 stock_pct=6, top4_nav=30, high_yield_nav=4)
        self.assertEqual(analyze.screen(m, f, ASOF, True)["stage"], 2)
        self.assertEqual(analyze.screen(m, f, ASOF, False)["stage"], 0)
        self.assertEqual(analyze.screen(m, f, ASOF + timedelta(days=126), True)["stage"], 0)
        m["balanced"]["premium"]["median"] = 30
        self.assertEqual(analyze.screen(m, f, ASOF, True)["stage"], 1)
        f["high_yield_nav"] = 8
        self.assertEqual(analyze.screen(m, f, ASOF, True)["stage"], 0)
        for values in ((2, 2, 1, 1999, True), (2, 1, 1, 4000, True), (1, 2, 1, 2000, True),
                       (2, 2, 1, 4000, False), (2, 2, 1, 4000, "false")):
            self.assertEqual(analyze.allocation(*values), 0)
        self.assertEqual(analyze.allocation(2, 2, 0, 4000, True), 2000)
        self.assertEqual(analyze.allocation(2, 2, 1, 2000, True), 2000)
        with self.assertRaises(ValueError):
            analyze.allocation(1, 1, .5, 2000, True)

    def test_length_counts_whitespace_and_links(self):
        for n, limit in ((0, 1200), (1, 1200), (4, 2000)):
            text = "债" * limit
            self.assertEqual(analyze.check_report(text, n)["limit"], limit)
            with self.assertRaises(ValueError):
                analyze.check_report(text + "\n", n)
            with self.assertRaises(ValueError):
                analyze.check_report(text + "[来源](link)", n)
