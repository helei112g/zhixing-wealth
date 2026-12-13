"""Read frozen public snapshots. Never evaluate scripts or fetch a live quote."""
import html
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal


def require(ok, message):
    if not ok:
        raise ValueError(message)


def match(pattern, text):
    result = re.search(pattern, text)
    require(result, f"缺少或无法解析 {pattern}")
    return result


def plain(text):
    return "".join(html.unescape(re.sub("<[^>]*>", "", text)).split())


def number(text):
    if text in ("--", "-", ""):
        return None
    x = float(text.rstrip("%月").replace(",", ""))
    require(math.isfinite(x), "数值异常")
    return x


def market(text, asof):
    meta = match(r"采集日期([\d-]+)转债数量(\d+)", plain(text))
    require(meta[1] == asof.isoformat(), "行情日期与估值日不一致")
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.S)

    def cells(row):
        return [plain(x).rstrip("↑↓") for x in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.S)]

    require(len(rows) == int(meta[2]) + 1, "转债行情行数不完整")
    header = cells(rows[0])
    fields = dict(price="现价", cv="转股价值", premium="转股溢价率", months="剩余月",
                  ytm="到期收益率", floor="纯债价值", bp="纯债溢价率")
    quotes = {}
    for row in rows[1:]:
        values = cells(row)
        require(len(values) == len(header), "行情列错位")
        raw = dict(zip(header, values))
        code = raw["代码"]
        require(re.fullmatch(r"\d{6}", code) and code not in quotes, "非法或重复转债代码")
        quote = {key: number(raw[label]) for key, label in fields.items()}
        quotes[code] = dict(quote, code=code, name=raw["转债名称"], rating=raw["评级"])
    return quotes


def quarter(text, code, asof):
    """Accept the standard quarterly report with one holding per line."""
    lines = html.unescape(re.sub("<[^>]*>", " ", text))
    compact = "".join(lines.split())
    require(re.fullmatch(r"\d{6}", code) and "基金主代码" + code in compact, "季报主代码不符")
    title = match(r"(\d{4})年第([1-4])季度报告(\d{4}年\d+月\d+日)基金管理人", compact)
    period = datetime.strptime(title[3], "%Y年%m月%d日").date()
    published = match(r"报告送出日期[：:](\d{4}年\d+月\d+日)", compact)
    sent = datetime.strptime(published[1], "%Y年%m月%d日").date()
    require(period.year == int(title[1]) and period.month == 3 * int(title[2])
            and (period + timedelta(days=1)).day == 1 and period < sent <= asof, "季报日期或可用时点不符")

    assets = match(r"期末基金资产净值([\d,.]+?)5\.期末基金份额净值", compact)[1]
    nav = sum(number(v) for v in re.findall(r"[\d,]+\.\d{2}", assets))
    bonds = match(r"5\.4报告.*?可转债（可交换债）([\d,]+\.\d\d)(\d+\.\d\d)", compact)
    total, cb_pct = map(number, bonds.groups())
    require(nav > 0 and total > 0 and abs(100 * total / nav - cb_pct) < .01, "转债总额与净资产不符")
    stocks = match(r"5\.2\.1报告(.*?)5\.2\.2报告(.*?)5\.3期末", compact)
    stock_pct = 0
    for section in stocks.groups():
        if "合计" in section:
            entry = match(r"合计([\d,]+\.\d\d)(\d+\.\d\d)", section)
            require(abs(100 * number(entry[1]) / nav - number(entry[2])) < .01, "股票权重异常")
            stock_pct += number(entry[2])
        else:
            require("未持有" in section or "注：无。" in section, "股票合计缺失")

    detail = match(r"(?s)5\.10\.4\s*报告期末.*?转股期.*?比例（%）(.*?)5\.10\.5", lines)[1]
    holdings = {}
    for line in detail.splitlines():
        if not line.strip():
            continue
        row = match(r"^\s*(\d+)\s+(\d{6})\s+(.+?)\s+([\d,]+\.\d\d)\s+(\d+\.\d\d)\s*$", line)
        key, value = row[2], number(row[4])
        require(int(row[1]) == len(holdings) + 1 and key not in holdings, "转债明细断号或重复")
        require(value > 0 and abs(100 * value / nav - number(row[5])) < .01, "明细与净资产不符")
        holdings[key] = dict(name=plain(row[3]), value=value)
    require(holdings and sum(v["value"] for v in holdings.values()) <= total + .01, "持仓为空或超出转债总额")
    return dict(period=str(period), published=str(sent), nav=nav, cb_total=total, cb_pct=cb_pct,
                stock_pct=stock_pct, holdings=holdings)


def nav_series(text, code, asof):
    """Reinvest cash using the previous ex-dividend NAV. Reject unexplained changes."""
    def data(key):
        return json.loads(match(r"var " + key + r"\s*=\s*(.*?);", text)[1], parse_float=Decimal)

    require(data("fS_code") == code, "净值份额代码不符")
    cumulative = dict(data("Data_ACWorthTrend"))
    tz = timezone(timedelta(hours=8))
    start = asof.replace(year=asof.year - 10, day=28 if (asof.month, asof.day) == (2, 29) else asof.day)
    history = {}
    previous = gap = None
    wealth = 1.
    for item in data("Data_netWorthTrend"):
        stamp = item["x"]
        day = datetime.fromtimestamp(stamp / 1000, tz).date()
        if not start - timedelta(days=10) <= day <= asof:
            continue
        nav = Decimal(item["y"])
        diff = Decimal(cumulative[stamp]) - nav
        require(nav.is_finite() and nav > 0, "无效净值")
        if previous is not None:
            require(0 < (day - last_day).days <= 14, "净值日期重复、乱序或断档")
            cash = (diff - gap).quantize(Decimal(".00000001"))
            marker = item["unitMoney"]
            require(0 <= cash < previous and (("分红" in marker) if cash else not marker), "分红或折算需人工核实")
            if cash:
                event = match(r"每(\d*)份派现金([\d.]*)元", marker)
                if event[2]:
                    require(Decimal(event[2]) == cash * int(event[1] or 1), "分红金额冲突")
            wealth *= float(nav / (previous - cash))
        history[day] = wealth
        previous, gap, last_day = nav, diff, day
    require(asof in history, "估值日缺净值")
    return data("fS_name"), history
