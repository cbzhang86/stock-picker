#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按真实持有期（hold4）验收选股规格，落盘 JSON + Markdown。

用法::

    python scripts/run_hold4_acceptance.py --start 2024-10-01 --end 2026-12-04
    python scripts/run_hold4_acceptance.py --top-n 3 --out data/reports

退出码：0=门禁通过；1=门禁未通过（证据仍会落盘）；2=参数/环境错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.hold4_acceptance_v5 import (  # noqa: E402
    DEFAULT_MIN_DAYS, DEFAULT_TOP_N, PROXY_KEYS, evaluate_hold4_acceptance,
    load_latest_report, should_rerun, write_report,
)
from core.oos_validator import OOSValidator  # noqa: E402
from core.scoring_model import ScoringModel  # noqa: E402
from core.trading_calendar import is_trading_day_readonly  # noqa: E402


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description='hold4 样本外验收（尾盘产品口径）')
    parser.add_argument('--start', required=True, help='样本外起始交易日 YYYY-MM-DD')
    parser.add_argument('--end', required=True, help='样本外结束交易日 YYYY-MM-DD')
    parser.add_argument('--top-n', type=int, default=DEFAULT_TOP_N, help='每日取票数')
    parser.add_argument('--min-days', type=int, default=DEFAULT_MIN_DAYS, help='最少交易日')
    parser.add_argument('--out', default=os.path.join(ROOT, 'data', 'reports'),
                        help='报告目录')
    parser.add_argument('--weights', default=None,
                        help='权重文件；默认按 ScoringModel 读取生产权重')
    parser.add_argument('--seed', type=int, default=0, help='bootstrap 随机种子')
    parser.add_argument('--force', action='store_true', help='忽略"最近已跑过"的短路')
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    latest = load_latest_report(args.out)
    rerun, why = should_rerun(latest)
    if not args.force and not rerun:
        print('[skip] ' + why)
        gate = (latest or {}).get('gate') or {}
        return 0 if gate.get('passed') else 1

    if args.weights:
        if not os.path.exists(args.weights):
            print('[error] 找不到权重文件：' + args.weights)
            return 2
        with open(args.weights, 'r', encoding='utf-8') as stream:
            payload = json.load(stream)
        short = payload.get('short') if isinstance(payload.get('short'), dict) else payload
    else:
        short = ScoringModel().get_weights('short')
    weights = {key: short.get(key, 0.0) for key in PROXY_KEYS}
    print('[info] 权重（PROXY 七因子）：' + json.dumps(weights, sort_keys=True))

    validator = OOSValidator()
    print('[info] 构造面板 {} → {} ...'.format(args.start, args.end), flush=True)
    panel = validator.build_panel(args.start, args.end, factors=None)
    print('[info] 面板 {} 行 / {} 天'.format(
        len(panel), panel['date'].nunique()), flush=True)

    report = evaluate_hold4_acceptance(
        panel,
        weights=weights,
        top_n=args.top_n,
        min_days=args.min_days,
        seed=args.seed,
        is_trading_day=is_trading_day_readonly,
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
    print('[result] 门禁：{}  {}'.format(
        '通过' if gate.get('passed') else '未通过',
        '；'.join(gate.get('reasons') or [])))
    print('[out] ' + json_path)
    print('[out] ' + md_path)
    return 0 if gate.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
