"""Prewarm source-labelled daily bars before the 14:50 decision path.

BaoStock 0.9.4 exposes a full-market daily endpoint. A one-off after-close
bootstrap downloads at least 30 completed sessions; normal trading-day runs
then fetch only the latest completed session and extend the immutable cache.
No recommendation or order is generated here.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from concurrent.futures import (FIRST_COMPLETED, ProcessPoolExecutor,
                                ThreadPoolExecutor, as_completed, wait)
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
logger = logging.getLogger(__name__)

BAOSTOCK_FIELDS = [
    'date', 'code', 'open', 'high', 'low', 'close', 'preclose', 'volume',
    'amount', 'adjustflag', 'turn', 'tradestatus', 'pctChg', 'peTTM',
    'pbMRQ', 'psTTM', 'pcfNcfTTM', 'isST',
]
BAOSTOCK_CODE_FIELDS = [
    'date', 'code', 'open', 'high', 'low', 'close', 'volume', 'amount',
    'adjustflag', 'tradestatus',
]


def factor_history_ready(bars, source):
    from core.data_quality_monitor import DataQualityMonitor
    from core.v5_kline_cache import SOURCE_UNITS
    if source not in SOURCE_UNITS or bars is None:
        return False
    candidate = bars.copy()
    volume_unit, amount_unit = SOURCE_UNITS[source]
    candidate.attrs['v5_provenance'] = {
        'source': source, 'volume_unit': volume_unit,
        'amount_unit': amount_unit}
    return DataQualityMonitor.amount_factor_coverage_reason(
        [{'kline_df': candidate}]) is None


def fetch_current_roster(engine):
    import akshare as ak
    listed = ak.stock_info_a_code_name()
    roster = []
    for row in listed.to_dict('records'):
        code = str(row.get('code', '')).zfill(6)
        name = str(row.get('code_name', '')).strip()
        if code.startswith(engine.SH_PREFIXES + engine.SZ_PREFIXES) and name:
            upper = name.upper()
            roster.append({'code': code, 'name': name, 'listed': True,
                           'st': 'ST' in upper, 'suspended': None,
                           'delisting': '退' in name})
    if not roster or len({row['code'] for row in roster}) != len(roster):
        raise ValueError('当前股票名册为空或证券重复')
    return roster


def fetch_current_codes(engine):
    return [row['code'] for row in fetch_current_roster(engine)
            if not row['st'] and not row['delisting']]


def prewarm(codes, fetch_one, now, workers=4):
    """Legacy bounded worker helper retained for unit and recovery tooling."""
    success = failures = 0
    if not 1 <= workers <= 8:
        raise ValueError('并发数必须在1至8之间')
    submitted = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        active = {}
        while active or (submitted < len(codes) and now().time() < time(14, 40)):
            while submitted < len(codes) and len(active) < workers and now().time() < time(14, 40):
                code = codes[submitted]
                active[pool.submit(fetch_one, code)] = code
                submitted += 1
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                active.pop(future)
                try:
                    if future.result():
                        success += 1
                    else:
                        failures += 1
                except Exception as exc:
                    logger.warning('预热失败: %s', str(exc)[:120])
                    failures += 1
    return success, failures, len(codes) - submitted


def _parse_bulk_rows(rows, expected_date, wanted_codes):
    parsed = {}
    for raw in rows:
        if len(raw) != len(BAOSTOCK_FIELDS):
            raise ValueError('BaoStock 全市场日线字段数量异常')
        row = dict(zip(BAOSTOCK_FIELDS, raw))
        code_raw = str(row['code'])
        if not code_raw.startswith(('sh.', 'sz.')):
            continue
        code = code_raw[3:].zfill(6)
        if code not in wanted_codes:
            continue
        if row['date'] != expected_date.isoformat() or row['adjustflag'] != '3':
            raise ValueError('BaoStock 日线日期或复权口径异常')
        if code in parsed:
            raise ValueError('BaoStock 全市场日线证券重复')
        try:
            parsed[code] = {
                'date': expected_date.isoformat(), 'open': float(row['open']),
                'high': float(row['high']), 'low': float(row['low']),
                'close': float(row['close']), 'volume': float(row['volume']),
                'amount': float(row['amount'])}
        except (TypeError, ValueError) as exc:
            raise ValueError(f'BaoStock 日线数值无效: {code}') from exc
    return parsed


def fetch_baostock_market_days(days, codes, *, baostock_module=None):
    """Fetch completed full-market sessions under one BaoStock login."""
    if not days or not codes:
        raise ValueError('BaoStock 批量预热日期或证券为空')
    if baostock_module is None:
        import baostock as baostock_module
    if not hasattr(baostock_module, 'query_daily_history_k_AStock'):
        raise RuntimeError('需要 baostock>=0.9.4 的全市场日线接口')
    from core.baostock_rows import read_complete_rows
    login = baostock_module.login()
    if login.error_code != '0':
        raise RuntimeError('BaoStock 登录失败: ' + login.error_msg)
    by_code = {code: [] for code in codes}
    day_counts = {}
    try:
        for session_day in days:
            print(json.dumps({'event': 'baostock_market_day_start',
                              'date': session_day.isoformat()},
                             ensure_ascii=False, sort_keys=True), flush=True)
            result = baostock_module.query_daily_history_k_AStock(
                date=session_day.isoformat())
            rows = read_complete_rows(result)
            parsed = _parse_bulk_rows(rows, session_day, set(codes))
            day_counts[session_day.isoformat()] = len(parsed)
            if len(parsed) < max(1, int(len(codes) * 0.75)):
                raise RuntimeError(
                    f'BaoStock 全市场日线覆盖不足: {session_day} '
                    f'{len(parsed)}/{len(codes)}')
            for code, row in parsed.items():
                by_code[code].append(row)
            print(json.dumps({'event': 'baostock_market_day_complete',
                              'date': session_day.isoformat(),
                              'rows': len(parsed)},
                             ensure_ascii=False, sort_keys=True), flush=True)
    finally:
        baostock_module.logout()
    return by_code, day_counts


def _parse_code_rows(rows, wanted_days, expected_code):
    parsed = []
    for raw in rows:
        if len(raw) != len(BAOSTOCK_CODE_FIELDS):
            raise ValueError('BaoStock 个股日线字段数量异常')
        row = dict(zip(BAOSTOCK_CODE_FIELDS, raw))
        code_raw = str(row['code'])
        code = code_raw[3:].zfill(6) if code_raw.startswith(('sh.', 'sz.')) else ''
        if code != expected_code or row['adjustflag'] != '3':
            raise ValueError('BaoStock 个股代码或复权口径异常')
        if row['date'] not in wanted_days:
            continue
        try:
            parsed.append({
                'date': row['date'], 'open': float(row['open']),
                'high': float(row['high']), 'low': float(row['low']),
                'close': float(row['close']), 'volume': float(row['volume']),
                'amount': float(row['amount'])})
        except (TypeError, ValueError) as exc:
            raise ValueError(f'BaoStock 个股日线数值无效: {code}') from exc
    if len({row['date'] for row in parsed}) != len(parsed):
        raise ValueError(f'BaoStock 个股日线日期重复: {expected_code}')
    return parsed


def _fetch_baostock_code_chunk(payload):
    """Process-isolated BaoStock connection for a code chunk."""
    codes, day_strings = payload
    import baostock as bs
    from core.baostock_rows import read_complete_rows
    login = bs.login()
    if login.error_code != '0':
        return {}, [(code, 'BaoStock 登录失败: ' + login.error_msg)
                    for code in codes]
    start, end, wanted = day_strings[0], day_strings[-1], set(day_strings)
    result, failures = {}, []
    try:
        for index, code in enumerate(codes, 1):
            bs_code = ('sh.' if code.startswith(('600', '601', '603', '605', '688'))
                       else 'sz.') + code
            try:
                query = bs.query_history_k_data_plus(
                    bs_code, ','.join(BAOSTOCK_CODE_FIELDS),
                    start_date=start, end_date=end, frequency='d', adjustflag='3')
                rows = read_complete_rows(query)
                parsed = _parse_code_rows(rows, wanted, code)
                if parsed:
                    result[code] = parsed
            except Exception as exc:
                failures.append((code, str(exc)[:160]))
            if index % 100 == 0:
                print(json.dumps({'event': 'baostock_code_chunk_progress',
                                  'complete': index, 'total': len(codes),
                                  'failures': len(failures)},
                                 ensure_ascii=False, sort_keys=True), flush=True)
    finally:
        bs.logout()
    return result, failures


def fetch_baostock_code_history(days, codes, *, workers=8):
    """Fetch a multi-day bootstrap with independent persistent connections."""
    if not 1 <= workers <= 8 or not days or not codes:
        raise ValueError('BaoStock 个股引导参数无效')
    day_strings = [day.isoformat() for day in days]
    codes = list(codes)
    chunks = [codes[index::workers] for index in range(workers)]
    chunks = [chunk for chunk in chunks if chunk]
    combined, failures = {}, []
    with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
        futures = {pool.submit(_fetch_baostock_code_chunk,
                               (chunk, day_strings)): chunk for chunk in chunks}
        for future in as_completed(futures):
            try:
                rows, failed = future.result()
            except Exception as exc:
                rows = {}
                failed = [(code, str(exc)[:160]) for code in futures[future]]
            overlap = set(combined).intersection(rows)
            if overlap:
                raise ValueError('BaoStock 个股引导证券重复')
            combined.update(rows)
            failures.extend(failed)
            print(json.dumps({'event': 'baostock_code_chunk_complete',
                              'codes_complete': len(combined),
                              'codes_total': len(codes),
                              'failures': len(failures)},
                             ensure_ascii=False, sort_keys=True), flush=True)
    day_counts = {day: sum(any(row['date'] == day for row in rows)
                           for rows in combined.values())
                  for day in day_strings}
    if failures:
        logger.warning('BaoStock 个股引导失败 %d 只，样例: %s',
                       len(failures), failures[:5])
    return combined, day_counts


def _frames_from_rows(rows_by_code, required_date, *, bases=None):
    frames = {}
    bases = bases or {}
    for code, new_rows in rows_by_code.items():
        parts = []
        if code in bases and bases[code] is not None and not bases[code].empty:
            parts.append(bases[code].loc[:, [
                'date', 'open', 'high', 'low', 'close', 'volume', 'amount']])
        if new_rows:
            parts.append(pd.DataFrame(new_rows))
        if not parts:
            continue
        frame = pd.concat(parts, ignore_index=True)
        frame['date'] = pd.to_datetime(frame['date'], errors='raise')
        frame = (frame.drop_duplicates('date', keep='last').sort_values('date')
                 .tail(60).reset_index(drop=True))
        if not frame.empty and frame['date'].max().date() == required_date:
            frames[code] = frame
    return frames


def warm_bulk_cache(path, codes, required_date, retrieved_at, *,
                    bootstrap_sessions=0, minimum_coverage=0.80,
                    fetch_days=fetch_baostock_market_days):
    """Build or increment the BaoStock full-market immutable cache."""
    from core.trading_calendar import last_trading_day_readonly, trading_days
    from core.v5_kline_cache import append_snapshots, read_snapshots
    codes = sorted(set(str(code).zfill(6) for code in codes))
    if (not codes or not isinstance(required_date, date) or
            not isinstance(retrieved_at, datetime) or retrieved_at.tzinfo is not None or
            not 0 < minimum_coverage <= 1):
        raise ValueError('批量日线预热参数无效')
    start = required_date - timedelta(days=220)
    sessions = trading_days(start, required_date)
    if not sessions or required_date.isoformat() not in sessions:
        raise RuntimeError('交易日历不能覆盖日线预热区间')

    existing = read_snapshots(
        path, as_of=retrieved_at, required_date=required_date,
        start_date=start.isoformat(), source='baostock')
    existing_ready = sum(factor_history_ready(frame, 'baostock')
                         for frame in existing.values())
    target = max(1, math.ceil(len(codes) * minimum_coverage))
    if existing_ready >= target:
        return {'status': 'already_ready', 'required_date': required_date.isoformat(),
                'codes': len(codes), 'ready': existing_ready,
                'coverage': existing_ready / len(codes), 'sessions_fetched': 0,
                'written': 0}

    bases = {}
    if bootstrap_sessions:
        if bootstrap_sessions < 30:
            raise ValueError('首次引导至少需要30个交易日')
        fetch_dates = [date.fromisoformat(value)
                       for value in sessions[-bootstrap_sessions:]]
    else:
        previous = last_trading_day_readonly(required_date - timedelta(days=1))
        if previous is None:
            raise RuntimeError('无法确定上一完整交易日')
        bases = read_snapshots(
            path, as_of=retrieved_at, required_date=previous,
            start_date=start.isoformat(), source='baostock')
        base_ready = sum(len(frame) >= 29 for frame in bases.values())
        if base_ready < target:
            raise RuntimeError(
                f'BaoStock 日线基础快照不足: {base_ready}/{len(codes)}，'
                '需先在盘后执行 --bootstrap-sessions 35')
        fetch_dates = [required_date]

    rows_by_code, day_counts = fetch_days(fetch_dates, codes)
    frames = _frames_from_rows(rows_by_code, required_date, bases=bases)
    if len(frames) < target:
        raise RuntimeError(f'可写日线快照覆盖不足: {len(frames)}/{len(codes)}')
    append_snapshots(path, frames, source='baostock',
                     retrieved_at=retrieved_at, required_date=required_date)
    ready = sum(factor_history_ready(frame, 'baostock')
                for frame in frames.values())
    return {'status': 'written', 'required_date': required_date.isoformat(),
            'codes': len(codes), 'ready': ready,
            'coverage': ready / len(codes),
            'sessions_fetched': len(fetch_dates), 'written': len(frames),
            'day_counts': day_counts}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'v5_kline_cache.db'))
    parser.add_argument('--universe-db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'universe_v5.db'))
    parser.add_argument('--bootstrap-sessions', type=int, default=0)
    parser.add_argument('--bootstrap-transport', choices=('bulk', 'per-code'),
                        default='bulk')
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--required-date')
    args = parser.parse_args(argv)
    from core.data_engine import DataEngine, close_thread_conns
    from core.trading_calendar import beijing_now, is_trading_day_readonly
    from core.v5_universe_cache import read_universe
    now = beijing_now().replace(tzinfo=None)
    if time(14, 45) <= now.time() < time(15):
        raise RuntimeError('14:45至15:00不执行日线预热')
    try:
        engine = DataEngine(initialize_legacy=False)
        required = (date.fromisoformat(args.required_date) if args.required_date
                    else engine._required_kline_date(now.date().isoformat()))
        if required is None or is_trading_day_readonly(required) is not True:
            raise RuntimeError('最近完整交易日未知')
        if required == now.date() and now.time() < time(15):
            raise RuntimeError('不能盘中采集未完成日线')
        universe = read_universe(args.universe_db, as_of=now,
                                 max_age_seconds=24 * 60 * 60)
        codes = universe['codes'] if universe else fetch_current_codes(engine)
        fetch_days = fetch_baostock_market_days
        if args.bootstrap_sessions and args.bootstrap_transport == 'per-code':
            fetch_days = lambda days, wanted: fetch_baostock_code_history(
                days, wanted, workers=args.workers)
        result = warm_bulk_cache(
            args.db, codes, required, now,
            bootstrap_sessions=args.bootstrap_sessions, fetch_days=fetch_days)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result['coverage'] >= 0.80 else 1
    finally:
        close_thread_conns()


if __name__ == '__main__':
    raise SystemExit(main())
