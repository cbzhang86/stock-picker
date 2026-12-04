"""Freeze one proxy-trained ElasticNet for future genuine 14:50 shadows.

The artifact is transparent numeric JSON and is never used to rank production
recommendations. Selection used the already published daily-close proxy report;
therefore only signals after ``forward_activation_not_before`` are OOS for this
frozen selection decision.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.model_challengers_v5 import fit_elastic_net_artifact  # noqa: E402
from scripts.research_v5_model_challengers import (  # noqa: E402
    _load_production_g, build_daily_proxy_panel,
)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def freeze(root, proxy_report, output, *, start, end, train_end,
           activation_not_before):
    root, proxy_report, output = map(Path, (root, proxy_report, output))
    _load_production_g(root)
    report = json.loads(proxy_report.read_text(encoding='utf-8'))
    if (report.get('release_eligible') is not False or
            report.get('data_convention') != 'daily_close_proxy' or
            'elastic_net_return_v1' not in report.get('metrics', {})):
        raise ValueError('代理筛选报告无效')
    elastic = report['metrics']['elastic_net_return_v1']
    logistic = report['metrics'].get('logistic_win_v1') or {}
    comparison = report.get('comparisons_vs_g', {}).get('elastic_net_return_v1') or {}
    if (elastic.get('mean_daily_net_return', float('-inf')) <=
            logistic.get('mean_daily_net_return', float('-inf')) or
            comparison.get('beats_g_at_95pct') is not True):
        raise ValueError('代理筛选报告不支持冻结 ElasticNet')
    features = report.get('features')
    panel, available, excluded = build_daily_proxy_panel(
        root, start, end, features)
    if available != features or excluded:
        raise ValueError('冻结时代理训练特征发生漂移')
    artifact = fit_elastic_net_artifact(
        panel, features, train_end,
        metadata={
            'selection_report': proxy_report.resolve().relative_to(root.resolve()).as_posix(),
            'selection_report_sha256': _sha(proxy_report),
            'selection_rule': 'proxy report winner among production-dependency-free linear challengers',
            'forward_activation_not_before': activation_not_before,
            'training_window_start': start,
            'training_window_end': end,
        })
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(artifact, ensure_ascii=False, sort_keys=True,
                                    indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, output)
    return artifact


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy-report', default=str(
        ROOT / 'references' / 'v5_model_challenger_proxy_20261204.json'))
    parser.add_argument('--output', default=str(
        ROOT / 'references' / 'v5_elastic_net_proxy_artifact_20261204.json'))
    parser.add_argument('--start', default='2024-01-01')
    parser.add_argument('--end', default='2026-06-30')
    parser.add_argument('--train-end', default='2026-06-30')
    parser.add_argument('--activation-not-before',
                        default='2026-12-07T14:50:00')
    args = parser.parse_args(argv)
    artifact = freeze(ROOT, args.proxy_report, args.output, start=args.start,
                      end=args.end, train_end=args.train_end,
                      activation_not_before=args.activation_not_before)
    print(json.dumps({'output': str(Path(args.output).resolve()),
                      'artifact_hash': artifact['artifact_hash'],
                      'train_rows': artifact['train_rows'],
                      'train_days': artifact['train_days'],
                      'release_eligible': False}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
