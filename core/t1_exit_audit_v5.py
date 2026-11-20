"""Audit T+1 intent, partial execution and outstanding quantities."""
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from core.ashare_session import continuous_session_end
from core.exit_attribution_v5 import exit_attribution


def index_session_halts(records, is_trading_day):
    """Normalize explicit whole-session halts documented before the auction."""
    indexed = {}
    for item in records:
        if not isinstance(item, dict):
            raise ValueError('全天停牌证据格式无效')
        try:
            code, label, source = item['code'], item['date'], item['source']
            if not isinstance(source, str):
                raise ValueError('需要公告链接')
            day, known = date.fromisoformat(label), datetime.fromisoformat(item['known_by'])
            url = urlsplit(source)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('全天停牌证据字段无效') from exc
        if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
                label != day.isoformat() or known.tzinfo is not None or
                known > datetime.combine(day, time(9, 15)) or is_trading_day(day) is not True or
                url.scheme != 'https' or not url.netloc or item.get('scope') != 'full_session'):
            raise ValueError('全天停牌范围、公告来源或竞价前可用时间无效')
        key = (code, day)
        if key in indexed:
            raise ValueError('同一证券交易日的停牌证据必须唯一')
        indexed[key] = {'code': code, 'date': day.isoformat(), 'known_by': known.isoformat(),
                        'source': source, 'scope': 'full_session'}
    return indexed


def audit_t1_discipline(ledger, is_trading_day, *, session_halts=None):
    """Reconcile buy-fill cohorts and T+1 sell attempts by security and date.

    Sell attempts are identified at security/session level. Only recorded FIFO
    allocations establish which buy cohort was actually sold. An explicit halt
    accounts for a blocked exit without changing the next trading session.
    """
    observed = ledger._last_event
    if not callable(is_trading_day) or not isinstance(observed, datetime) or observed.tzinfo is not None:
        raise ValueError('T+1 审计需要有效账本时点和交易日历')
    halts = session_halts or {}

    due_dates = {}

    def next_session(entry):
        if entry not in due_dates:
            if is_trading_day(entry) is not True or entry > observed.date():
                raise ValueError('买入日期或交易日历无效')
            cursor = entry + timedelta(days=1)
            due_dates[entry] = None
            while cursor <= observed.date():
                trading = is_trading_day(cursor)
                if trading is True:
                    due_dates[entry] = cursor
                    break
                if trading is not False:
                    raise ValueError('T+1 交易日历未核验')
                cursor += timedelta(days=1)
        return due_dates[entry]

    cohorts = {}
    sell_orders = {}
    for order in ledger.orders.values():
        if order.fills and (order.code, order.submitted_at.date()) in halts:
            raise ValueError('已记录全天停牌的证券存在成交')
        if order.side == 'buy':
            if order.fills and halts:
                known_t1 = halts.get((order.code, next_session(order.submitted_at.date())))
                if known_t1 and datetime.fromisoformat(known_t1['known_by']) <= order.submitted_at:
                    raise ValueError('入场时已知次日全天停牌的证券存在买入成交')
            for fill in order.fills:
                key = (order.code, fill['time'].date())
                row = cohorts.setdefault(key, {'buy_shares': 0, 't1_sold_shares': 0, 'late_sold_shares': 0})
                row['buy_shares'] += fill['quantity']
        elif continuous_session_end(order.submitted_at) is not None:
            key = (order.code, order.submitted_at.date())
            sell_orders.setdefault(key, []).append({'order_id': order.order_id, 'submitted_at': order.submitted_at,
                'quantity': order.quantity, 'remaining': order.remaining, 'exit_reason': order.exit_reason or None,
                'canceled_at': order.canceled_at, 'rejected_reason': order.rejected_reason or None})

    for event in exit_attribution(ledger)['allocations']:
        key = (event['code'], event['entry_time'].date())
        due = next_session(key[1])
        exit_day = event['exit_time'].date()
        if due is None or exit_day < due or is_trading_day(exit_day) is not True:
            raise ValueError('退出成交与 T+1 日历不一致')
        field = 't1_sold_shares' if exit_day == due else 'late_sold_shares'
        cohorts[key][field] += event['quantity']

    report = []
    for (code, entry), row in sorted(cohorts.items()):
        due = next_session(entry)
        attempts = sorted(sell_orders.get((code, due), ()), key=lambda item: (item['submitted_at'], item['order_id']))
        elapsed = due is not None and (due < observed.date() or observed.time() >= time(15))
        halt = halts.get((code, due))
        post_halt_session = None
        post_halt_attempts = []
        missing_post_halt_attempt = False
        if halt is not None:
            # No halt entry for a later date is not proof the stock resumed.
            # The first such session requires a sell attempt or documented halt.
            cursor = due + timedelta(days=1)
            while cursor <= observed.date():
                trading = is_trading_day(cursor)
                if trading is True and (code, cursor) not in halts:
                    post_halt_session = cursor
                    break
                if trading is not True and trading is not False:
                    raise ValueError('全天停牌后的交易日历未核验')
                cursor += timedelta(days=1)
            if post_halt_session is not None:
                post_halt_attempts = sorted(sell_orders.get((code, post_halt_session), ()),
                                            key=lambda item: (item['submitted_at'], item['order_id']))
                post_halt_elapsed = post_halt_session < observed.date() or observed.time() >= time(15)
                missing_post_halt_attempt = post_halt_elapsed and not any(
                    not attempt['rejected_reason'] for attempt in post_halt_attempts)
        report.append({'code': code, 'entry_date': entry, 't1_date': due, **row,
                       'open_shares': row['buy_shares'] - row['t1_sold_shares'] - row['late_sold_shares'],
                       't1_elapsed': elapsed, 't1_sell_attempts': attempts,
                       't1_halt_evidence': halt, 'missing_t1_sell_attempt': elapsed and not attempts and halt is None,
                       'post_halt_review_date': post_halt_session, 'post_halt_sell_attempts': post_halt_attempts,
                       'missing_post_halt_sell_attempt': missing_post_halt_attempt})
    return {'observed_at': observed, 'cohorts': report}


def audit_closed_lot_exits(ledger, is_trading_day):
    """Count trading sessions to final exit; no fill or exit is inferred.

    A partially exited lot is classified by its final fill; open lots remain
    open. A delayed exit is not automatically a rule violation: the reason
    requires separate order and market evidence.
    """
    if not callable(is_trading_day):
        raise ValueError('需要可靠交易日历')
    rows = []
    for lot in ledger.closed_lots:
        entry, exit_day = lot['entry_time'].date(), lot['exit_time'].date()
        if exit_day <= entry or is_trading_day(entry) is not True:
            raise ValueError('入场或退出交易日无效')
        current = entry + timedelta(days=1)
        sessions = 0
        while current <= exit_day:
            status = is_trading_day(current)
            if status is not True and status is not False:
                raise ValueError('退出期间交易日历不可验证')
            sessions += int(status)
            current += timedelta(days=1)
        if is_trading_day(exit_day) is not True or sessions < 1:
            raise ValueError('退出日期不是已确认交易日')
        rows.append({'code': lot['code'], 'entry_date': entry.isoformat(),
                     'final_exit_date': exit_day.isoformat(), 'trading_sessions': sessions,
                     'status': 't1' if sessions == 1 else 'delayed',
                     'net_pnl': lot['net_pnl']})
    return {'closed_lots': rows,
            'open_lots': sum(1 for lots in ledger.lots.values() for lot in lots if lot['quantity'] > 0)}


def audit_open_lots_t1(ledger, is_trading_day):
    """Describe remaining positions at the ledger snapshot's event time.

    This classifies elapsed trading sessions, not why an exit did not fill.
    It does not assume unseen activity after the recorded snapshot.
    """
    observed_at = ledger._last_event
    if (not callable(is_trading_day) or not isinstance(observed_at, datetime) or
            observed_at.tzinfo is not None):
        raise ValueError('需要有效账本时点和交易日历')
    rows = []
    for code, lots in ledger.lots.items():
        for lot in lots:
            if lot['quantity'] <= 0:
                continue
            entry = lot['entry_time']
            if (not isinstance(entry, datetime) or entry.tzinfo is not None or entry > observed_at or
                    is_trading_day(entry.date()) is not True):
                raise ValueError('持仓入场时间或交易日无效')
            cursor = entry.date() + timedelta(days=1)
            sessions = 0
            last_session = None
            while cursor <= observed_at.date():
                trading = is_trading_day(cursor)
                if trading is not True and trading is not False:
                    raise ValueError('持仓期间交易日历不可验证')
                if trading:
                    sessions += 1
                    last_session = cursor
                cursor += timedelta(days=1)
            if sessions == 0:
                status = 'before_t1'
            elif sessions == 1 and last_session == observed_at.date() and observed_at.time() < time(15):
                status = 't1_session'
            else:
                status = 't1_elapsed_open'
            rows.append({'code': code, 'entry_time': entry, 'observed_at': observed_at,
                         'open_quantity': lot['quantity'], 'trading_sessions': sessions,
                         'status': status})
    return rows
