"""Capture today's current stock universe in a dedicated cache; no orders."""
import argparse
import os
import sys
from datetime import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.path.join(PROJECT_ROOT, 'data', 'cache', 'universe_v5.db'))
    args = parser.parse_args()
    from core.data_engine import DataEngine, close_thread_conns
    from core.trading_calendar import beijing_now, is_trading_day_readonly
    from core.v5_universe_cache import append_universe
    from scripts.prewarm_v5_kline import fetch_current_codes
    start = beijing_now()
    if is_trading_day_readonly(start.date()) is not True or not time(9) <= start.time() < time(14, 57):
        raise RuntimeError('仅在交易日09:00至14:57采集股票池')
    try:
        engine = DataEngine(initialize_legacy=False)
        codes = fetch_current_codes(engine)
        observed = beijing_now()
        if observed.date() != start.date() or observed.time() >= time(14, 57):
            raise RuntimeError('股票池采集完成时已超过窗口')
        snapshot = append_universe(args.db, codes, observed_at=observed,
                                   source='akshare_stock_info_a_code_name')
        print(f'股票池快照 {snapshot}：{len(codes)} 只，完成时间 {observed.isoformat()}')
    finally:
        close_thread_conns()


if __name__ == '__main__':
    main()
