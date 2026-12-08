"""Collect one genuine Tencent snapshot; configure scheduling separately.

This does not generate recommendations or orders. Data is stored in a new,
separate database; no historical data is synthesized.
"""
import argparse
import math
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)


def store_snapshot(path, frame, received_at, *, universe_snapshot=None,
                   scheduler_run_id=None, decision_eligible=None,
                   require_row_receipts=False, volume_unit='source_native_unknown'):
    required = {'code', 'quote_time', 'price', 'volume', 'amount',
                'bid1_price', 'bid1_qty_raw', 'ask1_price', 'ask1_qty_raw'}
    if frame is None or frame.empty or not required <= set(frame.columns):
        raise ValueError('实时快照为空或字段缺失')
    expected = frame.attrs.get('expected_codes')
    if not isinstance(expected, int) or expected <= 0 or frame['code'].duplicated().any():
        raise ValueError('股票池规模未知或代码重复')
    if universe_snapshot is not None:
        known = universe_snapshot.get('codes') or []
        observed = universe_snapshot.get('observed_at')
        if (len(known) != expected or len(set(known)) != expected or
                not set(frame['code'].astype(str).str.zfill(6)) <= set(known) or
                observed is None or observed.date() != received_at.date() or observed > received_at or
                not universe_snapshot.get('snapshot_id') or not universe_snapshot.get('source')):
            raise ValueError('股票池快照与采集行情不一致')
    if scheduler_run_id is not None and (not isinstance(scheduler_run_id, str) or not scheduler_run_id.strip()):
        raise ValueError('调度运行标识无效')
    if decision_eligible is not None and type(decision_eligible) is not bool:
        raise ValueError('决策时点资格必须为布尔值或空')
    if not isinstance(volume_unit, str) or not volume_unit.strip():
        raise ValueError('成交量单位无效')
    def optional_number(value, label):
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{label} 无法转换为数值') from exc
        return number if math.isfinite(number) else None

    # 2026-12-08 审查（HIGH 溯源失真）：get_all_quotes 在腾讯整批失败时会用
    # 新浪批量接口补回该批（core/data_engine.py 的 _fetch_sina_quotes），此时
    # frame 里的行来自两个上游，而快照头原来硬编码 source='tencent_quote'、
    # amount_unit='CNY_from_10000_CNY' —— 事后无法解释「这批为什么缺量比/换手」。
    # 采信 get_all_quotes 写在 attrs 上的 provider_mix（缺省视为纯腾讯）。
    # 注意：两边口径已对齐（新浪股的 volume 已 ÷100 转手、amount 已是元），
    # 所以只有「溯源」需要分开记，单位仍是同一套。
    provider_mix = str(frame.attrs.get('provider_mix') or 'tencent_quote')
    if provider_mix == 'mixed':
        snapshot_source, amount_unit = 'mixed_tencent_sina', 'CNY_mixed'
    elif provider_mix == 'sina_quote':
        snapshot_source, amount_unit = 'sina_quote', 'CNY'
    else:
        snapshot_source, amount_unit = 'tencent_quote', 'CNY_from_10000_CNY'
    volume_unit_eff = volume_unit

    records = []
    has_row_receipts = 'quote_received_at' in frame.columns
    if require_row_receipts and not has_row_receipts:
        raise ValueError('生产快照缺少逐批接收时间')
    for r in frame.itertuples(index=False):
        row_received = str(getattr(r, 'quote_received_at', '') or received_at.isoformat())
        try:
            row_at = datetime.fromisoformat(row_received)
        except ValueError as exc:
            raise ValueError('行情逐批接收时间无效') from exc
        if row_at.tzinfo is not None or row_at.date() != received_at.date() or row_at > received_at:
            raise ValueError('行情逐批接收时间晚于快照或跨日')
        records.append((received_at.isoformat(), str(r.code).zfill(6), str(r.quote_time),
                        row_received, str(getattr(r, 'name', '') or ''),
                        float(r.price), optional_number(getattr(r, 'pre_close', None), '昨收'),
                        optional_number(getattr(r, 'open', None), '开盘价'),
                        optional_number(getattr(r, 'high', None), '最高价'),
                        optional_number(getattr(r, 'low', None), '最低价'),
                        float(r.volume), float(r.amount),
                        optional_number(getattr(r, 'pct_chg', None), '涨跌幅'),
                        optional_number(getattr(r, 'turnover', None), '换手率'),
                        optional_number(getattr(r, 'volume_ratio', None), '量比'),
                        optional_number(r.bid1_price, '买一价'),
                        optional_number(r.bid1_qty_raw, '买一量'),
                        optional_number(r.ask1_price, '卖一价'),
                        optional_number(r.ask1_qty_raw, '卖一量')))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'intraday_snapshots_v5', 'intraday_quotes_v5', 'intraday_universe_refs_v5'}:
            raise ValueError('只能写入独立的盘中快照数据库')
        conn.execute('''CREATE TABLE IF NOT EXISTS intraday_snapshots_v5 (
            received_at TEXT PRIMARY KEY, source TEXT NOT NULL,
            expected_codes INTEGER NOT NULL, received_codes INTEGER NOT NULL,
            volume_unit TEXT NOT NULL, amount_unit TEXT NOT NULL, depth_unit TEXT NOT NULL,
            scheduler_run_id TEXT, decision_eligible INTEGER)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS intraday_quotes_v5 (
            received_at TEXT NOT NULL, code TEXT NOT NULL, source_time TEXT NOT NULL,
            quote_received_at TEXT, name TEXT, price REAL NOT NULL, pre_close REAL,
            open REAL, high REAL, low REAL, volume REAL NOT NULL, amount REAL NOT NULL,
            pct_chg REAL, turnover REAL, volume_ratio REAL,
            bid1_price REAL, bid1_qty_raw REAL, ask1_price REAL, ask1_qty_raw REAL,
            PRIMARY KEY(received_at,code))''')
        snapshot_columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_snapshots_v5)')}
        quote_columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
        if 'scheduler_run_id' not in snapshot_columns:
            conn.execute('ALTER TABLE intraday_snapshots_v5 ADD COLUMN scheduler_run_id TEXT')
        if 'decision_eligible' not in snapshot_columns:
            conn.execute('ALTER TABLE intraday_snapshots_v5 ADD COLUMN decision_eligible INTEGER')
        if 'quote_received_at' not in quote_columns:
            conn.execute('ALTER TABLE intraday_quotes_v5 ADD COLUMN quote_received_at TEXT')
        for column, kind in (
                ('name', 'TEXT'), ('pre_close', 'REAL'), ('open', 'REAL'),
                ('high', 'REAL'), ('low', 'REAL'), ('pct_chg', 'REAL'),
                ('turnover', 'REAL'), ('volume_ratio', 'REAL')):
            if column not in quote_columns:
                conn.execute(f'ALTER TABLE intraday_quotes_v5 ADD COLUMN {column} {kind}')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_intraday_v5_code_source ON intraday_quotes_v5(code,source_time,received_at)')
        conn.execute('''CREATE TABLE IF NOT EXISTS intraday_universe_refs_v5 (
            received_at TEXT PRIMARY KEY, universe_id TEXT NOT NULL,
            observed_at TEXT NOT NULL, source TEXT NOT NULL)''')
        conn.execute('''INSERT INTO intraday_snapshots_v5
            (received_at,source,expected_codes,received_codes,volume_unit,amount_unit,depth_unit,
             scheduler_run_id,decision_eligible) VALUES (?,?,?,?,?,?,?,?,?)''',
                     (received_at.isoformat(), snapshot_source, expected, len(records),
                      volume_unit_eff, amount_unit, 'source_native_unknown',
                      scheduler_run_id, None if decision_eligible is None else int(decision_eligible)))
        conn.executemany('''INSERT INTO intraday_quotes_v5
            (received_at,code,source_time,quote_received_at,name,price,pre_close,open,high,low,
             volume,amount,pct_chg,turnover,volume_ratio,bid1_price,bid1_qty_raw,ask1_price,ask1_qty_raw)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', records)
        if universe_snapshot is not None:
            conn.execute('INSERT INTO intraday_universe_refs_v5 VALUES (?,?,?,?)',
                         (received_at.isoformat(), universe_snapshot['snapshot_id'],
                          universe_snapshot['observed_at'].isoformat(), universe_snapshot['source']))
    return len(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.path.join(PROJECT_ROOT, 'data', 'cache', 'intraday_quotes_v5.db'))
    parser.add_argument('--universe-db', default=os.path.join(PROJECT_ROOT, 'data', 'cache', 'universe_v5.db'))
    args = parser.parse_args()
    from core.trading_calendar import beijing_now, is_trading_day_readonly
    from core.ashare_session import continuous_session_end
    from core.data_engine import DataEngine, close_thread_conns
    from scripts.prewarm_v5_kline import fetch_current_codes
    from core.v5_universe_cache import append_universe, read_universe
    now = beijing_now()
    deadline = continuous_session_end(now)
    if is_trading_day_readonly(now.date()) is not True or deadline is None:
        raise RuntimeError('仅在交易日连续竞价时段采集')
    try:
        engine = DataEngine(initialize_legacy=False)
        universe = read_universe(args.universe_db, as_of=beijing_now())
        if universe is None:
            codes = fetch_current_codes(engine)
            observed = beijing_now()
            if observed >= deadline:
                raise RuntimeError('股票池采集完成时已超过窗口')
            snapshot_id = append_universe(args.universe_db, codes, observed_at=observed,
                                          source='akshare_stock_info_a_code_name')
            universe = {'codes': codes, 'observed_at': observed,
                        'snapshot_id': snapshot_id, 'source': 'akshare_stock_info_a_code_name'}
        engine._all_codes = universe['codes']
        frame = engine.get_all_quotes()
        received = beijing_now()
        if received.date() != now.date() or received >= deadline:
            raise RuntimeError('采集完成时已超过窗口')
        print('已记录真实快照行数:', store_snapshot(args.db, frame, received, universe_snapshot=universe))
    finally:
        close_thread_conns()


if __name__ == '__main__':
    main()
