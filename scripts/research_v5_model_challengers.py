"""Compare frozen G, ablations and ML challengers on one proxy OOS block.

This command is deliberately research-only.  Its daily-close panel cannot
prove 14:50 performance and every report is stamped ``release_eligible=false``.
It is useful for rejecting weak algorithms before scarce genuine tail-session
samples are spent on them.  It never changes production weights.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.model_challengers_v5 import (  # noqa: E402
    FROZEN_G_WEIGHTS_V1,
    evaluate_challengers,
    fit_challengers,
)
from core.oos_validator import OOSValidator, RET_HOLD1D  # noqa: E402
from core.trading_calendar import next_trading_day  # noqa: E402


def _load_production_g(root: Path):
    raw = json.loads((root / 'data' / 'weights' / 'v1.json').read_text(encoding='utf-8'))
    weights = raw.get('short') if isinstance(raw, dict) else None
    if not isinstance(weights, dict):
        raise ValueError('生产 G 权重不可读')
    active = {key: float(value) for key, value in weights.items() if float(value) > 0}
    if active != FROZEN_G_WEIGHTS_V1:
        raise ValueError('生产 G 已与冻结研究基准漂移，必须先版本化新基准')
    return weights


def _next_session_times(dates):
    mapping = {}
    for value in pd.to_datetime(pd.Series(dates), errors='coerce').dt.date.unique():
        nxt = next_trading_day(value)
        if nxt is None:
            raise ValueError(f'无法确定 {value} 的下一交易日')
        mapping[value] = datetime.combine(nxt, time(15, 0))
    return mapping


def build_daily_proxy_panel(root, start, end, features, *, max_codes=None):
    """Build an explicitly after-close proxy panel; never label it 14:50."""
    validator = OOSValidator(str(root))
    raw = validator.build_panel(start, end, factors=features, max_codes=max_codes)
    available_features = [name for name in features
                          if name in raw and not raw[name].isna().all()]
    excluded = [name for name in features if name not in available_features]
    if not available_features:
        raise ValueError('代理面板没有可用挑战者特征')
    dates = pd.to_datetime(raw['date'], errors='coerce')
    if dates.isna().any():
        raise ValueError('代理面板日期无效')
    label_times = _next_session_times(dates)
    panel = raw.loc[:, ['code', 'date', RET_HOLD1D, *available_features]].copy()
    panel['signal_time'] = dates.map(lambda value: datetime.combine(value.date(), time(15, 0)))
    panel['feature_available_at'] = panel['signal_time']
    panel['label_end'] = dates.dt.date.map(label_times)
    panel['label_available_at'] = panel['label_end']
    panel['net_return'] = pd.to_numeric(panel[RET_HOLD1D], errors='coerce') / 100.0
    panel = panel[np.isfinite(panel['net_return']) & panel['label_end'].notna()].copy()
    panel['code'] = panel['code'].astype(str).str.zfill(6)
    panel = panel.drop(columns=['date', RET_HOLD1D]).reset_index(drop=True)
    return panel, available_features, excluded


def _training_available_features(panel, features, train_end):
    """Choose feature availability from mature training rows only, never test data."""
    cutoff = pd.Timestamp(train_end)
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    available = pd.to_datetime(panel['label_available_at'], errors='coerce')
    training = (signal < cutoff) & (available < cutoff)
    if not training.any():
        raise ValueError('训练截止日前没有成熟标签')
    usable = [name for name in features if not panel.loc[training, name].isna().all()]
    excluded = [name for name in features if name not in usable]
    if not usable:
        raise ValueError('训练段全部特征缺失')
    return usable, excluded


def run_research(*, root, start, end, train_end, test_start, test_end,
                 features, top_n=3, max_codes=None, include_lightgbm=True,
                 bootstrap_samples=2000, seed=0):
    root = Path(root).resolve()
    _load_production_g(root)
    panel, usable, excluded_global = build_daily_proxy_panel(
        root, start, end, features, max_codes=max_codes)
    usable, excluded_training = _training_available_features(panel, usable, train_end)
    excluded = list(dict.fromkeys([*excluded_global, *excluded_training]))
    fitted = fit_challengers(
        panel, usable, train_end, test_start, test_end,
        include_lightgbm=include_lightgbm)
    evaluated = evaluate_challengers(
        fitted, top_n=top_n, samples=bootstrap_samples, seed=seed)
    report = {
        'version': 1,
        'generated_at': datetime.now().isoformat(),
        'data_convention': 'daily_close_proxy',
        'release_eligible': False,
        'warning': (
            '使用T日完整日线及15:00可用特征，只用于算法预筛；不得解释为14:50可成交、'
            '不得修改生产权重或作为模型放行证据'),
        'window': {'start': start, 'end': end, 'train_end': train_end,
                   'test_start': test_start, 'test_end': test_end},
        'features': usable,
        'excluded_all_missing_features': excluded,
        'top_n': top_n,
        'max_codes': max_codes,
        'train_rows': fitted['train_rows'],
        'test_rows': fitted['test_rows'],
        'train_days': fitted['train_days'],
        'test_days': fitted['test_days'],
        'g_spec_hash': fitted['g_spec_hash'],
        'skipped_models': fitted['skipped_models'],
        'metrics': evaluated['metrics'],
        'comparisons_vs_g': evaluated['comparisons_vs_g'],
        'comparable_rows': evaluated['comparable_rows'],
        'comparable_days': evaluated['comparable_days'],
        'selection_rule': 'each model top-N within the same daily cross-section',
        'promotion_rule': (
            '本代理报告永不放行；真实14:50面板至少60个独立OOS交易日，扣费后净期望为正，'
            '且相对冻结G的配对95%置信区间下界大于0后才可提交人工审阅'),
    }
    return report, evaluated['daily_returns']


def _atomic_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    os.replace(temporary, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--train-end', required=True)
    parser.add_argument('--test-start', required=True)
    parser.add_argument('--test-end', required=True)
    parser.add_argument('--features', nargs='+', default=list(FROZEN_G_WEIGHTS_V1))
    parser.add_argument('--top-n', type=int, default=3)
    parser.add_argument('--max-codes', type=int)
    parser.add_argument('--bootstrap-samples', type=int, default=2000)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--no-lightgbm', action='store_true')
    parser.add_argument('--output')
    args = parser.parse_args(argv)
    stamp = datetime.now().strftime('%Y%m%dT%H%M%S')
    output = Path(args.output) if args.output else ROOT / 'data' / 'research' / f'v5_model_challengers_{stamp}.json'
    output = output.resolve()
    report, daily = run_research(
        root=ROOT, start=args.start, end=args.end,
        train_end=args.train_end, test_start=args.test_start, test_end=args.test_end,
        features=args.features, top_n=args.top_n, max_codes=args.max_codes,
        include_lightgbm=not args.no_lightgbm,
        bootstrap_samples=args.bootstrap_samples, seed=args.seed)
    trials_path = output.with_name(output.stem + '_daily_returns.csv')
    _atomic_text(output, json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n')
    _atomic_text(trials_path, daily.rename_axis('date').to_csv(
        index=True, lineterminator='\n'))
    print(json.dumps({'report': str(output), 'daily_returns': str(trials_path),
                      'release_eligible': False, 'models': list(report['metrics']),
                      'skipped_models': report['skipped_models']}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
