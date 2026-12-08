#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""在真实面板上跑一遍权重规格轮换，输出 advisory 提案（JSON + Markdown）。

用法::

    python scripts/run_spec_rotation.py --start 2024-10-01 --end 2026-12-04
    python scripts/run_spec_rotation.py --top-n 3 --out data/reports

退出码：0=已产出提案（keep 或 propose_promotion 都算完成）；2=参数/环境错误。

本脚本**不会**写 data/weights/v1.json。提案只能由人工复核后手动落地。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.oos_validator import OOSValidator  # noqa: E402
from core.spec_rotation_v5 import (  # noqa: E402
    CANDIDATE_SPECS, DEFAULT_TOP_N, INCUMBENT, build_proposal,
    evaluate_specs, decide, render_proposal_markdown, write_proposal,
)


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description='权重规格轮换提案（advisory）')
    parser.add_argument('--start', required=True, help='面板起始日 YYYY-MM-DD')
    parser.add_argument('--end', required=True, help='面板结束日 YYYY-MM-DD')
    parser.add_argument('--top-n', type=int, default=DEFAULT_TOP_N, help='每日取票数')
    parser.add_argument('--min-days', type=int, default=60, help='判据要求的最少交易日')
    parser.add_argument('--out', default=os.path.join(ROOT, 'data', 'reports'),
                        help='提案目录')
    parser.add_argument('--seed', type=int, default=0, help='bootstrap 随机种子')
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.top_n < 1:
        print('[error] --top-n 必须是正整数')
        return 2
    print('[info] 候选规格：' + ', '.join(sorted(CANDIDATE_SPECS)))
    validator = OOSValidator()
    print('[info] 构造面板 {} → {} ...'.format(args.start, args.end), flush=True)
    panel = validator.build_panel(args.start, args.end, factors=None)
    if panel is None or len(panel) == 0:
        print('[error] 面板为空，无法评分')
        return 2
    print('[info] 面板 {} 行 / {} 天'.format(
        len(panel), panel['date'].nunique()), flush=True)

    evaluations = evaluate_specs(panel, top_n=args.top_n, seed=args.seed)
    decision = decide(evaluations, incumbent=INCUMBENT, min_days=args.min_days)
    series = evaluations.pop('series', None) or {}
    incumbent_series = series.get(INCUMBENT)
    span = None
    if incumbent_series is not None and len(incumbent_series):
        span = (str(incumbent_series.index.min().date()) + ' -> '
                + str(incumbent_series.index.max().date()))
    proposal = build_proposal(evaluations, decision, oos_start=args.start,
                              oos_end=args.end, top_n=args.top_n)
    if span:
        proposal['series_span'] = span
    if incumbent_series is not None and len(incumbent_series):
        proposal['series_observations'] = int(len(incumbent_series))
    json_path, md_path = write_proposal(proposal, args.out)
    print('[result] 决定：{}'.format(decision.get('action')))
    if decision.get('candidate'):
        print('[result] 候选：{}'.format(decision.get('candidate')))
    for row in proposal.get('specs') or []:
        stats = row.get('stats') or {}
        vs_base = row.get('vs_baseline') or {}
        vs_inc = row.get('vs_incumbent') or {}
        print('[spec] {:<16} n={:<4} 日均 {:+.4f}%  t={:+.2f}  vs基准 {:+.4f}  vs在任 {}'.format(
            row.get('name'), stats.get('n_days') or 0,
            stats.get('mean_daily_pct') or 0.0, stats.get('t_stat') or 0.0,
            vs_base.get('mean_daily_difference') or 0.0,
            ('—' if not vs_inc else '{:+.4f}'.format(vs_inc.get('ci_low') or 0.0))))
    print('[note] 本脚本不写 data/weights/v1.json；提案需人工复核')
    print('[out] ' + json_path)
    print('[out] ' + md_path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())