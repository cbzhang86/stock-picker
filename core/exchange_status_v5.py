"""Resolve independently sourced A-share exclusions at a research decision time."""
from datetime import date, datetime, time, timedelta


def exchange_exclusions_as_of(events, decision_time):
    """Return active restrictions, preserving each field and its source.

    Date-only publication is usable from the next Beijing calendar day. A
    clear event can only clear the same restriction once publicly known and
    effective. Missing events provide no evidence of eligibility.
    """
    if not isinstance(decision_time, datetime) or decision_time.tzinfo is not None:
        raise ValueError('决策时间必须为无时区北京时间')
    latest = {}
    versions = set()
    for row in events:
        code = row.get('code')
        if not isinstance(code, str):
            raise ValueError('公告的证券代码无效')
        exchange, _, symbol = code.partition('.')
        valid_exchange = (exchange == 'sh' and symbol.startswith('6') or
                          exchange == 'sz' and symbol.startswith(('0', '3')))
        restriction = row.get('restriction')
        if (not valid_exchange or len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit() or
                restriction not in ('st', 'suspended', 'delisting', 'delisted') or
                type(row.get('active')) is not bool or not isinstance(row.get('source'), str) or
                not row['source'].strip()):
            raise ValueError('公告的证券、限制类型或来源无效')
        effective = date.fromisoformat(row['effective_date'])
        published = date.fromisoformat(row['published_date'])
        known_at = datetime.combine(published + timedelta(days=1), time())
        if effective > decision_time.date() or known_at > decision_time:
            continue
        key = (code, restriction)
        version = (effective, known_at)
        if (key, version) in versions:
            raise ValueError('公告存在重复的同证券、限制、生效和公开时间')
        versions.add((key, version))
        if key not in latest or version > latest[key][0]:
            latest[key] = (version, {**row, 'known_by': known_at.isoformat()})
    return [latest[key][1] for key in sorted(latest) if latest[key][1]['active']]
