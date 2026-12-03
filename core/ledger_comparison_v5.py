"""Compare immutable research ledgers under the same declared assumptions."""
import json
import math
import sqlite3
import statistics
from contextlib import closing
from pathlib import Path

from core.execution_evidence_v5 import audit_execution_evidence
from core.ledger_store import load_ledger
from core.ledger_metrics import performance_from_ledger
from core.research_gate import compare_candidate


def compare_ledger_runs(db_path, candidate_id, baseline_id, *, is_trading_day,
                        execution_verified, point_in_time_verified, min_days=60, seed=0):
    """Compare net equity returns; metadata equality is necessary, not proof."""
    if not candidate_id or not baseline_id or candidate_id == baseline_id:
        raise ValueError('候选和基准必须是不同的研究记录')
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        def metadata(run_id):
            row = conn.execute('SELECT metadata FROM ledger_runs_v5 WHERE run_id=?', (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            data = json.loads(row[0])
            if not isinstance(data, dict):
                raise ValueError('研究记录元数据无效')
            return data
        candidate_meta, baseline_meta = metadata(candidate_id), metadata(baseline_id)
    for key in ('data_source', 'data_hash', 'execution_model', 'cost_model'):
        if not candidate_meta.get(key) or candidate_meta.get(key) != baseline_meta.get(key):
            raise ValueError(f'基准与候选的 {key} 缺失或不一致')
    if candidate_meta.get('cost_schedule_v5') != baseline_meta.get('cost_schedule_v5'):
        raise ValueError('基准与候选的冻结费用费率表不一致')
    if not candidate_meta.get('strategy_version') or not baseline_meta.get('strategy_version'):
        raise ValueError('研究记录缺少策略版本')
    if candidate_meta.get('session_halts_v5') != baseline_meta.get('session_halts_v5'):
        raise ValueError('候选与基准的全天停牌证据不一致')
    for key in ('oos_start', 'oos_end'):
        if candidate_meta.get(key) != baseline_meta.get(key):
            raise ValueError(f'候选与基准的 {key} 不一致')
    candidate = load_ledger(db_path, candidate_id, is_trading_day)
    baseline = load_ledger(db_path, baseline_id, is_trading_day)
    if candidate.initial_cash != baseline.initial_cash:
        raise ValueError('初始资金不一致')

    def distributions(ledger):
        fields = ('code', 'record_date', 'time', 'available_at', 'source', 'net_per_share')
        return sorted(tuple(row[field] for field in fields) for row in getattr(ledger, 'cash_distributions', ()))

    if distributions(candidate) != distributions(baseline):
        raise ValueError('候选与基准的现金分派事件输入不一致')

    def daily(ledger):
        if not ledger.marks:
            raise ValueError('缺少逐日净值')
        metrics = performance_from_ledger(ledger)
        values = [float(ledger.initial_cash)] + [float(row['equity']) for row in ledger.marks]
        if any(not math.isfinite(x) or x <= 0 for x in values):
            raise ValueError('净值无效')
        return metrics, [b / a - 1 for a, b in zip(values, values[1:])]
    candidate_metrics, candidate_returns = daily(candidate)
    baseline_metrics, baseline_returns = daily(baseline)
    dates = [row['time'].date() for row in candidate.marks]
    baseline_dates = [row['time'].date() for row in baseline.marks]
    if dates != baseline_dates:
        raise ValueError('候选与基准的净值日期不一致')
    for day, candidate_mark, baseline_mark in zip(dates, candidate.marks, baseline.marks):
        if candidate_mark['time'] != baseline_mark['time']:
            raise ValueError(f'{day} 组合估值时点不一致')
        candidate_prices = candidate_mark.get('price_evidence', {})
        baseline_prices = baseline_mark.get('price_evidence', {})
        for code in candidate_prices.keys() & baseline_prices.keys():
            fields = ('price', 'market_time', 'available_at', 'source', 'valuation_method')
            if any(candidate_prices[code].get(field) != baseline_prices[code].get(field) for field in fields):
                raise ValueError(f'{day} 共同持仓 {code} 的估值价格、行情时点、可用时点或来源不一致（含估值口径）')
    result = compare_candidate(candidate_returns, baseline_returns, dates,
                               execution_verified=execution_verified, point_in_time_verified=point_in_time_verified,
                               is_trading_day=is_trading_day, min_days=min_days, seed=seed,
                               oos_start=candidate_meta.get('oos_start'), oos_end=candidate_meta.get('oos_end'))
    result['version'] = 1
    result['candidate_id'], result['baseline_id'] = candidate_id, baseline_id
    result['oos_start'], result['oos_end'] = (candidate_meta.get('oos_start'),
                                               candidate_meta.get('oos_end'))
    result['oos_trading_days'] = len(dates)
    result['candidate_daily_net_expectancy'] = statistics.fmean(candidate_returns)
    result['baseline_daily_net_expectancy'] = statistics.fmean(baseline_returns)
    result['execution_verified'] = execution_verified is True
    result['point_in_time_verified'] = point_in_time_verified is True
    result['candidate_metrics'], result['baseline_metrics'] = candidate_metrics, baseline_metrics
    evidence = {'candidate': audit_execution_evidence(candidate, candidate_meta, is_trading_day),
                'baseline': audit_execution_evidence(baseline, baseline_meta, is_trading_day)}
    result['execution_evidence'] = evidence
    for role, report in evidence.items():
        if report['issues']:
            name = '候选' if role == 'candidate' else '基准'
            result['reasons'].extend(f'{name}账本：{reason}' for reason in report['issues'])
            result['passed'] = False
    return result
