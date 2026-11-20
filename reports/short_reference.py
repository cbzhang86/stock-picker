"""Render timestamped market observations for the short briefing."""
import math
from datetime import datetime


def _observed_rows(quotes, now):
    if quotes is None or not {'code', 'price', 'quote_time', 'quote_received_at'} <= set(quotes.columns):
        return []
    rows = []
    for row in quotes.itertuples(index=False):
        try:
            source = datetime.strptime(str(row.quote_time), '%Y%m%d%H%M%S')
            received = datetime.fromisoformat(str(row.quote_received_at))
            price = float(row.price)
        except (ValueError, TypeError):
            continue
        if (received.tzinfo is None and source <= received <= now and math.isfinite(price) and price > 0 and
                isinstance(row.code, str) and len(row.code) == 6 and row.code.isascii() and row.code.isdigit()):
            rows.append((source, received, row))
    return rows


def _finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def short_reference_briefing(now, reason, *, quotes=None, candidates=()):
    """Show observed facts with their actual quote time, including old sessions."""
    lines = ['# 短线参考简报', f'生成时间（北京时间）：{now:%Y-%m-%d %H:%M:%S}',
             f'正式推荐状态：未发布。{reason}', '以下内容供盘面或次日复盘参考。']
    rows = _observed_rows(quotes, now)
    if rows:
        latest_day = max(source.date() for source, _, _ in rows)
        observations = {}
        for source, received, row in sorted(rows, key=lambda item: item[:2]):
            if source.date() == latest_day:
                observations[row.code] = (source, row)
        snapshot = list(observations.values())
        start, end = min(source for source, _ in snapshot), max(source for source, _ in snapshot)
        lines.append(f'腾讯报价源时间：{start:%Y-%m-%d %H:%M:%S} 至 {end:%H:%M:%S}。'
                     f'同一行情日有效样本 {len(snapshot)} 只。')
        expected = quotes.attrs.get('expected_codes')
        if type(expected) is int and expected > 0:
            lines.append(f'本次行情请求名单 {expected} 只。')
        if latest_day < now.date():
            lines.append('行情日期早于简报生成日期。')
        changes = [_finite_number(getattr(row, 'pct_chg', None)) for _, row in snapshot]
        changes = [value for value in changes if value is not None]
        if changes:
            up = sum(value > 0 for value in changes)
            down = sum(value < 0 for value in changes)
            lines.append(f'样本涨跌分布：上涨 {up}，下跌 {down}，持平 {len(changes) - up - down}。')
        turnover = []
        for source, row in snapshot:
            amount = _finite_number(getattr(row, 'amount', None))
            if amount is not None and amount > 0:
                turnover.append((amount, source, row))
        if turnover:
            lines.append('### 样本成交额前五')
            for amount, source, row in sorted(turnover, key=lambda item: (-item[0], item[2].code))[:5]:
                lines.append(f'- {row.code} {getattr(row, "name", "")}，观察价 {float(row.price):g} 元，'
                             f'成交额 {amount / 1e8:.2f} 亿元，报价 {source:%H:%M:%S}。')
    elif not candidates:
        lines.append('本次未获取到带有效时间戳的报价。')
    if candidates:
        lines.append('### 本次已计算的候选')
        for rec in candidates:
            source = rec.get('quote_source_time') or rec.get('quote_cutoff') or '未记录'
            lines.append(f'- {rec["code"]} {rec.get("name", "")}，观察价 {rec.get("price", "未知")}，'
                         f'评分 {rec.get("score", "未知")}，行情时间 {source}。')
    return '\n'.join(lines) + '\n'
