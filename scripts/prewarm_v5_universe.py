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
    parser.add_argument('--status-db', default=os.path.join(
        PROJECT_ROOT, 'data', 'cache', 'universe_status_v5.db'))
    # 2026-12-07：盘后/夜间也要能补采（--time-mode nightly 用）。
    # 白天窗口的意义是「快照必须是当日且新鲜的」——那条约束由
    # core.v5_universe_cache.read_universe(max_age_seconds=1800) 在读取侧执行，
    # 采集侧再挡一次只会让盘后补采这件事物理上做不到，于是每天的开盘前
    # 只能现场采（85~143 秒），碰上 akshare 抖动当天就没有正式推荐。
    parser.add_argument('--allow-any-time', action='store_true',
                        help='跳过 09:00~14:57 窗口限制，允许盘后/夜间补采（夜间 3 分钟约 97 秒/18 段）')
    args = parser.parse_args()
    from core.data_engine import DataEngine, close_thread_conns
    from core.trading_calendar import beijing_now, is_trading_day_readonly
    from core.pit_universe_store import append_observed_statuses
    from core.v5_universe_cache import append_universe
    from scripts.prewarm_v5_kline import fetch_current_roster
    start = beijing_now()
    if is_trading_day_readonly(start.date()) is not True:
        raise RuntimeError('仅在交易日采集股票池')
    if not args.allow_any_time and not time(9) <= start.time() < time(14, 57):
        raise RuntimeError('仅在交易日09:00至14:57采集股票池')
    try:
        engine = DataEngine(initialize_legacy=False)
        roster = fetch_current_roster(engine)
        codes = [row['code'] for row in roster if not row['st'] and not row['delisting']]
        observed = beijing_now()
        if observed.date() != start.date():
            raise RuntimeError('股票池采集完成时已跨日')
        if not args.allow_any_time and observed.time() >= time(14, 57):
            raise RuntimeError('股票池采集完成时已超过窗口')
        source = 'akshare_stock_info_a_code_name'
        status_snapshot = append_observed_statuses(
            args.status_db, roster, observed_at=observed, source=source)
        snapshot = append_universe(args.db, codes, observed_at=observed, source=source)
        print(f'股票池快照 {snapshot}：{len(codes)} 只；状态快照 {status_snapshot}：'
              f'{len(roster)} 只；完成时间 {observed.isoformat()}')
    finally:
        close_thread_conns()


if __name__ == '__main__':
    main()
