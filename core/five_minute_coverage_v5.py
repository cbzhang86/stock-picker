"""Audit retrospective five-minute bar labels against supplied sessions."""
from datetime import date, datetime, time

import pandas as pd

from core.pit_minute_store_v5 import minutes_as_of


TAIL_LABELS = tuple(time(14, minute) for minute in range(20, 51, 5))
EARLY_EXIT_LABEL = time(9, 35)


def audit_five_minute_coverage(path, code, sessions, *, audit_at):
    """Count exact labels without treating them as fills or timely signals.

    Sessions must be supplied independently of the observed bars. The last
    session has no T+1 coverage result because the following day is outside
    the audit interval.
    """
    sessions = list(sessions)
    if (not sessions or any(type(day) is not date for day in sessions) or
            sessions != sorted(set(sessions)) or not isinstance(audit_at, datetime) or
            audit_at.tzinfo is not None or sessions[-1] > audit_at.date()):
        raise ValueError('审计需要递增且唯一的历史交易日及无时区审计时间')
    frame = minutes_as_of(path, code, as_of=audit_at, source='baostock_5m')
    labels_by_day = {}
    retrieved = None
    snapshot_id = None
    if not frame.empty:
        if not frame['frequency'].eq('5m_requested').all():
            raise ValueError('研究快照的五分钟周期标记不一致')
        snapshot_id = frame.iloc[0]['snapshot_id']
        retrieved = datetime.fromisoformat(frame.iloc[0]['retrieved_at'])
        for timestamp in pd.to_datetime(frame['market_time']):
            labels_by_day.setdefault(timestamp.date(), set()).add(timestamp.time())

    rows = []
    for index, day in enumerate(sessions):
        labels = labels_by_day.get(day, set())
        missing = [label.strftime('%H:%M') for label in TAIL_LABELS if label not in labels]
        next_session = sessions[index + 1] if index + 1 < len(sessions) else None
        next_label_present = (EARLY_EXIT_LABEL in labels_by_day.get(next_session, set())
                              if next_session is not None else None)
        decision = datetime.combine(day, TAIL_LABELS[-1])
        rows.append({'date': day.isoformat(), 'day_bar_count': len(labels), 'missing_tail_labels': missing,
                     'has_1450_label': TAIL_LABELS[-1] in labels,
                     'tail_grid_complete': not missing,
                     'downloaded_by_decision': not missing and retrieved is not None and retrieved <= decision,
                     'next_session': next_session.isoformat() if next_session else None,
                     'next_session_0935_label_present': next_label_present})

    session_set = set(sessions)
    unexpected = [day.isoformat() for day in sorted(labels_by_day)
                  if sessions[0] <= day <= sessions[-1] and day not in session_set]
    return {'code': code, 'source': 'baostock_5m', 'snapshot_id': snapshot_id,
            'retrieved_at': retrieved.isoformat() if retrieved else None,
            'session_count': len(sessions), 'dates_with_any_bars': sum(row['day_bar_count'] > 0 for row in rows),
            'dates_with_1450_label': sum(row['has_1450_label'] for row in rows),
            'dates_with_complete_tail_grid': sum(row['tail_grid_complete'] for row in rows),
            'dates_downloaded_by_decision': sum(row['downloaded_by_decision'] for row in rows),
            'paired_complete_labels': sum(row['tail_grid_complete'] and row['next_session_0935_label_present'] is True
                                          for row in rows),
            'unexpected_dates': unexpected, 'sessions': rows}
