"""Build a forward-only T+1 quote panel from genuine V5 snapshots.

The panel deliberately stops short of claiming fills or net returns.  Entry
uses the recorded ask-one quote and exit uses the next trading day's recorded
bid-one quote only as executable-side references.  Depth units, queueing,
partial fills and broker costs still require the execution ledger.
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from core.sqlite_read_snapshot import sqlite_read_snapshot


FEATURE_COLUMNS = ('pct_chg', 'turnover', 'volume_ratio', 'amount',
                   'pre_close', 'open', 'high', 'low')


def _next_trading_day(day, is_trading_day):
    cursor = day + timedelta(days=1)
    for _ in range(15):
        state = is_trading_day(cursor)
        if state is True:
            return cursor
        if state is not False:
            raise ValueError(f'{cursor.isoformat()} 交易日历状态未知')
        cursor += timedelta(days=1)
    raise ValueError(f'{day.isoformat()} 后十五天内没有可验证的下一交易日')


def _positive(series):
    values = pd.to_numeric(series, errors='coerce').replace([np.inf, -np.inf], np.nan)
    return values.where(values > 0)


def build_t1_quote_panel(db_path, start, end, *, is_trading_day,
                         min_snapshot_coverage=0.98, max_quote_age_seconds=120):
    """Return complete entry cohorts paired to the next trading-day snapshot.

    ``start`` and ``end`` are entry dates.  Missing T+1 snapshots or quotes are
    retained as unavailable labels, so later factor diagnostics can exclude
    the entire incomplete cohort instead of introducing survivorship bias.
    """
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    if (pd.isna(start) or pd.isna(end) or start.tzinfo is not None or
            end.tzinfo is not None or start != start.normalize() or
            end != end.normalize() or start > end or not callable(is_trading_day) or
            not 0 < min_snapshot_coverage <= 1 or max_quote_age_seconds <= 0):
        raise ValueError('样本区间、交易日历或覆盖率阈值无效')
    required_quote = {'received_at', 'code', 'source_time', 'quote_received_at',
                      'price', 'ask1_price', 'bid1_price', *FEATURE_COLUMNS}
    with sqlite_read_snapshot(db_path) as conn:
        snapshot_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info(intraday_snapshots_v5)')}
        quote_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info(intraday_quotes_v5)')}
        if not {'received_at', 'expected_codes', 'received_codes', 'decision_eligible',
                'source', 'depth_unit'} <= snapshot_columns or not required_quote <= quote_columns:
            raise ValueError('盘中快照尚未具备前向 OOS 面板所需字段')
        universe_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info(intraday_universe_refs_v5)')}
        if not {'received_at', 'universe_id', 'observed_at', 'source'} <= universe_columns:
            raise ValueError('盘中快照缺少股票池来源表')
        snapshots = pd.read_sql_query('''SELECT received_at,expected_codes,received_codes,
            decision_eligible,source,depth_unit FROM intraday_snapshots_v5
            WHERE decision_eligible=1 ORDER BY received_at''', conn)
        if snapshots.empty:
            return pd.DataFrame()
        snapshots['snapshot_time'] = pd.to_datetime(snapshots['received_at'], errors='coerce')
        if (snapshots['snapshot_time'].isna().any() or
                snapshots['snapshot_time'].dt.tz is not None):
            raise ValueError('盘中快照时间无效')
        snapshots['day'] = snapshots['snapshot_time'].dt.date
        if snapshots.duplicated('day').any():
            raise ValueError('同一交易日存在多个正式快照，无法确定 OOS 版本')
        if ((snapshots['source'] != 'tencent_quote').any() or
                (pd.to_numeric(snapshots['received_codes'], errors='coerce') /
                 pd.to_numeric(snapshots['expected_codes'], errors='coerce')
                 < min_snapshot_coverage).any()):
            raise ValueError('正式快照来源或覆盖率不符合面板要求')
        by_day = {row.day: row for row in snapshots.itertuples(index=False)}
        rows = []
        for entry_day in pd.date_range(start, end, freq='D').date:
            state = is_trading_day(entry_day)
            if state is not True and state is not False:
                raise ValueError(f'{entry_day.isoformat()} 交易日历状态未知')
            if state is False:
                continue
            entry_snapshot = by_day.get(entry_day)
            if entry_snapshot is None:
                continue
            universe = conn.execute('''SELECT universe_id,observed_at,source
                FROM intraday_universe_refs_v5 WHERE received_at=?''',
                (entry_snapshot.received_at,)).fetchall()
            try:
                universe_at = pd.Timestamp(universe[0][1])
            except (IndexError, TypeError, ValueError):
                raise ValueError('入场快照缺少唯一且有效的股票池来源') from None
            if (len(universe) != 1 or not universe[0][0] or not universe[0][2] or
                    universe_at.tzinfo is not None or universe_at.date() != entry_day or
                    not universe_at <= pd.Timestamp(entry_snapshot.snapshot_time) or
                    (pd.Timestamp(entry_snapshot.snapshot_time) - universe_at).total_seconds() > 1800):
                raise ValueError('入场快照缺少唯一且有效的股票池来源')
            exit_day = _next_trading_day(entry_day, is_trading_day)
            exit_snapshot = by_day.get(exit_day)
            entry = pd.read_sql_query('''SELECT code,source_time,quote_received_at,price,
                ask1_price,bid1_price,pct_chg,turnover,volume_ratio,amount,
                pre_close,open,high,low FROM intraday_quotes_v5 WHERE received_at=?
                ORDER BY code''', conn, params=(entry_snapshot.received_at,))
            if entry['code'].duplicated().any() or len(entry) != entry_snapshot.received_codes:
                raise ValueError('入场快照行数或证券唯一性无效')
            entry_source = pd.to_datetime(entry['source_time'], format='%Y%m%d%H%M%S', errors='coerce')
            entry_available = pd.to_datetime(entry['quote_received_at'], errors='coerce')
            signal_time = pd.Timestamp(entry_snapshot.snapshot_time)
            if (entry_source.isna().any() or entry_available.isna().any() or
                    (entry_source.dt.date != entry_day).any() or
                    (entry_source > entry_available).any() or
                    (entry_available > signal_time).any() or
                    ((signal_time - entry_source).dt.total_seconds() > max_quote_age_seconds).any()):
                raise ValueError('入场行情的源时点或接收时点无效')
            exit_by_code = {}
            exit_signal = None
            if exit_snapshot is not None:
                exit_universe = conn.execute('''SELECT universe_id,observed_at,source
                    FROM intraday_universe_refs_v5 WHERE received_at=?''',
                    (exit_snapshot.received_at,)).fetchall()
                try:
                    exit_universe_at = pd.Timestamp(exit_universe[0][1])
                except (IndexError, TypeError, ValueError):
                    raise ValueError('退出快照缺少唯一且有效的股票池来源') from None
                if (len(exit_universe) != 1 or not exit_universe[0][0] or not exit_universe[0][2] or
                        exit_universe_at.tzinfo is not None or exit_universe_at.date() != exit_day or
                        not exit_universe_at <= pd.Timestamp(exit_snapshot.snapshot_time) or
                        (pd.Timestamp(exit_snapshot.snapshot_time) - exit_universe_at).total_seconds() > 1800):
                    raise ValueError('退出快照缺少唯一且有效的股票池来源')
                exit_frame = pd.read_sql_query('''SELECT code,source_time,quote_received_at,
                    bid1_price FROM intraday_quotes_v5 WHERE received_at=? ORDER BY code''',
                    conn, params=(exit_snapshot.received_at,))
                if exit_frame['code'].duplicated().any() or len(exit_frame) != exit_snapshot.received_codes:
                    raise ValueError('退出快照行数或证券唯一性无效')
                exit_source = pd.to_datetime(exit_frame['source_time'], format='%Y%m%d%H%M%S', errors='coerce')
                exit_available = pd.to_datetime(exit_frame['quote_received_at'], errors='coerce')
                exit_signal = pd.Timestamp(exit_snapshot.snapshot_time)
                if (exit_source.isna().any() or exit_available.isna().any() or
                        (exit_source.dt.date != exit_day).any() or
                        (exit_source > exit_available).any() or
                        (exit_available > exit_signal).any() or
                        ((exit_signal - exit_source).dt.total_seconds() > max_quote_age_seconds).any()):
                    raise ValueError('退出行情的源时点或接收时点无效')
                # 2026-12-08 审查（MED 位置/标签混用）：下面两轮 iterrows 拿到的是
                # 标签 index，却用 .iloc[index] 按位置取对齐列。当前三处 read_sql_query
                # 都按 code 排序且未过滤，RangeIndex 恰好等于位置，所以没错；一旦
                # 后续有人加过滤或 reset_index，标签与位置就会错位，把别人的源时点/
                # 卖一价贴到这只票上。统一改成按标签 .loc 取值。
                for index, record in exit_frame.iterrows():
                    exit_by_code[str(record['code']).zfill(6)] = {
                        'label_end': exit_source.loc[index],
                        'label_available_at': exit_signal,
                        'exit_bid1_price': _positive(pd.Series([record['bid1_price']])).iloc[0],
                    }
            entry_ask = _positive(entry['ask1_price'])
            for index, record in entry.iterrows():
                code = str(record['code']).zfill(6)
                exit_record = exit_by_code.get(code)
                ask = entry_ask.loc[index]
                bid = exit_record['exit_bid1_price'] if exit_record else np.nan
                gross = ((bid / ask) - 1 if pd.notna(ask) and pd.notna(bid) else np.nan)
                row = {'code': code, 'signal_time': signal_time,
                       'feature_available_at': entry_available.loc[index],
                       'expected_exit_date': exit_day,
                       'label_end': exit_record['label_end'] if exit_record else pd.NaT,
                       'label_available_at': (exit_record['label_available_at']
                                              if exit_record else pd.NaT),
                       'entry_ask1_price': ask, 'exit_bid1_price': bid,
                       'gross_quote_return': gross, 'execution_verified': False,
                       'entry_snapshot_received_at': signal_time,
                       'exit_snapshot_received_at': exit_signal,
                       'depth_unit': entry_snapshot.depth_unit}
                for feature in FEATURE_COLUMNS:
                    row[feature] = pd.to_numeric(pd.Series([record[feature]]),
                                                 errors='coerce').iloc[0]
                rows.append(row)
    panel = pd.DataFrame(rows)
    if not panel.empty:
        panel.attrs.update({
            'label_definition': 'T+1 same-tail snapshot bid1 / entry ask1 - 1',
            'execution_verified': False,
            'costs_applied': False,
            'notice': '报价侧代理；未验证盘口数量单位、排队、部分成交或费用，禁止作为净收益。',
        })
    return panel


def summarize_t1_quote_panel(panel):
    """Summarize collection completeness without turning quote proxies into PnL."""
    if not isinstance(panel, pd.DataFrame):
        raise ValueError('前向面板必须是 DataFrame')
    if panel.empty:
        return {'rows': 0, 'entry_days': 0, 'mature_rows': 0,
                'incomplete_rows': 0, 'feature_coverage': {},
                'execution_verified': False, 'costs_applied': False}
    required = {'signal_time', 'label_available_at', 'gross_quote_return', *FEATURE_COLUMNS}
    if not required <= set(panel.columns):
        raise ValueError('前向面板字段不完整')
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    if signal.isna().any():
        raise ValueError('前向面板信号时间无效')
    mature = panel['label_available_at'].notna() & panel['gross_quote_return'].notna()
    coverage = {feature: float(pd.to_numeric(panel[feature], errors='coerce').notna().mean())
                for feature in FEATURE_COLUMNS}
    return {'rows': int(len(panel)), 'entry_days': int(signal.dt.date.nunique()),
            'mature_rows': int(mature.sum()), 'incomplete_rows': int((~mature).sum()),
            'feature_coverage': coverage, 'execution_verified': False,
            'costs_applied': False,
            'notice': 'gross_quote_return 仅为买一/卖一报价侧代理，不是可验收净收益。'}
