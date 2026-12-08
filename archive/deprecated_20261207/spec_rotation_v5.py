# -*- coding: utf-8 -*-
"""权重规格轮换：把"模型该不该换一套权重"变成一个可复算、需人工批准的动作。

为什么不是自动调参
------------------
scripts/calibrate_weights.py 明确拒绝 --apply（任何附加参数都 exit 2），
tests/test_v5_calibration_gate.py 还用 sha256 钉住了 data/weights/v1.json。
这不是保守，而是因为在一个日均收益只有千分之几的市场里，任何"自动写回最优权重"
都会在几百个候选里挑出一个恰好历史好看的组合——那不是迭代，是过拟合。

所以本模块只做三件事：
1. 用固定、可枚举的候选规格（不是网格搜索）逐一在**同一面板、同一持有期**上评分；
2. 对每个候选给出相对基准与相对在任规格的配对 bootstrap 区间；
3. 输出 advisory 提案，明确写出"需要人工批准"，绝不写权重文件。

换规格的判据（三条同时成立才提案）
--------------------------------
- 候选自身日均净收益 > 0；
- 候选相对全池等权的 CI 下界 > 0（不是靠一个极端日撑起来的）；
- 候选相对在任规格的配对差 CI 下界 > 0（是"更好"，不是"打平"）。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime

import numpy as np
import pandas as pd

from core.hold4_acceptance_v5 import (
    PROXY_KEYS, daily_series, render_markdown, summarize,
)
from core.oos_comparison import paired_block_bootstrap

PROPOSAL_PREFIX = 'spec_proposal_'
DEFAULT_TOP_N = 1
BLOCK_LENGTH = 5
SAMPLES = 2000
SEED = 0

#: 固定候选集（刻意保持小且可解释；不做网格/超参搜索）
CANDIDATE_SPECS = {
    'incumbent_proxy': {'liq_dev': 0.14, 'reversal_20d': 0.10, 'vol_dev': 0.07,
                        'volatility': 0.06, 'momentum': 0.02, 'technical': 0.02,
                        'volume_price': 0.02},
    'equal_weight': {key: 1.0 for key in PROXY_KEYS},
    'liq_dev_only': {'liq_dev': 1.0},
    'reversal_only': {'reversal_20d': 1.0},
    'no_low_vol': {'liq_dev': 0.14, 'reversal_20d': 0.10, 'vol_dev': 0.07,
                   'momentum': 0.02, 'technical': 0.02, 'volume_price': 0.02},
    'deviation_core': {'liq_dev': 0.5, 'vol_dev': 0.3},
}
INCUMBENT = 'incumbent_proxy'


def _pct(values):
    return [float(value) for value in np.asarray(values, dtype='float64')]


def _excess_ci(strategy, reference, *, block_length=BLOCK_LENGTH, samples=SAMPLES, seed=SEED):
    common = strategy.index.intersection(reference.index)
    if len(common) < 20:
        return None
    left = strategy.reindex(common).to_numpy(dtype='float64')
    right = reference.reindex(common).to_numpy(dtype='float64')
    return paired_block_bootstrap(_pct(left), _pct(right), common,
                                  block_length=block_length, samples=samples, seed=seed)


def evaluate_specs(panel, specs=None, *, top_n=DEFAULT_TOP_N, keys=PROXY_KEYS,
                   baseline=None, block_length=BLOCK_LENGTH, samples=SAMPLES,
                   seed=SEED):
    """逐一评分；返回 {'baseline': summary, 'specs': [{...}], 'series': {...}}。"""
    specs = dict(CANDIDATE_SPECS if specs is None else specs)
    if not specs:
        raise ValueError('候选规格集为空')
    series = {}
    if baseline is None:
        _, baseline = daily_series(panel, specs[INCUMBENT], keys=keys, top_n=top_n)
    results = []
    for name, weights in specs.items():
        strategy, _ = daily_series(panel, weights, keys=keys, top_n=top_n)
        series[name] = strategy
        stats = summarize(strategy)
        vs_baseline = _excess_ci(strategy, baseline, block_length=block_length,
                                 samples=samples, seed=seed)
        results.append({
            'name': name,
            'weights': {key: float(value) for key, value in (weights or {}).items()},
            'stats': stats,
            'vs_baseline': vs_baseline,
        })
    incumbent = series.get(INCUMBENT)
    if incumbent is not None:
        for row in results:
            row['vs_incumbent'] = (_excess_ci(series[row['name']], incumbent,
                                              block_length=block_length,
                                              samples=samples, seed=seed)
                                   if row['name'] != INCUMBENT else None)
    return {'baseline': summarize(baseline), 'specs': results, 'series': series}


def decide(evaluations, *, incumbent=INCUMBENT, min_days=60):
    """按三条判据给出 advisory 决定；不写任何权重文件。"""
    rows = evaluations.get('specs') or []
    reasons = []
    qualified = []
    for row in rows:
        if row['name'] == incumbent:
            continue
        stats = row.get('stats') or {}
        if int(stats.get('n_days') or 0) < min_days:
            reasons.append('{}：样本 {} 天，少于 {}'.format(
                row['name'], stats.get('n_days'), min_days))
            continue
        if not (stats.get('mean_daily_pct') or 0) > 0:
            reasons.append('{}：日均净收益非正'.format(row['name']))
            continue
        vs_base = row.get('vs_baseline') or {}
        if not (vs_base.get('ci_low') or -1) > 0:
            reasons.append('{}：相对基准的 CI 下界未高于零'.format(row['name']))
            continue
        vs_inc = row.get('vs_incumbent') or {}
        if not (vs_inc.get('ci_low') or -1) > 0:
            reasons.append('{}：相对在任规格的打平判据未通过'.format(row['name']))
            continue
        qualified.append(row)
    qualified.sort(key=lambda row: (row['vs_incumbent'] or {}).get('ci_low', 0.0),
                   reverse=True)
    if not qualified:
        return {
            'action': 'keep',
            'candidate': None,
            'tested': len(rows),
            'reasons': reasons or ['没有候选同时通过三条判据'],
            'note': '保持现有权重；本结论只是 advisory，不改变生产权重。',
        }
    winner = qualified[0]
    return {
        'action': 'propose_promotion',
        'candidate': winner['name'],
        'candidate_weights': winner['weights'],
        'tested': len(rows),
        'metrics': {
            'stats': winner['stats'],
            'vs_baseline': winner['vs_baseline'],
            'vs_incumbent': winner['vs_incumbent'],
        },
        'reasons': ['{} 同时通过：自身期望为正、相对基准 CI 下界 > 0、相对在任规格 CI 下界 > 0'.format(
            winner['name'])],
        'multiple_testing_note': (
            '本次一共检验了 {} 个候选，挑出最强的一个必然带选择偏差；'
            '因此提案只是 advisory，必须由人工复核（分年度、分市场状态、经济逻辑）后才允许改权重。'
        ).format(len(rows)),
        'note': '本模块不会写 data/weights/v1.json；生产权重只能人工/审批变更。',
    }


def build_proposal(evaluations, decision, *, oos_start=None, oos_end=None,
                   top_n=DEFAULT_TOP_N):
    """组装可落盘的提案字典。"""
    return {
        'version': 1,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'oos_start': oos_start,
        'oos_end': oos_end,
        'top_n': top_n,
        'incumbent': INCUMBENT,
        'baseline': evaluations.get('baseline'),
        'specs': [{key: value for key, value in row.items() if key != 'series'}
                  for row in (evaluations.get('specs') or [])],
        'decision': decision,
    }


def render_proposal_markdown(proposal):
    """把提案渲染成 Markdown（给人复核用）。"""
    decision = proposal.get('decision') or {}
    lines = [
        '# 权重规格轮换提案（advisory）',
        '',
        '- 生成时间：{}'.format(proposal.get('created_at')),
        '- 样本外区间：{} → {}'.format(proposal.get('oos_start'), proposal.get('oos_end')),
        '- 在任规格：{}；每日取票 top{}'.format(proposal.get('incumbent'), proposal.get('top_n')),
        '- 基准：同日全池等权（同一持有期、同一成本口径）',
        '',
        '## 决定：**{}**'.format(
            '提案换规格 → ' + str(decision.get('candidate'))
            if decision.get('action') == 'propose_promotion' else '保持现有权重'),
        '',
        '| 规格 | 交易日 | 日均净收益 | t | 相对基准 CI | 相对在任 CI |',
        '|---|---|---|---|---|---|',
    ]
    for row in proposal.get('specs') or []:
        stats = row.get('stats') or {}
        vs_base = row.get('vs_baseline') or {}
        vs_inc = row.get('vs_incumbent') or {}
        ci_base = '[{:+.4f}, {:+.4f}]'.format(vs_base.get('ci_low', float('nan')),
                                              vs_base.get('ci_high', float('nan'))) \
            if vs_base else '—'
        ci_inc = '[{:+.4f}, {:+.4f}]'.format(vs_inc.get('ci_low', float('nan')),
                                             vs_inc.get('ci_high', float('nan'))) \
            if vs_inc else '—'
        lines.append('| {} | {} | {:+.4f}% | {:+.2f} | {} | {} |'.format(
            row.get('name'), stats.get('n_days'), stats.get('mean_daily_pct') or 0.0,
            stats.get('t_stat') or 0.0, ci_base, ci_inc))
    reasons = decision.get('reasons') or []
    if reasons:
        lines += ['', '### 判据说明', ''] + ['- {}'.format(item) for item in reasons]
    for key in ('multiple_testing_note', 'note'):
        if decision.get(key):
            lines += ['', '> ' + str(decision[key])]
    lines += ['', '## 复核后如何落地', '', '1. 人工核对分年度/分市场状态与因子的经济逻辑；',
              '2. 修改 data/weights/v1.json 并跑 python scripts/evaluate_all.py --full；',
              '3. 备份后跑 python scripts/run_hold4_acceptance.py --force 重新出具证据。']
    return '\n'.join(lines) + '\n'


def write_proposal(proposal, out_dir, prefix=PROPOSAL_PREFIX):
    """落盘 JSON + Markdown，返回 (json_path, md_path)。"""
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d')
    base = os.path.join(out_dir, '{}{}'.format(prefix, stamp))
    json_path, md_path = base + '.json', base + '.md'
    with open(json_path, 'w', encoding='utf-8') as stream:
        json.dump(proposal, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write('\n')
    with open(md_path, 'w', encoding='utf-8') as stream:
        stream.write(render_proposal_markdown(proposal))
    return json_path, md_path


def summarize_proposal(proposal):
    """一句话概括提案（供门禁/日志用，不替代 Markdown 正文）。"""
    decision = proposal.get('decision') or {}
    action = decision.get('action')
    span = '{} → {}'.format(proposal.get('oos_start'), proposal.get('oos_end'))
    tested = decision.get('tested') or len(proposal.get('specs') or [])
    if action == 'propose_promotion':
        metrics = decision.get('metrics') or {}
        stats = metrics.get('stats') or {}
        vs_inc = metrics.get('vs_incumbent') or {}
        return '{} 候选 {} 天；提案换规格 → {}（日均 {:+.4f}%，相对在任 CI 下界 {:+.4f}）'.format(
            span, tested, decision.get('candidate'),
            stats.get('mean_daily_pct') or 0.0, vs_inc.get('ci_low') or 0.0)
    return '{} 候选 {} 天；决定保持现有权重'.format(span, tested)


def load_proposal(out_dir, prefix=PROPOSAL_PREFIX):
    """取最新提案（load_latest_proposal 的短名，语义相同）。"""
    return load_latest_proposal(out_dir, prefix=prefix)


def load_latest_proposal(out_dir, prefix=PROPOSAL_PREFIX):
    """取最新提案（按 mtime）。"""
    if not os.path.isdir(out_dir):
        return None
    names = [n for n in os.listdir(out_dir)
             if n.startswith(prefix) and n.endswith('.json')]
    if not names:
        return None
    newest = max(names, key=lambda n: os.path.getmtime(os.path.join(out_dir, n)))
    try:
        with open(os.path.join(out_dir, newest), 'r', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return None
