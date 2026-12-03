"""Persist complete V5 research ledger snapshots to a separate SQLite file."""
import sqlite3
import json
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from core.execution_ledger import ExecutionLedger, Order
from core.sqlite_read_snapshot import sqlite_read_snapshot


def _optional_columns(conn, table, fields):
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    return ', '.join(field if field in columns else 'NULL' for field in fields)


def save_ledger(db_path, run_id, ledger, metadata=None):
    """Atomically insert a new run. Existing runs and legacy databases are untouched."""
    if not run_id:
        raise ValueError('run_id 不能为空')
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'ledger_schema_v5', 'ledger_runs_v5', 'ledger_orders_v5', 'ledger_fills_v5', 'ledger_closed_lots_v5', 'ledger_open_lots_v5', 'ledger_quotes_v5', 'ledger_marks_v5', 'ledger_mark_prices_v5', 'ledger_cash_distributions_v5'}:
            raise ValueError('只能使用独立的 V5 账本数据库')
        if tables and 'ledger_schema_v5' not in tables:
            raise ValueError('账本缺少版本标识，拒绝自动迁移')
        conn.execute('CREATE TABLE IF NOT EXISTS ledger_schema_v5 (version INTEGER NOT NULL)')
        version = conn.execute('SELECT version FROM ledger_schema_v5').fetchall()
        if not version:
            conn.execute('INSERT INTO ledger_schema_v5 VALUES (1)')
        elif version != [(1,)]:
            raise ValueError('不支持的账本版本')
        conn.execute('CREATE TABLE IF NOT EXISTS ledger_runs_v5 (run_id TEXT PRIMARY KEY, initial_cash TEXT NOT NULL, cash TEXT NOT NULL, event_time TEXT, metadata TEXT NOT NULL)')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_orders_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), order_id TEXT NOT NULL,
            code TEXT NOT NULL, side TEXT NOT NULL, signal_time TEXT NOT NULL,
            signal_price TEXT NOT NULL, submitted_at TEXT NOT NULL, limit_price TEXT NOT NULL,
            quantity INTEGER NOT NULL, remaining INTEGER NOT NULL, canceled_at TEXT,
            exit_reason TEXT, rejected_reason TEXT, arrival_price TEXT, arrival_time TEXT,
            PRIMARY KEY(run_id, order_id))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_fills_v5 (
            run_id TEXT NOT NULL, order_id TEXT NOT NULL, sequence INTEGER NOT NULL,
            filled_at TEXT NOT NULL, price TEXT NOT NULL, quantity INTEGER NOT NULL,
            fee TEXT NOT NULL, realized_pnl TEXT, slippage_cost TEXT, quote_time TEXT, quote_available_at TEXT,
            displayed_shares INTEGER, rule_checked_at TEXT, rule_source TEXT, fee_components TEXT,
            quote_source TEXT, quote_depth_unit TEXT, event_sequence INTEGER,
            PRIMARY KEY(run_id, order_id, sequence),
            FOREIGN KEY(run_id, order_id) REFERENCES ledger_orders_v5(run_id, order_id))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_closed_lots_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), sequence INTEGER NOT NULL,
            code TEXT NOT NULL, entry_time TEXT NOT NULL, exit_time TEXT NOT NULL,
            quantity INTEGER NOT NULL, cost TEXT NOT NULL, net_proceeds TEXT NOT NULL,
            net_pnl TEXT NOT NULL, entry_fill_event_sequence INTEGER, PRIMARY KEY(run_id, sequence))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_open_lots_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), sequence INTEGER NOT NULL,
            code TEXT NOT NULL, entry_time TEXT NOT NULL, quantity INTEGER NOT NULL,
            initial_quantity INTEGER NOT NULL, cost TEXT NOT NULL, initial_cost TEXT NOT NULL,
            net_proceeds TEXT NOT NULL, entry_fill_event_sequence INTEGER, PRIMARY KEY(run_id, sequence))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_quotes_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), code TEXT NOT NULL,
            source_time TEXT NOT NULL, side TEXT NOT NULL, consumed INTEGER NOT NULL,
            PRIMARY KEY(run_id,code,source_time,side))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_marks_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), sequence INTEGER NOT NULL,
            marked_at TEXT NOT NULL, equity TEXT NOT NULL, PRIMARY KEY(run_id,sequence))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_mark_prices_v5 (
            run_id TEXT NOT NULL, sequence INTEGER NOT NULL, code TEXT NOT NULL, price TEXT NOT NULL,
            market_time TEXT NOT NULL, available_at TEXT NOT NULL, source TEXT NOT NULL, valuation_method TEXT,
            PRIMARY KEY(run_id,sequence,code),
            FOREIGN KEY(run_id,sequence) REFERENCES ledger_marks_v5(run_id,sequence))''')
        optional = {'ledger_fills_v5': {'quote_source': 'TEXT', 'quote_depth_unit': 'TEXT',
                                       'event_sequence': 'INTEGER'},
                    'ledger_closed_lots_v5': {'entry_fill_event_sequence': 'INTEGER'},
                    'ledger_open_lots_v5': {'entry_fill_event_sequence': 'INTEGER'},
                    'ledger_mark_prices_v5': {'valuation_method': 'TEXT'}}
        for table, fields in optional.items():
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
            for field, kind in fields.items():
                if field not in columns:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {field} {kind}')
        conn.execute('''CREATE TABLE IF NOT EXISTS ledger_cash_distributions_v5 (
            run_id TEXT NOT NULL REFERENCES ledger_runs_v5(run_id), code TEXT NOT NULL,
            credited_at TEXT NOT NULL, record_date TEXT NOT NULL, available_at TEXT NOT NULL,
            net_per_share TEXT NOT NULL, source TEXT NOT NULL, quantity INTEGER NOT NULL, total TEXT NOT NULL,
            PRIMARY KEY(run_id,code,record_date))''')
        metadata_json = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True, allow_nan=False)
        conn.execute('INSERT INTO ledger_runs_v5 VALUES (?,?,?,?,?)', (run_id, str(ledger.initial_cash), str(ledger.cash),
                     ledger._last_event.isoformat() if ledger._last_event else None, metadata_json))
        for row in ledger.cash_distributions:
            conn.execute('INSERT INTO ledger_cash_distributions_v5 VALUES (?,?,?,?,?,?,?,?,?)',
                         (run_id, row['code'], row['time'].isoformat(), row['record_date'].isoformat(),
                          row['available_at'].isoformat(), str(row['net_per_share']), row['source'],
                          row['quantity'], str(row['total'])))
        for order in ledger.orders.values():
            conn.execute('INSERT INTO ledger_orders_v5 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (run_id, order.order_id, order.code, order.side,
                          order.signal_time.isoformat(), str(order.signal_price),
                          order.submitted_at.isoformat(), str(order.limit_price), order.quantity,
                          order.remaining, order.canceled_at.isoformat() if order.canceled_at else None,
                          order.exit_reason, order.rejected_reason,
                          str(order.arrival_price) if order.arrival_price is not None else None,
                          order.arrival_time.isoformat() if order.arrival_time else None))
            for index, fill in enumerate(order.fills):
                pnl = fill['realized_pnl']
                conn.execute('''INSERT INTO ledger_fills_v5
                             (run_id,order_id,sequence,filled_at,price,quantity,fee,realized_pnl,slippage_cost,
                              quote_time,quote_available_at,displayed_shares,rule_checked_at,rule_source,fee_components,
                              quote_source,quote_depth_unit,event_sequence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                             (run_id, order.order_id, index, fill['time'].isoformat(),
                              str(fill['price']), fill['quantity'], str(fill['fee']),
                              str(pnl) if pnl is not None else None,
                              str(fill['slippage_cost']) if fill.get('slippage_cost') is not None else None,
                              fill['quote_time'].isoformat() if fill.get('quote_time') else None,
                              fill['quote_available_at'].isoformat() if fill.get('quote_available_at') else None,
                              fill.get('displayed_shares'),
                              fill['rule_checked_at'].isoformat() if fill.get('rule_checked_at') else None,
                              fill.get('rule_source'),
                              json.dumps({k: str(v) for k, v in fill['fee_components'].items()}, sort_keys=True)
                              if fill.get('fee_components') else None,
                              fill.get('quote_source'), fill.get('quote_depth_unit'), fill.get('event_sequence')))
        for index, lot in enumerate(ledger.closed_lots):
            conn.execute('''INSERT INTO ledger_closed_lots_v5
                         (run_id,sequence,code,entry_time,exit_time,quantity,cost,net_proceeds,net_pnl,
                          entry_fill_event_sequence) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                         (run_id, index, lot['code'], lot['entry_time'].isoformat(),
                          lot['exit_time'].isoformat(), lot['quantity'], str(lot['cost']),
                          str(lot['net_proceeds']), str(lot['net_pnl']), lot.get('entry_fill_event_sequence')))
        index = 0
        for code, lots in ledger.lots.items():
            for lot in lots:
                if not lot['quantity']:
                    continue
                conn.execute('''INSERT INTO ledger_open_lots_v5
                             (run_id,sequence,code,entry_time,quantity,initial_quantity,cost,initial_cost,
                              net_proceeds,entry_fill_event_sequence) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                             (run_id, index, code, lot['entry_time'].isoformat(), lot['quantity'],
                              lot['initial_quantity'], str(lot['cost']), str(lot['initial_cost']),
                              str(lot['net_proceeds']), lot.get('entry_fill_event_sequence')))
                index += 1
        for (code, source_time, side), consumed in ledger._consumed_quotes.items():
            conn.execute('INSERT INTO ledger_quotes_v5 VALUES (?,?,?,?,?)',
                         (run_id, code, source_time.isoformat(), side, consumed))
        for index, mark in enumerate(ledger.marks):
            conn.execute('INSERT INTO ledger_marks_v5 VALUES (?,?,?,?)',
                         (run_id, index, mark['time'].isoformat(), str(mark['equity'])))
            for code, price in mark['prices'].items():
                evidence = mark['price_evidence'][code]
                conn.execute('''INSERT INTO ledger_mark_prices_v5
                             (run_id,sequence,code,price,market_time,available_at,source,valuation_method)
                             VALUES (?,?,?,?,?,?,?,?)''',
                             (run_id, index, code, str(price), evidence['market_time'].isoformat(),
                              evidence['available_at'].isoformat(), evidence['source'], evidence.get('valuation_method')))


def load_ledger(db_path, run_id, is_trading_day, can_cancel=None):
    """Restore a saved run from a read-only snapshot for research continuation."""
    with sqlite_read_snapshot(db_path, missing_as_sqlite_error=True) as conn:
        conn.execute('BEGIN')
        if conn.execute('SELECT version FROM ledger_schema_v5').fetchall() != [(1,)]:
            raise ValueError('不支持的账本版本')
        run_row = conn.execute('SELECT initial_cash,cash,event_time FROM ledger_runs_v5 WHERE run_id=?', (run_id,)).fetchone()
        if run_row is None:
            raise KeyError(run_id)
        ledger = ExecutionLedger(run_row[0], is_trading_day=is_trading_day, can_cancel=can_cancel)
        ledger.cash = Decimal(run_row[1])
        times = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_cash_distributions_v5'").fetchone():
            for code, at, record, available, rate, source, quantity, total in conn.execute(
                    '''SELECT code,credited_at,record_date,available_at,net_per_share,source,quantity,total
                       FROM ledger_cash_distributions_v5 WHERE run_id=? ORDER BY credited_at,rowid''', (run_id,)):
                timestamp = datetime.fromisoformat(at)
                times.append(timestamp)
                ledger.cash_distributions.append({'code': code, 'time': timestamp, 'record_date': date.fromisoformat(record),
                    'available_at': datetime.fromisoformat(available), 'net_per_share': Decimal(rate),
                    'source': source, 'quantity': quantity, 'total': Decimal(total)})
        for row in conn.execute('''SELECT order_id,code,side,signal_time,signal_price,submitted_at,
                                  limit_price,quantity,canceled_at,exit_reason,rejected_reason,arrival_price,arrival_time FROM ledger_orders_v5 WHERE run_id=?''', (run_id,)):
            oid, code, side, signal, signal_price, submitted, limit, qty, canceled, reason, rejected, arrival_price, arrival_time = row
            order = Order(oid, code, side, datetime.fromisoformat(signal), Decimal(signal_price),
                          datetime.fromisoformat(submitted), Decimal(limit), qty, reason or '')
            order.canceled_at = datetime.fromisoformat(canceled) if canceled else None
            order.rejected_reason = rejected or ''
            order.arrival_price = Decimal(arrival_price) if arrival_price is not None else None
            order.arrival_time = datetime.fromisoformat(arrival_time) if arrival_time else None
            ledger.orders[oid] = order
            times.append(order.submitted_at)
            if order.canceled_at:
                times.append(order.canceled_at)
        optional = _optional_columns(conn, 'ledger_fills_v5', ('quote_source', 'quote_depth_unit', 'event_sequence'))
        for oid, at, price, qty, fee, pnl, slip, qt, qa, depth, checked, source, components, quote_source, depth_unit, event_sequence in conn.execute(f'''SELECT order_id,filled_at,price,quantity,fee,realized_pnl,slippage_cost,
                                      quote_time,quote_available_at,displayed_shares,rule_checked_at,rule_source,fee_components,{optional}
                                      FROM ledger_fills_v5 WHERE run_id=? ORDER BY order_id,sequence''', (run_id,)):
            timestamp = datetime.fromisoformat(at)
            fill = {'time': timestamp, 'price': Decimal(price), 'quantity': qty,
                    'fee': Decimal(fee), 'realized_pnl': Decimal(pnl) if pnl is not None else None,
                    'slippage_cost': Decimal(slip) if slip is not None else None}
            if qt is not None:
                fill.update({'quote_time': datetime.fromisoformat(qt),
                    'quote_available_at': datetime.fromisoformat(qa), 'displayed_shares': depth,
                    'rule_checked_at': datetime.fromisoformat(checked), 'rule_source': source})
            if components is not None:
                fill['fee_components'] = {k: Decimal(v) for k, v in json.loads(components).items()}
            if quote_source is not None:
                fill['quote_source'] = quote_source
            if depth_unit is not None:
                fill['quote_depth_unit'] = depth_unit
            if event_sequence is not None:
                fill['event_sequence'] = event_sequence
                ledger._next_fill_sequence = max(ledger._next_fill_sequence, event_sequence + 1)
            ledger.orders[oid].fills.append(fill)
            times.append(timestamp)
        entry_sequence = _optional_columns(conn, 'ledger_open_lots_v5', ('entry_fill_event_sequence',))
        for code, at, qty, initial_qty, cost, initial_cost, proceeds, entry_fill in conn.execute(f'''SELECT code,entry_time,quantity,
                    initial_quantity,cost,initial_cost,net_proceeds,{entry_sequence} FROM ledger_open_lots_v5 WHERE run_id=? ORDER BY sequence''', (run_id,)):
            timestamp = datetime.fromisoformat(at)
            ledger.lots.setdefault(code, []).append({'date': timestamp.date(), 'entry_time': timestamp,
                'quantity': qty, 'initial_quantity': initial_qty, 'cost': Decimal(cost),
                'initial_cost': Decimal(initial_cost), 'net_proceeds': Decimal(proceeds),
                'entry_fill_event_sequence': entry_fill})
        entry_sequence = _optional_columns(conn, 'ledger_closed_lots_v5', ('entry_fill_event_sequence',))
        for code, entry, exit, qty, cost, proceeds, pnl, entry_fill in conn.execute(f'''SELECT code,entry_time,exit_time,quantity,
                    cost,net_proceeds,net_pnl,{entry_sequence} FROM ledger_closed_lots_v5 WHERE run_id=? ORDER BY sequence''', (run_id,)):
            ledger.closed_lots.append({'code': code, 'entry_time': datetime.fromisoformat(entry),
                'exit_time': datetime.fromisoformat(exit), 'quantity': qty, 'cost': Decimal(cost),
                'net_proceeds': Decimal(proceeds), 'net_pnl': Decimal(pnl),
                'entry_fill_event_sequence': entry_fill})
        for code, at, side, consumed in conn.execute('SELECT code,source_time,side,consumed FROM ledger_quotes_v5 WHERE run_id=?', (run_id,)):
            ledger._consumed_quotes[(code, datetime.fromisoformat(at), side)] = consumed
        method_column = _optional_columns(conn, 'ledger_mark_prices_v5', ('valuation_method',))
        for sequence, at, value in conn.execute('SELECT sequence,marked_at,equity FROM ledger_marks_v5 WHERE run_id=? ORDER BY sequence', (run_id,)):
            timestamp = datetime.fromisoformat(at)
            evidence = {}
            for code, price, market_time, available_at, source, method in conn.execute(
                    f'''SELECT code,price,market_time,available_at,source,{method_column}
                        FROM ledger_mark_prices_v5 WHERE run_id=? AND sequence=?''', (run_id, sequence)):
                item = {'price': Decimal(price), 'market_time': datetime.fromisoformat(market_time),
                        'available_at': datetime.fromisoformat(available_at), 'source': source}
                if method is not None:
                    item['valuation_method'] = method
                evidence[code] = item
            ledger.marks.append({'time': timestamp, 'equity': Decimal(value),
                                 'prices': {code: item['price'] for code, item in evidence.items()},
                                 'price_evidence': evidence})
            times.append(timestamp)
        recorded_time = datetime.fromisoformat(run_row[2]) if run_row[2] else None
        if times and (recorded_time is None or recorded_time < max(times)):
            raise ValueError('账本事件时钟早于订单或成交')
        ledger._last_event = recorded_time
        return ledger
