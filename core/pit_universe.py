"""Point-in-time universe assembly from independently sourced status events.

Inputs must include delistings and status changes; absence of an event is not
proof of coverage. This module does not claim that a source is complete.
"""
import pandas as pd


def _status_masks(frame, require_execution_status):
    known = frame['listed'].isin([True, False]) & frame['st'].isin([True, False])
    eligible = frame['listed'].eq(True) & frame['st'].eq(False)
    for field in ('suspended', 'delisting'):
        if field in frame:
            eligible &= ~frame[field].isin([True])
            if require_execution_status:
                known &= frame[field].isin([True, False])
        elif require_execution_status:
            known &= False
    return known, known & eligible


def universe_as_of(events, decision_time, *, require_execution_status=False):
    required = {'code', 'effective_at', 'available_at', 'listed', 'st', 'source'}
    if not required <= set(events.columns):
        raise ValueError('缺少历史状态来源、时间或状态')
    df = events.copy()
    decision = pd.Timestamp(decision_time)
    df['effective_at'] = pd.to_datetime(df['effective_at'], errors='coerce')
    df['available_at'] = pd.to_datetime(df['available_at'], errors='coerce')
    if df[['effective_at', 'available_at']].isna().any().any():
        raise ValueError('历史状态时间不可验证')
    if df['code'].isna().any() or df['source'].isna().any() or (df['source'].astype(str).str.strip() == '').any():
        raise ValueError('历史状态缺少代码或来源')
    df = df[(df['effective_at'] <= decision) & (df['available_at'] <= decision)]
    if df.empty:
        return df
    keys = ['code', 'effective_at', 'available_at']
    if df.duplicated(keys).any():
        raise ValueError('相同生效和可用时间存在重复状态，无法决定版本')
    latest = df.sort_values(keys).groupby('code', sort=False).tail(1)
    _, eligible = _status_masks(latest, require_execution_status)
    return latest[eligible].copy()


def status_coverage_as_of(events, decision_time, *, expected_codes, expected_available_at, expected_source,
                          require_execution_status=False):
    """Assess known historical status against an independently supplied universe.

    The expected universe's own completeness and source authenticity require
    separate verification. Unknown flags and missing codes remain unknown.
    """
    required = {'code', 'effective_at', 'available_at', 'listed', 'st', 'source'}
    decision, available = pd.Timestamp(decision_time), pd.Timestamp(expected_available_at)
    codes = list(expected_codes)
    if (not required <= set(events.columns) or pd.isna(decision) or pd.isna(available) or
            decision.tzinfo is not None or available.tzinfo is not None or available > decision or
            not isinstance(expected_source, str) or not expected_source.strip() or not codes or
            len(codes) != len(set(codes)) or any(not isinstance(c, str) or len(c) != 6 or
            not c.isascii() or not c.isdigit() for c in codes)):
        raise ValueError('预期股票池、来源或可用时间无效')
    frame = events.copy()
    frame['effective_at'] = pd.to_datetime(frame['effective_at'], errors='coerce')
    frame['available_at'] = pd.to_datetime(frame['available_at'], errors='coerce')
    if (frame[['effective_at', 'available_at']].isna().any().any() or frame['code'].isna().any() or
            frame['source'].isna().any() or (frame['source'].astype(str).str.strip() == '').any()):
        raise ValueError('历史状态来源或时间不可验证')
    frame = frame[(frame['effective_at'] <= decision) & (frame['available_at'] <= decision) & frame['code'].isin(codes)]
    if frame.duplicated(['code', 'effective_at', 'available_at']).any():
        raise ValueError('同一时点存在冲突状态')
    latest = frame.sort_values(['code', 'effective_at', 'available_at']).groupby('code', sort=False).tail(1)
    known_mask, eligible_mask = _status_masks(latest, require_execution_status)
    known, eligible = latest[known_mask], latest[eligible_mask]
    unknown = sorted(set(codes) - set(known['code']))
    return {'expected_count': len(codes), 'known_count': len(known), 'eligible_count': len(eligible),
            'unknown_codes': unknown, 'coverage': len(known) / len(codes),
            'expected_source': expected_source, 'expected_available_at': available,
            'execution_status_required': require_execution_status}
