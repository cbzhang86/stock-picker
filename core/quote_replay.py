"""Replay explicit timestamped events; never infer fills from daily candles.

Level-one depth is an optimistic upper bound: queue position and competing
orders are unknown. Callers must provide independently verified order rules,
transaction fees and point-in-time marks.
"""
from core.continuous_execution import execute_from_quote
from core.execution_costs_v5 import OrderFeeAccumulator
from core.execution_ledger import ExecutionLedger
from datetime import datetime, time, timedelta


HALT_MARK_METHOD = 'carry_forward_after_full_session_halt'


def carry_halted_position(code, previous_mark, cash_distributions, at):
    """Carry the last observed close through a documented whole-session halt."""
    basis = previous_mark['price_evidence'].get(code) if previous_mark is not None else None
    if basis is None:
        raise ValueError('全天停牌持仓缺少前一交易日估值依据')
    if any(row['code'] == code and previous_mark['time'] < row['time'] <= at for row in cash_distributions):
        raise ValueError('停牌期间发生现金分派，无法直接沿用停牌前估值')
    return {**basis, 'valuation_method': HALT_MARK_METHOD}


def audit_halted_marks(ledger, session_halts):
    """Verify saved carry-forward prices and expose dates with stale marks."""
    rows = []
    previous = None
    for mark in ledger.marks:
        at = mark['time']
        for code, evidence in mark['price_evidence'].items():
            halt = session_halts.get((code, at.date()))
            if halt is None:
                if evidence.get('valuation_method') is not None:
                    raise ValueError('缺少停牌证据的估值不得沿用历史收盘价')
                continue
            expected = carry_halted_position(code, previous, ledger.cash_distributions, at)
            if evidence != expected or evidence['market_time'].date() >= at.date():
                raise ValueError('全天停牌持仓估值与前一交易日证据不一致')
            rows.append({'code': code, 'marked_at': at.isoformat(),
                         'observed_close_at': evidence['market_time'].isoformat(), 'halt_source': halt['source']})
        previous = mark
    return rows


def replay(events, initial_cash, is_trading_day, fee_for_fill, can_cancel=None, risk_for_order=None, observe=None,
           session_halts=None):
    if not callable(fee_for_fill):
        accumulators = [fee for fee in fee_for_fill.values() if isinstance(fee, OrderFeeAccumulator)]
        if len({id(fee) for fee in accumulators}) != len(accumulators):
            raise ValueError('不同订单不能共用费用累加器')
        if any(fee.notional != 0 or fee.commission_charged != 0 or
               fee.transfer_charged != 0 or fee.stamp_charged != 0 for fee in accumulators):
            raise ValueError('新回放必须使用全新的费用累加器')
    ledger = ExecutionLedger(initial_cash, is_trading_day=is_trading_day, can_cancel=can_cancel)
    halts = session_halts or {}
    halt_days_by_code = {}
    for (code, day), halt in halts.items():
        halt_days_by_code.setdefault(code, []).append((day, datetime.fromisoformat(halt['known_by'])))

    def known_next_session_halt(code, submitted):
        deadline = min((day for day, known in halt_days_by_code.get(code, ())
                        if day > submitted.date() and known <= submitted), default=None)
        if deadline is None:
            return False
        cursor = submitted.date() + timedelta(days=1)
        while cursor < deadline:
            if is_trading_day(cursor) is not False:
                return False
            cursor += timedelta(days=1)
        return True

    marks = [ledger.initial_cash]
    mark_dates = []
    last_time = None
    for event in events:
        at = event['time']
        if last_time is not None and at < last_time:
            raise ValueError('回放事件必须按时间顺序排列')
        last_time = at
        kind = event['type']
        if kind == 'order':
            order = event['order']
            if order.submitted_at != at:
                raise ValueError('委托事件时间不一致')
            if not callable(fee_for_fill):
                fee = fee_for_fill.get(order.order_id)
                if isinstance(fee, OrderFeeAccumulator) and fee.side != order.side:
                    raise ValueError('费用累加器方向与委托不一致')
            reasons = []
            if (order.code, at.date()) in halts:
                reasons = ['公告记录为全天停牌']
            elif order.side == 'buy' and known_next_session_halt(order.code, at):
                reasons = ['委托时已知下一交易日全天停牌']
            elif order.side == 'buy':
                if risk_for_order is None:
                    raise ValueError('买单必须提供风险评估')
                reasons = risk_for_order(ledger, order, event)
                if not isinstance(reasons, list):
                    raise ValueError('风险评估必须返回拒单原因列表')
            ledger.submit(order)
            if reasons:
                ledger.orders[order.order_id].rejected_reason = '; '.join(map(str, reasons))
        elif kind == 'cancel':
            ledger.cancel(event['order_id'], at)
        elif kind == 'cash_distribution':
            ledger.credit_cash_distribution(
                event['code'], at, record_date=event['record_date'], ex_date=event['ex_date'],
                net_per_share=event['net_per_share'],
                available_at=event['available_at'], source=event['source'])
        elif kind == 'quote':
            quote = event['quote']
            if quote.get('available_at') != at:
                raise ValueError('报价可用时间与事件时间不一致')
            # A mapping supplies one fee accumulator per order. A callable must
            # be pure: it is invoked before the ledger commits a fill.
            for item in event.get('orders', []):
                oid = item['order_id']
                if ledger.orders[oid].rejected_reason:
                    continue
                fee = (lambda quantity, price: fee_for_fill(oid, quantity, price)) if callable(fee_for_fill) else fee_for_fill[oid]
                execute_from_quote(ledger, oid, quote,
                                   fee,
                                   rule_evidence=item.get('rule_evidence'), observe=observe)
        elif kind == 'mark':
            if is_trading_day(at.date()) is not True or at.time() < time(15):
                raise ValueError('收盘估值须在已确认的交易日15:00后')
            if mark_dates and at.date() <= mark_dates[-1]:
                raise ValueError('每日只能记录一次收盘估值')
            held = {code for code, lots in ledger.lots.items() if any(lot['quantity'] for lot in lots)}
            evidence = {}
            for code in held:
                record = event['prices'].get(code)
                if (code, at.date()) in halts:
                    if code in event['prices']:
                        raise ValueError('全天停牌持仓不得提交当日收盘价格')
                    previous = ledger.marks[-1] if ledger.marks else None
                    evidence[code] = carry_halted_position(code, previous, ledger.cash_distributions, at)
                    continue
                if not isinstance(record, dict) or not record.get('source'):
                    raise ValueError('持仓估值缺少来源或可用时间')
                if 'valuation_method' in record:
                    raise ValueError('估值口径由回放生成')
                market_time, available_at = record.get('market_time'), record.get('available_at')
                if (market_time is None or available_at is None or market_time.date() != at.date() or
                        market_time.time() < time(15) or market_time > available_at or available_at > at):
                    raise ValueError('收盘估值时间不可验证或晚于估值时点')
                evidence[code] = dict(record)
            mark_prices = {code: evidence[code]['price'] for code in held}
            value = ledger.equity(mark_prices)
            marks.append(value)
            ledger.marks.append({'time': at, 'equity': value, 'prices': mark_prices, 'price_evidence': evidence})
            mark_dates.append(at.date())
        else:
            raise ValueError('未知回放事件')
        # Marks and unfilled quotes are events too: restoring the run must not
        # allow later decisions to be inserted before information already seen.
        ledger._last_event = at
    if mark_dates:
        day = mark_dates[0]
        observed = set(mark_dates)
        while day <= mark_dates[-1]:
            trading = is_trading_day(day)
            if trading is None or (trading is True and day not in observed):
                raise ValueError('交易日历未知或缺少每日估值')
            day += timedelta(days=1)
    return ledger, marks
