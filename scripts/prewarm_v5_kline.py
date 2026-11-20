"""Prewarm source-labelled V5 daily-bar snapshots before the tail session.

This command performs network reads and writes only the dedicated V5 cache.
It does not change the scheduler or generate recommendations.
"""
import logging
import os
import sys
import time as clock
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import time, timedelta

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
logger = logging.getLogger(__name__)


def factor_history_ready(bars, source):
    from core.data_quality_monitor import DataQualityMonitor
    if source != 'eastmoney' or bars is None:
        return False
    candidate = bars.copy()
    candidate.attrs['v5_provenance'] = {'amount_unit': 'CNY'}
    return DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': candidate}]) is None


def fetch_current_codes(engine):
    import akshare as ak
    listed = ak.stock_info_a_code_name()
    codes = []
    for row in listed.to_dict('records'):
        code = str(row.get('code', '')).zfill(6)
        name = str(row.get('code_name', ''))
        if ('ST' not in name and '退' not in name and
                code.startswith(engine.SH_PREFIXES + engine.SZ_PREFIXES)):
            codes.append(code)
    return codes


def prewarm(codes, fetch_one, now, workers=4):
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
                code = active.pop(future)
                try:
                    if future.result():
                        success += 1
                    else:
                        failures += 1
                except Exception as exc:
                    logger.warning('预热失败 %s: %s', code, str(exc)[:120])
                    failures += 1
    return success, failures, len(codes) - submitted


def main():
    from core.data_engine import DataEngine, close_thread_conns
    from core.data_quality_monitor import DataQualityMonitor
    from core.trading_calendar import beijing_now, is_trading_day_readonly
    from core.v5_kline_cache import append_snapshot, read_snapshot
    from core.v5_universe_cache import append_universe
    now = beijing_now()
    if is_trading_day_readonly(now.date()) is not True or not time(9) <= now.time() < time(14, 40):
        raise RuntimeError('仅在交易日09:00至14:40前预热')
    try:
        engine = DataEngine(initialize_legacy=False)
        codes = fetch_current_codes(engine)
        if not codes:
            raise RuntimeError('股票池不可用')
        append_universe(os.path.join(PROJECT_ROOT, 'data', 'cache', 'universe_v5.db'), codes,
                        observed_at=beijing_now(), source='akshare_stock_info_a_code_name')
        required = engine._required_kline_date(now.date().isoformat())
        if required is None:
            raise RuntimeError('无法确定最近完整交易日')
        start = (now.date() - timedelta(days=200)).isoformat()

        def fetch_one(code):
            import pandas as pd
            cached = read_snapshot(engine._v5_kline_cache_path, code, as_of=beijing_now(),
                                   required_date=required, start_date=start, source='eastmoney')
            if cached is not None and DataQualityMonitor.amount_factor_coverage_reason([{'kline_df': cached}]) is None:
                return True
            bars = None
            source = None
            for source, fetcher in (('eastmoney', engine._fetch_kline_eastmoney_raw),
                                    ('sina', engine._fetch_kline_sina)):
                for attempt in range(2):
                    if beijing_now().time() >= time(14, 40):
                        return False
                    bars = fetcher(code, start, required.isoformat())
                    if bars is not None and not bars.empty:
                        break
                    if attempt == 0:
                        clock.sleep(0.5)
                if bars is not None and not bars.empty:
                    break
            if bars is None or bars.empty:
                return False
            dates = pd.to_datetime(bars['date'], errors='coerce')
            bars = bars[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(required))]
            if len(bars) < 30:
                return False
            append_snapshot(engine._v5_kline_cache_path, code, bars, source=source,
                            retrieved_at=beijing_now(), required_date=required)
            # A nonempty Eastmoney response can still have incomplete or bad
            # turnover. Count it ready only when the actual factor window passes.
            return factor_history_ready(bars, source)

        success, failed, remaining = prewarm(codes, fetch_one, beijing_now)
        print(f'V5 日线预热：成功 {success}，失败 {failed}，未处理 {remaining}，总数 {len(codes)}')
        return 0 if failed == 0 and remaining == 0 else 1
    finally:
        close_thread_conns()


if __name__ == '__main__':
    sys.exit(main())
