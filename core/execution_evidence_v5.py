"""Structural audit of saved research quotes, non-fills and explicit costs."""
from datetime import datetime, timedelta
from decimal import Decimal

from core.ashare_session import continuous_session_end
from core.execution_costs_v5 import accumulator_from_schedule
from core.ledger_metrics import audit_marked_equity
from core.quote_replay import audit_halted_marks
from core.research_run import verify_saved_signal_cohort, verify_saved_session_halts
from core.t1_exit_audit_v5 import audit_t1_discipline


def _quote_evidence_valid(order, evidence, source_at, received_at, rule_at):
    times = (source_at, received_at, rule_at)
    if any(not isinstance(at, datetime) or at.tzinfo is not None for at in times):
        return False
    if any(not isinstance(evidence.get(key), str) or not evidence[key].strip()
           for key in ('quote_source', 'rule_source')):
        return False
    seconds = timedelta(seconds=5)
    session_end = continuous_session_end(received_at)
    return (continuous_session_end(order.submitted_at) is not None and
            session_end is not None and session_end == continuous_session_end(source_at) and
            source_at.date() == order.submitted_at.date() and
            order.submitted_at < source_at <= received_at <= source_at + seconds and
            order.submitted_at - seconds <= rule_at <= order.submitted_at and
            (order.canceled_at is None or received_at <= order.canceled_at))


def _observed_order(order, recorded):
    try:
        times = [datetime.fromisoformat(recorded[key]) for key in
                 ('quote_time', 'quote_available_at', 'rule_checked_at')]
        shares, price = recorded['displayed_shares'], Decimal(recorded['displayed_price'])
        return (recorded.get('quote_depth_unit') == 'shares' and type(shares) is int and shares >= 0 and
                price.is_finite() and price >= 0 and
                (shares == 0 or price > 0) and _quote_evidence_valid(order, recorded, *times))
    except (TypeError, KeyError, ValueError, ArithmeticError):
        return False


def _cost_breakdown_valid(order, fill, schedule):
    fees = fill.get('fee_components', {})
    required = ('commission', 'transfer', 'stamp', 'total')
    if any(not isinstance(fees.get(key), Decimal) or not fees[key].is_finite() or fees[key] < 0
           for key in required):
        return False
    if not (sum(fees[key] for key in required[:3]) == fees['total'] == fill['fee'] and
            (order.side != 'buy' or fees['stamp'] == 0)):
        return False
    try:
        accumulator = accumulator_from_schedule(order.side, schedule)
        accumulator.replay_fills(order.fills)
    except (TypeError, ValueError, ArithmeticError):
        return False
    return True


def audit_execution_evidence(ledger, metadata, is_trading_day):
    """Check evidence for each simulated fill and at least one observed quote per active order.

    An observed quote does not prove full window coverage, queue position, the
    provider's unit or applicable broker rates. These need separate evidence.
    """
    issues = []
    try:
        signals, _ = verify_saved_signal_cohort(metadata, ledger, is_trading_day)
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        signals = None
        issues.append(str(exc))
    observed = metadata.get('observed_orders_v5')
    if not isinstance(observed, dict):
        observations = {}
        issues.append('账本缺少委托行情观察记录')
    else:
        observations = observed
    active = [order for order in ledger.orders.values() if not order.rejected_reason]
    missing_orders = [order.order_id for order in active if not _observed_order(order, observations.get(order.order_id))]
    if missing_orders:
        issues.append('部分委托缺少已记录的有效盘口观察')
    if set(observations) - set(ledger.orders):
        issues.append('存在无法对应到账本的盘口观察')

    quote_gaps, cost_gaps = [], []
    schedule = metadata.get('cost_schedule_v5')
    for order in ledger.orders.values():
        for sequence, fill in enumerate(order.fills):
            key = {'order_id': order.order_id, 'fill_sequence': sequence}
            depth = fill.get('displayed_shares')
            if (fill.get('quote_depth_unit') != 'shares' or type(depth) is not int or depth < fill['quantity'] or
                    fill.get('quote_available_at') != fill['time'] or not _quote_evidence_valid(
                        order, fill, fill.get('quote_time'), fill.get('quote_available_at'), fill.get('rule_checked_at'))):
                quote_gaps.append(key)
            if not _cost_breakdown_valid(order, fill, schedule):
                cost_gaps.append(key)
    if quote_gaps:
        issues.append('部分成交缺少盘口源、数量单位或时点证据')
    if cost_gaps:
        issues.append('部分成交缺少可按冻结费率重放的费用分项')
    missing_t1 = []
    missing_after_halt = []
    t1_halts = []
    halt_valuation_marks = []
    if signals is not None:
        try:
            halts = verify_saved_session_halts(metadata, ledger, is_trading_day)
            exit_cohorts = audit_t1_discipline(ledger, is_trading_day, session_halts=halts)['cohorts']
            halt_valuation_marks = audit_halted_marks(ledger, halts)
        except (ValueError, ArithmeticError) as exc:
            issues.append(f'T+1 退出证据无法对账：{exc}')
        else:
            missing_t1 = [{'code': row['code'], 't1_date': row['t1_date'].isoformat()}
                          for row in exit_cohorts if row['missing_t1_sell_attempt']]
            t1_halts = [row['t1_halt_evidence'] for row in exit_cohorts if row['t1_halt_evidence']]
            missing_after_halt = [{'code': row['code'], 'review_date': row['post_halt_review_date'].isoformat()}
                                  for row in exit_cohorts if row['missing_post_halt_sell_attempt']]
            if missing_t1:
                issues.append('部分已到期持仓缺少 T+1 连续竞价卖出委托记录')
            if missing_after_halt:
                issues.append('全天停牌后首个未记录全天停牌的交易日缺少连续竞价卖出委托')
        try:
            audit_marked_equity(ledger)
        except (ValueError, ArithmeticError) as exc:
            issues.append(str(exc))
    return {'issues': issues, 'declared_signals': len(signals) if signals is not None else None,
            'orders_without_quote_evidence': missing_orders,
            'fills_without_quote_evidence': quote_gaps, 'fills_without_fee_breakdown': cost_gaps,
            'missing_t1_sell_attempts': missing_t1, 't1_halt_evidence': t1_halts,
            'missing_post_halt_sell_attempts': missing_after_halt, 'halt_valuation_marks': halt_valuation_marks}
