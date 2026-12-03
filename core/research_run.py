"""End-to-end quote replay with immutable ledger output and defined metrics."""
import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from core.ledger_metrics import performance_from_ledger
from core.execution_costs_v5 import OrderFeeAccumulator, fee_schedule
from core.ledger_store import load_ledger, save_ledger
from core.quote_replay import audit_halted_marks, replay
from core.recommendation_cohort_v5 import reconcile_signals
from core.signal_order_v5 import order_from_signal, verified_signal_fields
from core.t1_exit_audit_v5 import audit_closed_lot_exits, audit_open_lots_t1, audit_t1_discipline, index_session_halts


def event_digest(events):
    """Hash a canonical replay input; this does not verify source authenticity."""
    def encode(value):
        if is_dataclass(value) and not isinstance(value, type):
            return {'__dataclass__': type(value).__name__, 'fields': encode(asdict(value))}
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                raise ValueError('事件时间必须为无时区北京时间')
            return {'__datetime__': value.isoformat()}
        if isinstance(value, date):
            return {'__date__': value.isoformat()}
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError('事件金额无效')
            return {'__decimal__': str(value)}
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('事件数字无效')
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [encode(item) for item in value]
        if isinstance(value, dict) and all(isinstance(k, str) for k in value):
            return {'__mapping__': [[k, encode(value[k])] for k in sorted(value)]}
        raise ValueError('事件包含不可哈希的类型')
    payload = json.dumps(encode(events), sort_keys=True, ensure_ascii=False,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _serialize_signal(signal):
    return {'code': signal['code'], 'source': signal['source'], 'price': str(signal['price']),
            'signal_time': signal['signal_time'].isoformat(), 'quote_time': signal['quote_time'].isoformat(),
            'quote_available_at': signal['quote_available_at'].isoformat()}


def _check_signal_order(order, evidence, is_trading_day):
    expected = order_from_signal(evidence, order_id=order.order_id, submitted_at=order.submitted_at,
                                 limit_price=order.limit_price, quantity=order.quantity,
                                 is_trading_day=is_trading_day)
    if any(getattr(order, field) != getattr(expected, field) for field in
           ('code', 'side', 'signal_time', 'signal_price', 'arrival_price', 'arrival_time')):
        raise ValueError('委托与信号证据不一致')


def _order_signal_record(order_id, signal):
    record = _serialize_signal(signal)
    record['signal_price'] = record.pop('price')
    return {'order_id': order_id, **record}


def _reconcile_run_signals(signals, ledger, is_trading_day):
    marks = {mark['time'].date(): mark['time'] for mark in ledger.marks}
    for signal in signals:
        decision = signal['signal_time']
        mark = marks.get(decision.date())
        if mark is None or mark < decision:
            raise ValueError('信号日缺少对应估值或信号晚于估值')
    return reconcile_signals(signals, ledger, is_trading_day)


def _check_halt_dates(halts, ledger):
    marked = {row['time'].date() for row in ledger.marks}
    if any(day not in marked for _, day in halts):
        raise ValueError('全天停牌证据日期须在账本估值区间内')


def verify_saved_session_halts(metadata, ledger, is_trading_day):
    stored = metadata.get('session_halts_v5')
    if stored is None:
        return {}
    if not isinstance(stored, dict) or not isinstance(stored.get('records'), list):
        raise ValueError('全天停牌证据存档格式无效')
    records = stored['records']
    if stored.get('sha256') != event_digest(records):
        raise ValueError('全天停牌证据摘要不匹配')
    halts = index_session_halts(records, is_trading_day)
    _check_halt_dates(halts, ledger)
    return halts


def run_research(events, initial_cash, is_trading_day, fee_for_fill, *, db_path, run_id, metadata, can_cancel=None,
                 risk_for_order=None, signals=None, session_halts=()):
    """Save an immutable replay with an optional declared cohort including unsubmitted signals."""
    required = {'data_source', 'data_hash', 'strategy_version', 'execution_model', 'cost_model'}
    if not isinstance(metadata, dict) or not required <= set(metadata) or any(not metadata[k] for k in required):
        raise ValueError('研究记录缺少数据、策略、执行或成本版本')
    if {'signal_cohort_v5', 'observed_orders_v5', 'session_halts_v5',
            'cost_schedule_v5'} & metadata.keys():
        raise ValueError('信号清单、委托行情、费用费率及停牌存档由研究回放生成')
    halts = index_session_halts(session_halts, is_trading_day)
    cohort = None if signals is None else [verified_signal_fields(signal, is_trading_day) for signal in signals]
    declared = {} if cohort is None else {(row['code'], row['signal_time']): row for row in cohort}
    if cohort is not None and len(declared) != len(cohort):
        raise ValueError('信号代码和时间必须唯一')
    events = list(events)
    digest = event_digest(events)
    if 'events_sha256' in metadata and metadata['events_sha256'] != digest:
        raise ValueError('声明的回放事件摘要不匹配')
    signal_records = []
    for event in events:
        evidence = event.get('signal_evidence') if isinstance(event, dict) else None
        if evidence is None:
            if cohort is not None and isinstance(event, dict) and event.get('type') == 'order' and event['order'].side == 'buy':
                raise ValueError('买单缺少声明信号的报价证据')
            continue
        if event.get('type') != 'order' or 'order' not in event:
            raise ValueError('信号证据必须关联委托事件')
        order = event['order']
        evidence = verified_signal_fields(evidence, is_trading_day)
        _check_signal_order(order, evidence, is_trading_day)
        if cohort is not None:
            match = declared.get((order.code, order.signal_time))
            if match != evidence:
                raise ValueError('买单证据与声明的信号不一致')
            evidence = match
        signal_records.append(_order_signal_record(order.order_id, evidence))
    if 'signal_evidence' in metadata and metadata['signal_evidence'] != signal_records:
        raise ValueError('声明的信号证据与回放事件不一致')
    metadata = {**metadata, 'events_sha256': digest, 'signal_evidence': signal_records}
    if isinstance(fee_for_fill, Mapping) and fee_for_fill:
        accumulators = list(fee_for_fill.values())
        if all(isinstance(item, OrderFeeAccumulator) for item in accumulators):
            schedules = [fee_schedule(item) for item in accumulators]
            if any(item != schedules[0] for item in schedules[1:]):
                raise ValueError('同一研究运行使用了不一致的费用费率表')
            metadata['cost_schedule_v5'] = schedules[0]
    observations = {}

    def observe(order_id, evidence):
        observations.setdefault(order_id, evidence)

    ledger, _ = replay(events, initial_cash, is_trading_day, fee_for_fill, can_cancel=can_cancel,
                       risk_for_order=risk_for_order, observe=observe, session_halts=halts)
    if halts:
        _check_halt_dates(halts, ledger)
        halt_records = [halts[key] for key in sorted(halts)]
        metadata['session_halts_v5'] = {'records': halt_records, 'sha256': event_digest(halt_records)}
    metadata['observed_orders_v5'] = {oid: {
        key: value.isoformat() if isinstance(value, datetime) else str(value) if isinstance(value, Decimal) else value
        for key, value in observation.items()} for oid, observation in observations.items()}
    if cohort is not None:
        _reconcile_run_signals(cohort, ledger, is_trading_day)
        records = [_serialize_signal(signal) for signal in cohort]
        metadata['signal_cohort_v5'] = {'records': records, 'sha256': event_digest(records)}
    metrics = performance_from_ledger(ledger)
    save_ledger(db_path, run_id, ledger, metadata=metadata)
    return metrics


def verify_saved_signal_cohort(metadata, ledger, is_trading_day):
    """Reconcile a stored signal digest, decision timestamps and every buy order."""
    cohort = metadata.get('signal_cohort_v5')
    if not isinstance(cohort, dict) or not isinstance(cohort.get('records'), list):
        raise ValueError('研究记录缺少完整信号清单')
    records = cohort['records']
    if cohort.get('sha256') != event_digest(records):
        raise ValueError('信号清单摘要不匹配')
    timestamp_fields = ('signal_time', 'quote_time', 'quote_available_at')
    signals = [verified_signal_fields({**item, **{key: datetime.fromisoformat(item[key]) for key in timestamp_fields}},
                                      is_trading_day) for item in records]
    rows = _reconcile_run_signals(signals, ledger, is_trading_day)
    order_records = metadata.get('signal_evidence', [])
    order_evidence = {item['order_id']: item for item in order_records}
    if len(order_evidence) != len(order_records):
        raise ValueError('存有重复的委托信号证据')
    for signal in rows:
        order_id = signal['order_id']
        if order_id is None:
            continue
        _check_signal_order(ledger.orders[order_id], signal, is_trading_day)
        saved = order_evidence.pop(order_id, None)
        if saved != _order_signal_record(order_id, signal):
            raise ValueError('买单证据与声明的信号不一致')
    if order_evidence:
        raise ValueError('存有无法对应到账本的信号证据')
    return rows, cohort['sha256']


def audit_research_cohort(db_path, run_id, is_trading_day):
    """Rebuild the saved simulated cohort and T+1 audit without writing to SQLite."""
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute('SELECT metadata FROM ledger_runs_v5 WHERE run_id=?', (run_id,)).fetchone()
    if row is None:
        raise KeyError(run_id)
    metadata = json.loads(row[0])
    ledger = load_ledger(db_path, run_id, is_trading_day)
    rows, cohort_hash = verify_saved_signal_cohort(metadata, ledger, is_trading_day)
    halts = verify_saved_session_halts(metadata, ledger, is_trading_day)
    return {'signals': rows, 'closed_lot_exits': audit_closed_lot_exits(ledger, is_trading_day)['closed_lots'],
            'open_lot_exits': audit_open_lots_t1(ledger, is_trading_day) if ledger._last_event is not None else [],
            't1_discipline': audit_t1_discipline(ledger, is_trading_day, session_halts=halts),
            'halt_valuation_marks': audit_halted_marks(ledger, halts),
            'signal_cohort_sha256': cohort_hash}
