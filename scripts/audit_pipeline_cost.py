# -*- coding: utf-8 -*-
"""流水线成本审计（只读）：sqlite 文件/WAL 体积 + run_context 耗时分布。

只读红线
--------
* 只用 os.stat / pathlib.stat 读取文件元数据，绝不写、删、压缩、VACUUM 任何数据。
* 对 sqlite 文件只用 `sqlite3.connect(file_uri, uri=True, mode=ro)` 打开；
  如果确实需要读表结构，使用 core.sqlite_read_snapshot 的隔离副本，绝不在原库
  旁生成 -wal/-shm 文件。本工具默认只看文件体积，**不执行任何 SQL 写操作**。
* 耗时统计用 core.numeric.is_finite 过滤 null / NaN / Inf / 非数值脏值。
* 异常不得阻断：单个文件异常只记录一行，整体仍出报告。

用法：
    python -X utf8 scripts/audit_pipeline_cost.py
    python -X utf8 scripts/audit_pipeline_cost.py --cache-dir <dir> --reports-dir <dir>

"冷启动 / 预热"口径说明
------------------------
run_context_N.json 的 timings 字段记录端到端各阶段耗时（秒）。本工具把
quotes/market/prefilter/enrich 等前置阶段归类为「预热/备料代理成本」，
把 total_seconds 归类为「端到端总成本」；files 侧按 kline 库与 WAL 体积
统计存储成本，并指出最大贡献项。若 timings 里出现显式 cold_start_seconds /
prewarm_seconds 之类键，也一并纳入分布。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.numeric import is_finite

DEFAULT_CACHE = ROOT / 'data' / 'cache'
DEFAULT_REPORTS = ROOT / 'data' / 'reports'

# 明确视为「冷启动 / 预热」语义的 timings 键（小写匹配）。
COLD_KEYS = (
    'cold_start_seconds', 'coldstart_seconds', 'cold_seconds',
    'prewarm_seconds', 'pre_warm_seconds', 'warmup_seconds', 'warm_up_seconds',
)
# 前置阶段（预热/备料代理）：行情、市场、初筛、充能。
PREP_KEYS = ('quotes_seconds', 'market_done_seconds', 'prefilter_done_seconds', 'enrich_done_seconds')
TOTAL_KEYS = ('total_seconds',)


def _human_bytes(size):
    value = float(size)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if abs(value) < 1024.0 or unit == 'TiB':
            return f'{value:.1f}{unit}' if unit != 'B' else f'{int(value)}B'
        value /= 1024.0
    return f'{int(size)}B'


def _stat_bytes(path):
    """只读 stat；异常返回 None。"""
    try:
        return path.stat().st_size
    except OSError:
        return None


def scan_cache(cache_dir):
    """统计 sqlite 文件与 WAL 体积；不打开、不创建、不修改任何 DB。"""
    cache = Path(cache_dir)
    entries = []
    errors = []
    try:
        children = sorted(cache.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return {'entries': [], 'errors': [f'目录不可读: {type(exc).__name__}: {exc}'],
                'total_db_bytes': 0, 'total_wal_bytes': 0}
    for path in children:
        if not path.is_file():
            continue
        name = path.name.lower()
        size = _stat_bytes(path)
        if size is None:
            errors.append(f'{path.name}: stat 失败')
            continue
        is_wal = name.endswith('-wal')
        is_shm = name.endswith('-shm')
        is_db = name.endswith('.db')
        if not (is_wal or is_shm or is_db):
            continue
        entries.append({
            'name': path.name,
            'kind': 'wal' if is_wal else ('shm' if is_shm else 'db'),
            'bytes': size,
            'is_kline': 'kline' in name,
        })
    db_bytes = sum(e['bytes'] for e in entries if e['kind'] == 'db')
    wal_bytes = sum(e['bytes'] for e in entries if e['kind'] == 'wal')
    return {'entries': entries, 'errors': errors,
            'total_db_bytes': db_bytes, 'total_wal_bytes': wal_bytes}


def _sqlite_mode_ro_ok(path):
    """只用 mode=ro 证明可读；绝不写。失败如实返回原因。"""
    conn = None
    try:
        uri = path.resolve().as_uri() + '?mode=ro'
        # isolation_level=None 避免隐式事务；PRAGMA query_only 再上一道锁。
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.execute('PRAGMA query_only=ON')
        conn.execute('SELECT 1').fetchone()
        return True
    except sqlite3.Error as exc:
        return f'{type(exc).__name__}: {exc}'
    except OSError as exc:
        return f'{type(exc).__name__}: {exc}'
    finally:
        if conn is not None:
            conn.close()


def _finite_values(payload, keys):
    """从 timings 中挑出指定键的有限数值（core.numeric.is_finite 过滤脏值）。"""
    values = []
    if not isinstance(payload, dict):
        return values
    timings = payload.get('timings')
    if not isinstance(timings, dict):
        return values
    for key in keys:
        value = timings.get(key)
        if is_finite(value):
            values.append((key, float(value)))
    return values


def _percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    index = int(round((len(sorted_values) - 1) * fraction))
    return sorted_values[index]


def _distribution(values):
    if not values:
        return {'n': 0, 'min': None, 'p50': None, 'p90': None, 'max': None, 'mean': None}
    ordered = sorted(values)
    return {
        'n': len(ordered),
        'min': ordered[0],
        'p50': _percentile(ordered, 0.50),
        'p90': _percentile(ordered, 0.90),
        'max': ordered[-1],
        'mean': sum(ordered) / len(ordered),
    }


def scan_reports(reports_dir):
    """读取 run_context_*.json 的 timings 分布；脏值由 is_finite 过滤。"""
    reports = Path(reports_dir)
    cold, prep, total = [], [], []
    files_seen = files_dirty = 0
    errors = []
    try:
        paths = sorted(reports.glob('run_context_*.json'))
    except OSError as exc:
        return {'cold': {}, 'prep': {}, 'total': {}, 'files_seen': 0,
                'files_dirty': 0, 'errors': [f'目录不可读: {type(exc).__name__}: {exc}']}
    for path in paths:
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as exc:
            errors.append(f'{path.name}: {type(exc).__name__}: {exc}')
            continue
        files_seen += 1
        timings = payload.get('timings') if isinstance(payload, dict) else None
        if not isinstance(timings, dict):
            files_dirty += 1
            continue
        before = len(cold) + len(prep) + len(total)
        cold.extend(v for _, v in _finite_values(payload, COLD_KEYS))
        prep.extend(v for _, v in _finite_values(payload, PREP_KEYS))
        total.extend(v for _, v in _finite_values(payload, TOTAL_KEYS))
        if len(cold) + len(prep) + len(total) == before:
            files_dirty += 1
    return {
        'cold': _distribution(cold),
        'prep': _distribution(prep),
        'total': _distribution(total),
        'files_seen': files_seen,
        'files_dirty': files_dirty,
        'errors': errors,
    }


def _fmt_dist(name, dist, unit='s'):
    if not dist['n']:
        return f'  {name}: 无有限样本（脏值/缺失已过滤）'
    return (f"  {name}: n={dist['n']} min={dist['min']:.3f}{unit} "
            f"p50={dist['p50']:.3f}{unit} p90={dist['p90']:.3f}{unit} "
            f"max={dist['max']:.3f}{unit} mean={dist['mean']:.3f}{unit}")


def _fmt_wal(entry):
    return f"{entry['name']} ({_human_bytes(entry['bytes'])})"


def build_report(cache_scan, report_scan, *, max_items=8):
    lines = ['流水线成本审计（只读）', '=' * 40]

    lines.extend(['', '一、sqlite 文件与 WAL 存储成本（data/cache）'])
    lines.append(f"  db 文件合计: {_human_bytes(cache_scan['total_db_bytes'])}")
    lines.append(f"  wal 文件合计: {_human_bytes(cache_scan['total_wal_bytes'])}")
    entries = cache_scan['entries']
    kline = [e for e in entries if e['is_kline'] and e['kind'] == 'db']
    wal_entries = [e for e in entries if e['kind'] == 'wal']
    lines.append(f"  kline 库合计: {_human_bytes(sum(e['bytes'] for e in kline))} "
                 f"（{len(kline)} 个文件）")
    lines.append(f"  WAL 文件数: {len(wal_entries)}；非空 WAL: "
                 f"{sum(1 for e in wal_entries if e['bytes'] > 0)}")
    for err in cache_scan['errors'][:max_items]:
        lines.append('  ! ' + err)
    top = sorted(entries, key=lambda e: e['bytes'], reverse=True)[:max_items]
    lines.append('  体积最大项:')
    for e in top:
        lines.append(f"    - {e['name']} [{e['kind']}] {_human_bytes(e['bytes'])}")
    if kline:
        biggest_kline = max(kline, key=lambda e: e['bytes'])
        lines.append('  最大贡献项: ' + biggest_kline['name'] + ' ' +
                     f"{_human_bytes(biggest_kline['bytes'])}（kline 库）")
    elif entries:
        biggest = max(entries, key=lambda e: e['bytes'])
        lines.append('  最大贡献项: ' + biggest['name'] + ' ' + _human_bytes(biggest['bytes']))
    else:
        lines.append('  最大贡献项: 无（cache 目录为空或不可读）')

    lines.extend(['', '二、run_context timings 耗时分布（秒）'])
    lines.append(f"  扫描文件: {report_scan['files_seen']}；无有限 timings: {report_scan['files_dirty']}")
    for err in report_scan['errors'][:max_items]:
        lines.append('  ! ' + err)
    lines.append('  [冷启动/预热显式键]')
    lines.append(_fmt_dist('cold_start/prewarm', report_scan['cold']))
    lines.append('  [前置阶段代理：quotes/market/prefilter/enrich]')
    lines.append(_fmt_dist('prep_stages(代理)', report_scan['prep']))
    lines.append('  [端到端 total_seconds]')
    lines.append(_fmt_dist('total', report_scan['total']))

    total = report_scan['total']
    prep = report_scan['prep']
    cold = report_scan['cold']
    candidates = []
    if cold['n']:
        candidates.append((cold['max'], '冷启动/预热显式键最大值'))
    if prep['n']:
        candidates.append((prep['p90'], '前置阶段 p90（预热/备料代理）'))
    if total['n']:
        candidates.append((total['max'], '端到端 total 最大值'))
    if candidates:
        value, label = max(candidates, key=lambda item: item[0])
        lines.append(f"  最大耗时贡献项: {label} = {value:.3f}s")
    else:
        lines.append('  最大耗时贡献项: 无有限样本（脏值已由 core.numeric.is_finite 过滤）')
    lines.append('')
    lines.append('  注：timings 不含显式冷启动标记时，前置阶段仅作预热/备料代理，')
    lines.append('      不能等同于冷启动实测；此处不做任何推断性放行结论。')
    return '\n'.join(lines)


def audit(cache_dir=None, reports_dir=None, *, probe_sqlite=False):
    """主入口：返回 (report_text, cache_scan, report_scan)；异常不阻断。"""
    cache_scan = scan_cache(cache_dir or DEFAULT_CACHE)
    report_scan = scan_reports(reports_dir or DEFAULT_REPORTS)
    if probe_sqlite:
        for entry in cache_scan['entries']:
            if entry['kind'] == 'db' and entry['is_kline']:
                entry['ro'] = _sqlite_mode_ro_ok((Path(cache_dir or DEFAULT_CACHE) / entry['name']))
    return build_report(cache_scan, report_scan), cache_scan, report_scan


def main(argv=None):
    parser = argparse.ArgumentParser(description='只读流水线成本审计')
    parser.add_argument('--cache-dir', default=None, help='sqlite 缓存目录（默认 data/cache）')
    parser.add_argument('--reports-dir', default=None, help='run_context 目录（默认 data/reports）')
    parser.add_argument('--probe-sqlite-ro', action='store_true',
                        help='额外用 mode=ro 验证 kline 库可读（仍不写任何数据）')
    args = parser.parse_args(argv)
    report, _, _ = audit(args.cache_dir, args.reports_dir, probe_sqlite=args.probe_sqlite_ro)
    print(report)
    return 0


if __name__ == '__main__':
    sys.exit(main())
