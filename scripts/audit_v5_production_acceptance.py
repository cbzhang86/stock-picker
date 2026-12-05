"""Read-only V5 acceptance audit for reference service and formal recommendations.

Operational availability is deliberately separate from model release.  A late
same-day reference briefing can keep the reference service available, while a
formal recommendation additionally requires an eligible same-run market
snapshot and reviewed OOS evidence.  This command never changes weights or
unlocks a model gate.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.scheduler_receipts_v5 import load_receipts
from core.model_release_evidence_v5 import audit_model_release_evidence
from core.sqlite_read_snapshot import sqlite_read_snapshot
from scripts.audit_v5_scheduler_receipts import audit_receipts


def _trading_days(start, end, trading_day_fn):
    days, unknown = [], []
    cursor = start
    while cursor <= end:
        state = trading_day_fn(cursor)
        if state is True:
            days.append(cursor)
        elif state is not False:
            unknown.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days, unknown


def _snapshot_for_receipt(conn, receipt, *, min_fresh_coverage, max_age_seconds):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_snapshots_v5)')}
    required = {'received_at', 'expected_codes', 'received_codes',
                'scheduler_run_id', 'decision_eligible'}
    if not required <= columns:
        return {'status': 'schema_missing', 'fresh_coverage': None}
    snapshots = conn.execute('''SELECT received_at,source,expected_codes,received_codes,
        amount_unit,decision_eligible
        FROM intraday_snapshots_v5 WHERE scheduler_run_id=?''', (receipt['run_id'],)).fetchall()
    if len(snapshots) != 1:
        return {'status': 'missing' if not snapshots else 'ambiguous', 'fresh_coverage': None}
    received_raw, source, expected, received_count, amount_unit, eligible = snapshots[0]
    try:
        snapshot_at = datetime.fromisoformat(received_raw)
        started = datetime.fromisoformat(receipt['started_at_beijing'])
        finished = datetime.fromisoformat(receipt['finished_at_beijing'])
    except (TypeError, ValueError):
        return {'status': 'invalid_time', 'fresh_coverage': None}
    if (snapshot_at.tzinfo is not None or started.tzinfo is not None or finished.tzinfo is not None or
            not started <= snapshot_at <= finished or
            snapshot_at.date().isoformat() != receipt['scheduled_date'] or
            eligible != 1 or not time(14, 45) <= snapshot_at.time() < time(14, 57) or
            source != 'tencent_quote' or amount_unit != 'CNY_from_10000_CNY' or
            not isinstance(expected, int) or expected <= 0 or
            not isinstance(received_count, int) or not 0 <= received_count <= expected):
        return {'status': 'ineligible', 'snapshot_time': received_raw, 'fresh_coverage': None}
    try:
        universe = conn.execute('''SELECT universe_id,observed_at,source
            FROM intraday_universe_refs_v5 WHERE received_at=?''', (received_raw,)).fetchone()
        observed = datetime.fromisoformat(universe[1]) if universe else None
    except (sqlite3.Error, TypeError, ValueError):
        universe = observed = None
    if (not universe or not universe[0] or not universe[2] or observed.tzinfo is not None or
            observed.date() != snapshot_at.date() or not observed <= snapshot_at or
            (snapshot_at - observed).total_seconds() > 1800):
        return {'status': 'universe_evidence_missing', 'snapshot_time': received_raw,
                'fresh_coverage': None}
    quote_columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
    if 'quote_received_at' not in quote_columns:
        return {'status': 'row_receipt_missing', 'snapshot_time': received_raw,
                'fresh_coverage': None}
    rows = conn.execute('''SELECT code,source_time,quote_received_at FROM intraday_quotes_v5
                           WHERE received_at=?''', (received_raw,)).fetchall()
    if len(rows) != received_count or len({row[0] for row in rows}) != len(rows):
        return {'status': 'row_count_mismatch', 'snapshot_time': received_raw,
                'fresh_coverage': None}
    fresh = 0
    for _, source_raw, row_raw in rows:
        try:
            source_at = datetime.strptime(str(source_raw), '%Y%m%d%H%M%S')
            row_at = datetime.fromisoformat(row_raw)
        except (TypeError, ValueError):
            continue
        age = (snapshot_at - source_at).total_seconds()
        if (source_at.date() == snapshot_at.date() and source_at <= row_at <= snapshot_at and
                row_at.tzinfo is None and 0 <= age <= max_age_seconds):
            fresh += 1
    coverage = fresh / expected
    return {'status': 'verified' if coverage >= min_fresh_coverage else 'coverage_low',
            'snapshot_time': received_raw, 'expected_codes': expected,
            'received_codes': received_count, 'fresh_codes': fresh,
            'fresh_coverage': coverage}


def _model_evidence(path, *, minimum_oos_days):
    return audit_model_release_evidence(path, minimum_oos_days=minimum_oos_days)


def _shadow_maturity(intraday_db, shadow_db, start, end, trading_day_fn):
    """Report frozen score maturity without treating quote proxies as release evidence."""
    try:
        from core.intraday_oos_panel_v5 import build_t1_quote_panel
        from core.tail_shadow_audit_v5 import audit_tail_shadow_history
        from core.tail_shadow_evaluation_v5 import join_shadow_scores, summarize_shadow_models
        history = audit_tail_shadow_history(intraday_db, shadow_db, start, end)
        invalid = [row for row in history if row.get('status') != 'verified']
        if invalid:
            details = ', '.join(f"{row['scheduler_run_id']}={row.get('status')}" for row in invalid[:5])
            raise ValueError('影子历史完整性未通过: ' + details)
        panel = build_t1_quote_panel(intraday_db, start, end,
                                     is_trading_day=trading_day_fn)
        joined = join_shadow_scores(shadow_db, panel)
        summary = summarize_shadow_models(joined, top_n=5)
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        return {'status': 'unavailable', 'reason': str(exc), 'top_n': 5,
                'models': [], 'execution_verified': False, 'costs_applied': False}
    records = summary.astype(object).where(summary.notna(), None).to_dict('records')
    return {'status': 'available', 'reason': None, 'top_n': 5,
            'verified_runs': len(history),
            'models': records, 'execution_verified': False,
            'costs_applied': False,
            'notice': '报价代理成熟度，不参与 production_ready；需统一账本成交与成本证据。'}


def _model_shadow_maturity(intraday_db, model_shadow_db, start, end, trading_day_fn):
    """Report frozen G/ElasticNet OOS maturity without treating quotes as fills."""
    try:
        from core.intraday_oos_panel_v5 import build_t1_quote_panel
        from core.model_shadow_evaluation_v5 import (
            join_model_shadow_scores, summarize_model_shadow,
        )
        panel = build_t1_quote_panel(intraday_db, start, end,
                                     is_trading_day=trading_day_fn)
        joined = join_model_shadow_scores(model_shadow_db, panel)
        summary = summarize_model_shadow(joined, top_n=3)
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        return {'status': 'unavailable', 'reason': str(exc), 'top_n': 3,
                'models': [], 'comparisons_vs_g': [], 'cost_comparisons_vs_g': [],
                'execution_verified': False, 'costs_applied': False,
                'cost_sensitivity_applied': False}
    return {'status': 'available', 'reason': None, **summary,
            'notice': ('冻结模型的 T+1 买一/卖一报价代理成熟度；成本敏感性只采用'
                       '冻结假设，不含数量、排队、部分成交或实际券商费用，'
                       '不参与 production_ready。')}


def _manual_execution_maturity(manual_ledger_db, manual_ledger_id, trading_day_fn):
    """Expose observed manual trades without using selected trades as a model gate."""
    if manual_ledger_id is None:
        return {'status': 'not_configured', 'ledger_id': None,
                'notice': '人工成交账本未指定；不影响推荐服务运行。'}
    if manual_ledger_db is None:
        return {'status': 'unavailable', 'ledger_id': manual_ledger_id,
                'reason': '未指定人工成交账本数据库',
                'notice': '人工成交证据不可用；不把缺失成交推断为未成交或零收益。'}
    try:
        from core.manual_execution_ledger_v5 import audit_manual_ledger
        result = audit_manual_ledger(manual_ledger_db, manual_ledger_id, trading_day_fn)
        result = json.loads(json.dumps(
            result, ensure_ascii=False,
            default=lambda value: value.isoformat() if isinstance(value, (date, datetime)) else str(value)))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        return {'status': 'unavailable', 'ledger_id': manual_ledger_id,
                'reason': str(exc),
                'notice': '人工成交证据不可用；不把缺失成交推断为未成交或零收益。'}
    return {'status': 'available', **result,
            'notice': ('实际人工选择后的成交可用于账户净收益复核，但存在人工选择效应，'
                       '不单独参与 model_ready 或 production_ready。')}


def audit_production_acceptance(receipts_dir, intraday_db, start, end, *,
                                minimum_trading_days=5, minimum_oos_days=60,
                                min_fresh_coverage=0.98, max_age_seconds=120,
                                model_evidence_path=None, shadow_db=None, trading_day_fn=None,
                                shadow_start=None, model_shadow_db=None,
                                 manual_ledger_db=None, manual_ledger_id=None,
                                universe_db=None, universe_status_db=None,
                                model_gate_reasons=None):
    if not 0 < min_fresh_coverage <= 1 or max_age_seconds <= 0:
        raise ValueError('快照覆盖率或时效阈值无效')
    if trading_day_fn is None:
        from core.trading_calendar import is_trading_day_readonly
        trading_day_fn = is_trading_day_readonly
    days, unknown = _trading_days(start, end, trading_day_fn)
    scheduler = audit_receipts(receipts_dir, start, end,
                               min_trading_days=minimum_trading_days,
                               trading_day_fn=trading_day_fn)
    receipts, receipt_errors = load_receipts(receipts_dir)
    successes = {row['scheduled_date']: row for row in receipts
                 if row.get('phase') == 'finished' and row.get('outcome') == 'briefing_ready'
                 and row.get('exit_code') == 0}
    snapshots, snapshot_errors = [], []
    try:
        with sqlite_read_snapshot(intraday_db, missing_as_sqlite_error=True) as conn:
            for day in days:
                receipt = successes.get(day.isoformat())
                row = ({'status': 'receipt_missing', 'fresh_coverage': None} if receipt is None
                       else _snapshot_for_receipt(conn, receipt,
                                                  min_fresh_coverage=min_fresh_coverage,
                                                  max_age_seconds=max_age_seconds))
                snapshots.append({'date': day.isoformat(), **row})
    except (OSError, sqlite3.Error, ValueError) as exc:
        snapshot_errors.append(str(exc))
        snapshots = [{'date': day.isoformat(), 'status': 'database_unavailable',
                      'fresh_coverage': None} for day in days]
    formal_data_ready = (scheduler['coverage_passed'] and
                         len(days) >= minimum_trading_days and not unknown and not receipt_errors
                         and not snapshot_errors and all(row['status'] == 'verified' for row in snapshots))
    shadow_days = []
    shadow_maturity = None
    model_challenger_maturity = None
    if shadow_db is not None:
        from core.tail_shadow_audit_v5 import audit_tail_shadow_collection
        for day in days:
            receipt = successes.get(day.isoformat())
            row = ({'status': 'receipt_missing'} if receipt is None else
                   audit_tail_shadow_collection(intraday_db, shadow_db, receipt['run_id']))
            shadow_days.append({'date': day.isoformat(), **row})
        shadow_start = shadow_start or start
        if shadow_start > start or shadow_start > end:
            raise ValueError('影子评分起始日期无效')
        shadow_maturity = _shadow_maturity(
            intraday_db, shadow_db, shadow_start, end, trading_day_fn)
        shadow_maturity['start'] = shadow_start.isoformat()
        shadow_maturity['end'] = end.isoformat()
    if model_shadow_db is not None:
        model_shadow_start = shadow_start or start
        model_challenger_maturity = _model_shadow_maturity(
            intraday_db, model_shadow_db, model_shadow_start, end, trading_day_fn)
        model_challenger_maturity['start'] = model_shadow_start.isoformat()
        model_challenger_maturity['end'] = end.isoformat()
    manual_execution_maturity = _manual_execution_maturity(
        manual_ledger_db, manual_ledger_id, trading_day_fn)
    pit_coverage = None
    if universe_db is not None and universe_status_db is not None:
        from core.pit_coverage_audit_v5 import audit_pit_coverage
        pit_coverage = audit_pit_coverage(
            universe_db, universe_status_db,
            as_of=datetime.combine(end, time(14, 50)), expected_sessions=days,
            min_history_sessions=minimum_oos_days)
    evidence_ready, evidence_reasons, evidence = _model_evidence(
        model_evidence_path, minimum_oos_days=minimum_oos_days)
    if model_gate_reasons is None:
        from core.data_quality_monitor import DataQualityMonitor
        model_gate_reasons = [reason for reason in (
            DataQualityMonitor.short_model_validation_reason(),
            DataQualityMonitor.liq_dev_decision_time_reason()) if reason]
    model_ready = evidence_ready and not model_gate_reasons
    return {'version': 1, 'start': start.isoformat(), 'end': end.isoformat(),
            'reference_service_ready': scheduler['coverage_passed'],
            'formal_data_ready': formal_data_ready, 'model_ready': model_ready,
            'production_ready': formal_data_ready and model_ready,
            'scheduler': scheduler, 'snapshot_days': snapshots,
            'snapshot_errors': snapshot_errors, 'calendar_unknown_days': unknown,
            'shadow_research_days': shadow_days,
            'shadow_maturity': shadow_maturity,
            'model_challenger_maturity': model_challenger_maturity,
            'manual_execution_maturity': manual_execution_maturity,
            'pit_universe_coverage': pit_coverage,
            'model_gate_reasons': list(model_gate_reasons),
            'model_evidence_reasons': evidence_reasons,
            'model_evidence_summary': evidence,
            'notice': ('reference_service_ready 只表示同日参考简报可用；production_ready '
                       '还要求正式时点数据和经人工批准的独立样本外模型证据。')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', type=date.fromisoformat, required=True)
    parser.add_argument('--end', type=date.fromisoformat, required=True)
    parser.add_argument('--receipts', type=Path,
                        default=ROOT / 'data' / 'run_state' / 'v5_scheduler')
    parser.add_argument('--intraday-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'intraday_quotes_v5.db')
    parser.add_argument('--model-evidence', type=Path)
    parser.add_argument('--shadow-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'tail_shadow_v5.db')
    parser.add_argument('--model-shadow-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'model_shadow_v5.db')
    parser.add_argument('--manual-ledger-db', type=Path,
                        default=ROOT / 'data' / 'run_state' / 'v5_manual_trade_ledger.db')
    parser.add_argument('--manual-ledger-id',
                        help='可选：把指定人工成交账本的成熟度加入只读验收输出')
    parser.add_argument('--universe-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'universe_v5.db')
    parser.add_argument('--universe-status-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'universe_status_v5.db')
    parser.add_argument('--minimum-trading-days', type=int, default=5)
    parser.add_argument('--minimum-oos-days', type=int, default=60)
    parser.add_argument('--min-fresh-coverage', type=float, default=0.98)
    parser.add_argument('--max-age-seconds', type=int, default=120)
    args = parser.parse_args()
    result = audit_production_acceptance(
        args.receipts, args.intraday_db, args.start, args.end,
        minimum_trading_days=args.minimum_trading_days,
        minimum_oos_days=args.minimum_oos_days,
        min_fresh_coverage=args.min_fresh_coverage,
        max_age_seconds=args.max_age_seconds,
        model_evidence_path=args.model_evidence,
        shadow_db=args.shadow_db, model_shadow_db=args.model_shadow_db,
        manual_ledger_db=args.manual_ledger_db, manual_ledger_id=args.manual_ledger_id,
        universe_db=args.universe_db, universe_status_db=args.universe_status_db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['production_ready'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
