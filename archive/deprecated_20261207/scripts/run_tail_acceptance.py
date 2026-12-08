#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按产品口径（T 日尾盘买、T+1 开盘卖）验收低流动性带 + 缩量规则。

用法::

    python scripts/run_tail_acceptance.py --start 2024-10-01 --end 2026-12-04
    python scripts/run_tail_acceptance.py --band 0.20 --top-n 1

退出码：0=门禁通过；1=门禁未通过（证据仍落盘）；2=参数/环境错误。
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.oos_validator import OOSValidator  # noqa: E402
from core.tail_acceptance_v5 import (  # noqa: E402
    BAND_CANDIDATES, DEFAULT_BAND, DEFAULT_MIN_BAND, DEFAULT_MIN_DAYS, DEFAULT_RANK_BY,
    DEFAULT_TOP_N, POOL_MIN_AGE, RANK_KEYS, evaluate_tail_acceptance, load_latest_report,
    pool_config, pool_note, should_rerun, write_report,
)
from core.trading_calendar import (  # noqa: E402
    cached_trading_days_readonly, is_trading_day_readonly,
)


def _warmup_start(start, warmup):
    """把面板起点前移 warmup 个交易日。

    生产池要求「上市 >= 80 个交易日」，而验收面板只能数到**本面板内**的 bar：
    不前移预热窗口，前 80 个交易日会把整池判成新股，池空、样本全废。
    """
    days = int(warmup)
    if days <= 0:
        return start
    import datetime as _dt
    anchor = _dt.date.fromisoformat(str(start)) - _dt.timedelta(days=days * 2 + 30)
    calendar = list(cached_trading_days_readonly(anchor.isoformat(), str(start)) or [])
    if len(calendar) < days:
        return anchor.isoformat()
    return str(calendar[-days])


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description='尾盘产品样本外验收（隔夜口径）')
    parser.add_argument('--start', required=True, help='样本外起始交易日 YYYY-MM-DD')
    parser.add_argument('--end', required=True, help='样本外结束交易日 YYYY-MM-DD')
    parser.add_argument('--band', type=float, default=DEFAULT_BAND, help='默认带宽（分位）')
    parser.add_argument('--top-n', type=int, default=DEFAULT_TOP_N, help='带内取票数')
    parser.add_argument('--min-band', type=int, default=DEFAULT_MIN_BAND,
                        help='带内少于该只数就当日不出手')
    parser.add_argument('--rank-by', choices=list(RANK_KEYS), default=DEFAULT_RANK_BY,
                        help='带内排序键：vr=量比最小（生产口径，默认）；score=加权分数最高')
    parser.add_argument('--score-lag', type=int, default=0,
                        help='分数只用 T-lag 及更早的日线（14:50 决策口径；0=用当日收盘）')
    parser.add_argument('--min-days', type=int, default=DEFAULT_MIN_DAYS, help='最少交易日')
    parser.add_argument('--out', default=os.path.join(ROOT, 'data', 'reports'),
                        help='报告目录')
    parser.add_argument('--seed', type=int, default=0, help='bootstrap 随机种子')
    parser.add_argument('--warmup', type=int, default=POOL_MIN_AGE,
                        help='面板前移的预热交易日数（池要求上市 >= 80 日），默认 80')
    parser.add_argument('--min-age', type=float, default=None, help='覆盖池：最少上市交易日')
    parser.add_argument('--min-amt20', type=float, default=None,
                        help='覆盖池：20 日均额下限（元），默认 5e7')
    parser.add_argument('--min-price', type=float, default=None, help='覆盖池：股价下限，默认 2.0')
    parser.add_argument('--pool-min-size', type=int, default=None,
                        help='覆盖池：每日池内最少只数，默认 300')
    parser.add_argument('--point-in-time-reviewed', action='store_true',
                        help='已人工复核 14:50 快照与收盘量的重叠差异，允许置 True')
    parser.add_argument('--no-timing-gate', action='store_true',
                        help='关闭择时闸门（纯选股口径，闸门关闭日也算进序列）')
    parser.add_argument('--force', action='store_true', help='忽略最近已跑过的短路')
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    latest = load_latest_report(args.out)
    rerun, why = should_rerun(latest)
    if not args.force and not rerun:
        print('[skip] ' + why)
        gate = (latest or {}).get('gate') or {}
        return 0 if gate.get('passed') else 1

    overrides = {}
    if args.min_age is not None:
        overrides['min_age'] = float(args.min_age)
    if args.min_amt20 is not None:
        overrides['min_amt20'] = float(args.min_amt20)
    if args.min_price is not None:
        overrides['min_price'] = float(args.min_price)
    if args.pool_min_size is not None:
        overrides['min_size'] = int(args.pool_min_size)
    pool = pool_config(overrides or None)

    panel_start = _warmup_start(args.start, args.warmup)
    validator = OOSValidator()
    print('[info] 构造面板 {} -> {}（含 {} 个交易日预热）...'.format(
        panel_start, args.end, args.warmup), flush=True)
    panel = validator.build_panel(panel_start, args.end, factors=None)
    print('[info] 面板 {} 行 / {} 天'.format(len(panel), panel['date'].nunique()),
          flush=True)
    print('[info] 池条件：' + pool_note(pool), flush=True)
    print('[info] 带内排序键：{}（滞后 {} 根）'.format(args.rank_by, args.score_lag),
          flush=True)

    report = evaluate_tail_acceptance(
        panel,
        bands=BAND_CANDIDATES,
        band_pct=args.band,
        top_n=args.top_n,
        min_band=args.min_band,
        min_days=args.min_days,
        seed=args.seed,
        is_trading_day=is_trading_day_readonly,
        point_in_time_verified=bool(args.point_in_time_reviewed),
        oos_start=args.start,
        oos_end=args.end,
        pool=pool,
        timing_gate=not bool(args.no_timing_gate),
        rank_by=args.rank_by,
        score_lag=args.score_lag,
    )
    json_path, md_path = write_report(report, args.out)
    gate = report.get('gate') or {}
    comparison = gate.get('comparison') or {}
    strategy = report.get('strategy') or {}
    baseline = report.get('baseline') or {}
    print('[result] 策略 {:.4f}%/日  基准 {:.4f}%/日  超额 {:.4f}%  CI=[{:.4f}, {:.4f}]'.format(
        strategy.get('mean_daily_pct') or 0.0, baseline.get('mean_daily_pct') or 0.0,
        comparison.get('mean_daily_difference') or 0.0,
        comparison.get('ci_low') or 0.0, comparison.get('ci_high') or 0.0))
    timing = report.get('timing_gate') or {}
    if timing.get('enabled'):
        print('[result] 择时闸门：开 {} 天 / 关 {} 天 / 历史不足 {} 天'.format(
            timing.get('days_open'), timing.get('days_closed'),
            timing.get('days_unknown')))
    print('[result] 排序键：{}（{}）'.format(
        report.get('rank_by'), report.get('rank_note')))
    print('[result] 门禁：{}  {}'.format(
        '通过' if gate.get('passed') else '未通过',
        '；'.join(gate.get('reasons') or [])))
    print('[out] ' + json_path)
    print('[out] ' + md_path)
    return 0 if gate.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
