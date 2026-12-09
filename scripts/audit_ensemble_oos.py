# -*- coding: utf-8 -*-
"""ensemble OOS 覆盖审计（只读工具，不写入任何生产数据）。

扫描 data/reports/run_context_*.json 中的 ensemble 开关、dropped/conflict 记录、
逐推荐 expert_coverage，并按 <0.4 / 0.4-0.6 / >=0.6 分桶统计天数与推荐数；
同时只读核对现有证据库行数。OOS 样本天数门槛为 60 天，样本不足时明确输出
「样本不足，不能下结论」，绝不把证据库里的少量行当作有效 OOS 样本。
"""
import argparse
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.numeric import opt_float  # noqa: E402
from core.trading_calendar import beijing_now  # noqa: E402

logger = logging.getLogger(__name__)

OOS_MIN_DAYS = 60
# 与 core.expert_ensemble.MIN_EXPERT_COVERAGE / 覆盖上限口径保持一致
LOW_COVERAGE = 0.40
HIGH_COVERAGE = 0.60
BUCKET_LT = 'lt_0_4'
BUCKET_MID = '0_4_0_6'
BUCKET_GE = 'ge_0_6'
BUCKET_MISSING = 'missing'
BUCKETS = (BUCKET_LT, BUCKET_MID, BUCKET_GE, BUCKET_MISSING)
BUCKET_LABELS = {
    BUCKET_LT: 'coverage < 0.4',
    BUCKET_MID: '0.4 <= coverage < 0.6',
    BUCKET_GE: 'coverage >= 0.6',
    BUCKET_MISSING: '缺失/脏值（不计样本）',
}
RUN_CONTEXT_GLOB = 'data/reports/run_context_*.json'
# 只读取行数作为证据，不把库内行数当作 OOS 样本天数
EVIDENCE_DBS = (
    ('data/cache/events.db', 'events'),
    ('data/cache/tdx_fundamentals.db', 'fundamentals'),
    ('data/db/predictions.db', 'predictions'),
)
INSUFFICIENT = '样本不足，不能下结论'


def normalize_coverage(value: Any) -> Optional[float]:
    """归一化 expert_coverage：非有限值/布尔/超出 [0, 1] 一律视为缺失。"""
    cov = opt_float(value)
    if cov is None or cov < 0.0 or cov > 1.0:
        return None
    return cov


def coverage_bucket(value: Any) -> str:
    """分桶边界：0.4 归中桶、0.6 归高桶；缺失或脏值单列不计样本。"""
    cov = normalize_coverage(value)
    if cov is None:
        return BUCKET_MISSING
    if cov < LOW_COVERAGE:
        return BUCKET_LT
    if cov < HIGH_COVERAGE:
        return BUCKET_MID
    return BUCKET_GE


def _empty_bucket_counts() -> Dict[str, int]:
    return {bucket: 0 for bucket in BUCKETS}


def _beijing_stamp(warnings: List[str]) -> str:
    try:
        return beijing_now().isoformat(sep=' ')
    except Exception as exc:
        warnings.append('北京时间读取失败: ' + str(exc)[:80])
        return ''


def scan_run_contexts(root: Path, warnings: List[str]) -> Dict[str, Any]:
    """扫描 run_context 文件；任何单文件异常只记 warning，不影响其余文件。"""
    out: Dict[str, Any] = {
        'run_context_files': 0,
        'malformed_files': 0,
        'ensemble_field_days': 0,
        'ensemble_enabled_days': 0,
        'dropped_days': 0,
        'conflict_days': 0,
        'shadow_days': 0,
        'recommendation_total': 0,
        'recommendation_with_coverage': 0,
        'recommendation_missing_coverage': 0,
        'bucket_recommendations': _empty_bucket_counts(),
        'bucket_days': _empty_bucket_counts(),
        'oos_sample_days': 0,
    }
    try:
        paths = sorted((root / 'data' / 'reports').glob('run_context_*.json'))
    except Exception as exc:
        warnings.append('run_context 目录扫描失败: ' + str(exc)[:80])
        return out

    coverage_days = set()
    bucket_dates = {bucket: set() for bucket in BUCKETS}
    for path in paths:
        out['run_context_files'] += 1
        try:
            ctx = json.loads(path.read_text(encoding='utf-8'))
        except Exception as exc:
            out['malformed_files'] += 1
            warnings.append(f'{path.name} 解析失败: ' + str(exc)[:80])
            continue
        if not isinstance(ctx, dict):
            out['malformed_files'] += 1
            warnings.append(f'{path.name} 顶层不是对象，已跳过')
            continue

        day = str(ctx.get('date') or path.stem.replace('run_context_', ''))
        ensemble = ctx.get('ensemble')
        if isinstance(ensemble, dict):
            out['ensemble_field_days'] += 1
            # 只认显式布尔 True；字段缺失不代表策略关闭，故单列字段天数
            if ensemble.get('policy_enabled') is True:
                out['ensemble_enabled_days'] += 1
            action = str(ensemble.get('conflict_action') or '')
            if action == 'shadow':
                out['shadow_days'] += 1
            dropped = ensemble.get('dropped')
            if isinstance(dropped, list) and dropped:
                out['dropped_days'] += 1
                if any(isinstance(item, dict) and item.get('confidence') == 'conflict'
                       for item in dropped):
                    out['conflict_days'] += 1

        recs = ctx.get('recommended')
        if not isinstance(recs, list):
            continue
        day_buckets = set()
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            out['recommendation_total'] += 1
            bucket = coverage_bucket(rec.get('expert_coverage'))
            out['bucket_recommendations'][bucket] += 1
            if bucket == BUCKET_MISSING:
                out['recommendation_missing_coverage'] += 1
                continue
            out['recommendation_with_coverage'] += 1
            day_buckets.add(bucket)
        for bucket in day_buckets:
            bucket_dates[bucket].add(day)
            coverage_days.add(day)

    out['bucket_days'] = {bucket: len(dates) for bucket, dates in bucket_dates.items()}
    out['oos_sample_days'] = len(coverage_days)
    return out


def scan_evidence_dbs(root: Path, warnings: List[str]) -> List[Dict[str, Any]]:
    """以 mode=ro 只读打开现有 DB；缺表/缺库/异常都不阻断审计。"""
    results: List[Dict[str, Any]] = []
    for rel_path, table in EVIDENCE_DBS:
        path = root / rel_path
        info: Dict[str, Any] = {
            'path': rel_path, 'table': table, 'exists': path.exists(),
            'rows': None, 'coverage_rows': None, 'coverage_days': None, 'note': '',
        }
        if not info['exists']:
            info['note'] = '文件不存在'
            results.append(info)
            continue
        try:
            uri = 'file:' + path.as_posix() + '?mode=ro'
            conn = sqlite3.connect(uri, uri=True)
            try:
                found = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone()[0]
                if not found:
                    info['note'] = f'表 {table} 不存在'
                else:
                    info['rows'] = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                    if 'expert_coverage' in columns:
                        info['coverage_rows'] = conn.execute(
                            f'SELECT COUNT(*) FROM "{table}" WHERE expert_coverage IS NOT NULL'
                        ).fetchone()[0]
                        if 'date' in columns:
                            info['coverage_days'] = conn.execute(
                                f'SELECT COUNT(DISTINCT date) FROM "{table}" '
                                'WHERE expert_coverage IS NOT NULL'
                            ).fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            msg = '只读扫描失败: ' + str(exc)[:80]
            info['note'] = msg
            warnings.append(f'{rel_path}: {msg}')
        results.append(info)
    return results


def scan_evidence_files(root: Path, warnings: List[str]) -> Dict[str, Any]:
    """统计 data/ 下含 evidence 命名的证据文件，仅列名称不读内容。"""
    out: Dict[str, Any] = {'count': 0, 'names': []}
    try:
        for path in sorted((root / 'data').rglob('*')):
            if path.is_file() and 'evidence' in path.name.lower():
                out['count'] += 1
                if len(out['names']) < 20:
                    out['names'].append(str(path.relative_to(root)))
    except Exception as exc:
        warnings.append('证据文件扫描失败: ' + str(exc)[:80])
    return out


def audit(root: Path) -> Dict[str, Any]:
    """汇总审计结果；样本不足时 conclusion 必须给出明确不可结论声明。"""
    root = Path(root)
    warnings: List[str] = []
    contexts = scan_run_contexts(root, warnings)
    databases = scan_evidence_dbs(root, warnings)
    evidence_files = scan_evidence_files(root, warnings)
    sample_days = contexts['oos_sample_days']
    sufficient = sample_days >= OOS_MIN_DAYS and contexts['recommendation_with_coverage'] > 0
    if sufficient:
        conclusion = (
            f'OOS 覆盖天数 {sample_days} >= {OOS_MIN_DAYS}，样本量门槛满足；'
            '本报告只审计数据覆盖，不推断策略收益。'
        )
    else:
        conclusion = (
            f'{INSUFFICIENT}：OOS 覆盖天数 {sample_days} < {OOS_MIN_DAYS}'
            f'（门槛 {OOS_MIN_DAYS} 天）；证据库行数不作为样本天数。'
        )
    return {
        'generated_at_beijing': _beijing_stamp(warnings),
        'root': str(root),
        'oos_min_days': OOS_MIN_DAYS,
        'run_context': contexts,
        'evidence_databases': databases,
        'evidence_files': evidence_files,
        'sufficient': sufficient,
        'conclusion': conclusion,
        'warnings': warnings,
    }


def format_report(result: Dict[str, Any]) -> str:
    """把审计结果渲染为中文文本报告。"""
    ctx = result.get('run_context') or {}
    lines = [
        '=== ensemble OOS 覆盖审计（只读） ===',
        f"生成时间(北京): {result.get('generated_at_beijing') or '不可用'}",
        f"扫描根目录: {result.get('root')}",
        f"run_context 文件: {ctx.get('run_context_files', 0)}"
        f"（解析失败 {ctx.get('malformed_files', 0)}）",
        f"ensemble 字段天数: {ctx.get('ensemble_field_days', 0)}；"
        f"启用天数: {ctx.get('ensemble_enabled_days', 0)}",
        f"dropped 天数: {ctx.get('dropped_days', 0)}；"
        f"conflict 天数: {ctx.get('conflict_days', 0)}；"
        f"shadow 天数: {ctx.get('shadow_days', 0)}",
        f"推荐记录: {ctx.get('recommendation_total', 0)}"
        f"（有效 coverage {ctx.get('recommendation_with_coverage', 0)}，"
        f"缺失/脏值 {ctx.get('recommendation_missing_coverage', 0)}）",
        f"OOS 样本天数: {ctx.get('oos_sample_days', 0)} / 门槛 {result.get('oos_min_days', OOS_MIN_DAYS)}",
        'coverage 分桶（天数 / 推荐数）:',
    ]
    recs = ctx.get('bucket_recommendations') or {}
    days = ctx.get('bucket_days') or {}
    for bucket in BUCKETS:
        lines.append(f'  {BUCKET_LABELS[bucket]}: {days.get(bucket, 0)} 天 / '
                     f'{recs.get(bucket, 0)} 条')
    lines.append('证据库（只读，行数不计入 OOS 样本）:')
    for db in result.get('evidence_databases') or []:
        note = f"，{db['note']}" if db.get('note') else ''
        cov = ''
        if db.get('coverage_rows') is not None:
            cov = f"，coverage 非空 {db['coverage_rows']} 行"
            if db.get('coverage_days') is not None:
                cov += f" / {db['coverage_days']} 天"
        lines.append(f"  {db['path']} {db['table']}: {db.get('rows')} 行{cov}{note}")
    lines.append(f"证据文件(evidence 命名): {(result.get('evidence_files') or {}).get('count', 0)}")
    warnings = result.get('warnings') or []
    lines.append('警告: ' + ('；'.join(warnings) if warnings else '无'))
    lines.append('结论: ' + str(result.get('conclusion') or INSUFFICIENT))
    return '\n'.join(lines)


def _failure_report(root: Path, exc: Exception) -> Dict[str, Any]:
    """兜底报告：审计异常也给出不可结论声明，不向调用方抛错。"""
    warnings = [str(exc)[:160]]
    return {
        'generated_at_beijing': _beijing_stamp(warnings),
        'root': str(root),
        'oos_min_days': OOS_MIN_DAYS,
        'run_context': {},
        'evidence_databases': [],
        'evidence_files': {'count': 0, 'names': []},
        'sufficient': False,
        'conclusion': f'{INSUFFICIENT}：审计异常，未取得可用样本（{str(exc)[:80]}）',
        'warnings': warnings,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='ensemble OOS 覆盖审计（只读）')
    parser.add_argument('--root', default=str(ROOT), help='项目根目录，默认为脚本上一级')
    parser.add_argument('--json', action='store_true', help='以 JSON 输出完整审计结果')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s: %(message)s')
    root = Path(args.root)
    try:
        result = audit(root)
    except Exception as exc:
        logger.warning(f'审计异常（不影响主流程）: {str(exc)[:120]}')
        result = _failure_report(root, exc)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str) if args.json
          else format_report(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
