"""Audit a reviewed model-release record against frozen research artifacts."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime
from pathlib import Path

from core.execution_costs_v5 import accumulator_from_schedule
from core.sqlite_read_snapshot import sqlite_read_snapshot


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact(evidence_path, evidence, prefix, reasons, label):
    raw_path, expected = evidence.get(f'{prefix}_path'), evidence.get(f'{prefix}_sha256')
    if not isinstance(raw_path, str) or not raw_path.strip() or not isinstance(expected, str):
        reasons.append(f'{label}路径或摘要缺失')
        return None
    path = Path(raw_path)
    if not path.is_absolute():
        path = evidence_path.parent / path
    try:
        path = path.resolve(strict=True)
        if not path.is_file() or path == evidence_path:
            raise ValueError
        actual = _sha256(path)
    except (OSError, ValueError):
        reasons.append(f'{label}不可读')
        return None
    if len(expected) != 64 or any(ch not in '0123456789abcdef' for ch in expected) or actual != expected:
        reasons.append(f'{label}摘要不匹配')
        return None
    return path


def _comparison(path, evidence, reasons):
    if path is None:
        return None
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        reasons.append('候选/基准比较报告不可读')
        return None
    if not isinstance(report, dict) or report.get('version') != 1:
        reasons.append('候选/基准比较报告版本无效')
        return None
    candidate, baseline = evidence.get('candidate_run_id'), evidence.get('baseline_run_id')
    if (report.get('candidate_id') != candidate or report.get('baseline_id') != baseline or
            report.get('passed') is not True or report.get('reasons') != []):
        reasons.append('候选/基准比较报告未通过或运行标识不一致')
    if report.get('ledger_snapshot_sha256') != evidence.get('ledger_snapshot_sha256'):
        reasons.append('比较报告未绑定当前冻结研究账本')
    if report.get('execution_verified') is not True:
        reasons.append('比较报告未声明成交与成本证据已核验')
    if report.get('point_in_time_verified') is not True:
        reasons.append('比较报告未声明 Point-in-Time 与样本隔离已核验')
    execution = report.get('execution_evidence')
    if (not isinstance(execution, dict) or set(execution) != {'candidate', 'baseline'} or
            any(not isinstance(execution[role], dict) or execution[role].get('issues') != []
                for role in ('candidate', 'baseline'))):
        reasons.append('比较报告的候选或基准执行证据仍有缺项')
    return report


def _ledger(path, evidence, reasons):
    if path is None:
        return None
    sidecars = [Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')]
    if any(item.exists() for item in sidecars):
        reasons.append('冻结研究账本仍有 SQLite 旁路文件')
        return None
    candidate, baseline = evidence.get('candidate_run_id'), evidence.get('baseline_run_id')
    try:
        with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
            if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('integrity')
            rows = conn.execute('SELECT run_id,metadata FROM ledger_runs_v5 WHERE run_id IN (?,?)',
                                (candidate, baseline)).fetchall()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        reasons.append('冻结研究账本结构或完整性无效')
        return None
    if len(rows) != 2 or {row[0] for row in rows} != {candidate, baseline}:
        reasons.append('冻结研究账本缺少候选或基准运行')
        return None
    try:
        metadata = {run_id: json.loads(raw) for run_id, raw in rows}
    except (TypeError, ValueError, json.JSONDecodeError):
        reasons.append('冻结研究账本元数据无效')
        return None
    if any(not isinstance(metadata.get(run_id), dict) for run_id in (candidate, baseline)):
        reasons.append('冻结研究账本元数据无效')
        return None
    common = ('data_source', 'data_hash', 'execution_model', 'cost_model',
              'cost_schedule_v5', 'oos_start', 'oos_end')
    if any(not metadata[candidate].get(key) or
           metadata[candidate].get(key) != metadata[baseline].get(key) for key in common):
        reasons.append('候选与基准的冻结数据、执行、成本或 OOS 口径不一致')
    data_hash = metadata[candidate].get('data_hash')
    if (not isinstance(data_hash, str) or len(data_hash) != 64 or
            any(ch not in '0123456789abcdef' for ch in data_hash)):
        reasons.append('冻结研究账本的数据摘要无效')
    try:
        for side in ('buy', 'sell'):
            accumulator_from_schedule(side, metadata[candidate].get('cost_schedule_v5'))
    except (TypeError, ValueError, ArithmeticError):
        reasons.append('冻结研究账本的费用费率表无效')
    if metadata[candidate].get('strategy_version') != evidence.get('model_id'):
        reasons.append('候选账本策略版本与模型证据不一致')
    if metadata[candidate].get('feature_spec_hash') != evidence.get('feature_spec_hash'):
        reasons.append('候选账本因子规范摘要与模型证据不一致')
    for role in (candidate, baseline):
        digest = metadata[role].get('events_sha256')
        if not isinstance(digest, str) or len(digest) != 64 or any(
                ch not in '0123456789abcdef' for ch in digest):
            reasons.append('候选或基准账本缺少冻结事件摘要')
            break
    if (metadata[candidate].get('oos_start') != evidence.get('oos_start') or
            metadata[candidate].get('oos_end') != evidence.get('oos_end')):
        reasons.append('账本 OOS 区间与模型证据不一致')
    return metadata


def _review_artifact(evidence_path, evidence, prefix, kind, reasons, label, *, approval=False):
    path = _artifact(evidence_path, evidence, prefix, reasons, label)
    if path is None:
        return
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        reviewed_at = datetime.fromisoformat(record['reviewed_at_beijing'])
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        reasons.append(f'{label}内容不可读')
        return
    expected = {
        'candidate_run_id': evidence.get('candidate_run_id'),
        'model_id': evidence.get('model_id'),
        'feature_spec_hash': evidence.get('feature_spec_hash'),
        'ledger_snapshot_sha256': evidence.get('ledger_snapshot_sha256'),
        'comparison_report_sha256': evidence.get('comparison_report_sha256'),
    }
    decision_key = 'approved' if approval else 'passed'
    try:
        review_after_oos = reviewed_at.date() >= date.fromisoformat(evidence['oos_end'])
    except (KeyError, TypeError, ValueError):
        review_after_oos = False
    if (not isinstance(record, dict) or record.get('version') != 1 or
            record.get('kind') != kind or record.get(decision_key) is not True or
            any(record.get(key) != value for key, value in expected.items()) or
            not isinstance(record.get('reviewer'), str) or not record['reviewer'].strip() or
            reviewed_at.tzinfo is not None or not review_after_oos):
        reasons.append(f'{label}未通过、身份缺失或未绑定当前研究产物')


def audit_model_release_evidence(path, *, minimum_oos_days):
    """Return ``(ready, reasons, record)``; no artifact is modified."""
    reasons = []
    if path is None:
        return False, ['缺少经审阅的同口径模型证据文件'], None
    evidence_path = Path(path).resolve()
    try:
        evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return False, [f'模型证据不可读：{exc}'], None
    if not isinstance(evidence, dict) or evidence.get('version') != 2:
        reasons.append('模型证据版本无效')
        evidence = evidence if isinstance(evidence, dict) else {}
    identity = ('model_id', 'candidate_run_id', 'baseline_run_id', 'feature_spec_hash',
                'oos_start', 'oos_end')
    if any(not isinstance(evidence.get(key), str) or not evidence[key].strip() for key in identity):
        reasons.append('模型、运行标识、规范摘要或 OOS 区间缺失')
    candidate, baseline = evidence.get('candidate_run_id'), evidence.get('baseline_run_id')
    if candidate == baseline:
        reasons.append('候选和基准运行标识不能相同')
    spec_hash = evidence.get('feature_spec_hash')
    if (not isinstance(spec_hash, str) or len(spec_hash) != 64 or
            any(ch not in '0123456789abcdef' for ch in spec_hash)):
        reasons.append('模型因子规范摘要无效')
    try:
        start, end = date.fromisoformat(evidence['oos_start']), date.fromisoformat(evidence['oos_end'])
        if start > end:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        reasons.append('模型证据 OOS 区间无效')

    ledger_path = _artifact(evidence_path, evidence, 'ledger_snapshot', reasons, '冻结研究账本')
    comparison_path = _artifact(evidence_path, evidence, 'comparison_report', reasons,
                                '候选/基准比较报告')
    report = _comparison(comparison_path, evidence, reasons)
    _ledger(ledger_path, evidence, reasons)

    review_fields = (
            ('ledger_comparison_passed', '统一账本候选/基准比较未通过'),
            ('execution_verified', '成交与成本证据未核验'),
            ('point_in_time_verified', 'Point-in-Time 与样本隔离未核验'),
            ('annual_review_passed', '分年度复核未通过'),
            ('regime_review_passed', '分市场状态复核未通过'),
            ('multiple_testing_reviewed', '多重检验未审阅'),
            ('manual_release_approved', '尚未人工批准模型放行'))
    for key, label in review_fields:
        if evidence.get(key) is not True:
            reasons.append(label)
    for flag, prefix, kind, label, approval in (
            ('annual_review_passed', 'annual_review', 'annual', '分年度复核记录', False),
            ('regime_review_passed', 'regime_review', 'regime', '分市场状态复核记录', False),
            ('multiple_testing_reviewed', 'multiple_testing_review', 'multiple_testing',
             '多重检验复核记录', False),
            ('manual_release_approved', 'manual_approval', 'manual_approval',
             '人工放行批准记录', True)):
        if evidence.get(flag) is True:
            _review_artifact(evidence_path, evidence, prefix, kind, reasons, label,
                             approval=approval)
    days = evidence.get('oos_trading_days')
    if isinstance(days, bool) or not isinstance(days, int) or days < minimum_oos_days:
        reasons.append(f'独立样本外交易日不足 {minimum_oos_days}')
    for key, label in (('net_expectancy', '扣费后期望收益非正'),
                       ('relative_ci_low', '相对冻结基准的置信区间下界非正')):
        value = evidence.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            reasons.append(label)
    if report is not None:
        comparison = report.get('comparison')
        expected_ci = comparison.get('ci_low') if isinstance(comparison, dict) else None
        if (report.get('oos_start') != evidence.get('oos_start') or
                report.get('oos_end') != evidence.get('oos_end')):
            reasons.append('比较报告 OOS 区间与模型证据不一致')
        pairs = ((days, report.get('oos_trading_days'), 'OOS 交易日数'),
                 (evidence.get('net_expectancy'), report.get('candidate_daily_net_expectancy'),
                  '扣费后期望收益'),
                 (evidence.get('relative_ci_low'), expected_ci, '相对基准置信区间下界'))
        for declared, observed, label in pairs:
            if (isinstance(declared, bool) or isinstance(observed, bool) or
                    not isinstance(declared, (int, float)) or not isinstance(observed, (int, float)) or
                    not math.isfinite(float(declared)) or not math.isfinite(float(observed)) or
                    not math.isclose(float(declared), float(observed), rel_tol=1e-12, abs_tol=1e-15)):
                reasons.append(f'{label}与冻结比较报告不一致')
    return not reasons, reasons, evidence
