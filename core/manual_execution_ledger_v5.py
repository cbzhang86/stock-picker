"""Append-only recording of observed manual trades for the V5 ledger.

This module never talks to a broker and never infers an order or fill.  It
records user-supplied broker evidence, rebuilds the existing ExecutionLedger
from an ordered event stream, and protects that stream with a SHA-256 chain.
The hash chain detects later database edits; it does not authenticate the
external broker evidence named by the user.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, time
from decimal import Decimal

from core.ashare_session import sh_sz_cancel_allowed
from core.execution_ledger import ExecutionLedger, Order
from core.ledger_metrics import closed_lot_metrics, order_execution_metrics, performance_from_ledger
from core.sqlite_read_snapshot import sqlite_read_snapshot
from core.t1_exit_audit_v5 import audit_t1_discipline
from core.trading_calendar import beijing_now


SCHEMA_VERSION = 1
GENESIS_HASH = "0" * 64
EVENT_TYPES = {"order", "fill", "cancel", "reject", "mark"}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _parse_time(value, field):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        result = datetime.fromisoformat(value)
    else:
        raise ValueError(f"{field} 必须是 ISO 北京时间")
    if result.tzinfo is not None:
        raise ValueError(f"{field} 必须是无时区北京时间")
    return result


def _decimal(value, field, *, positive=False):
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{field} 不是有效金额") from exc
    if not result.is_finite() or result < 0 or (positive and result <= 0):
        raise ValueError(f"{field} 不是有效金额")
    return result


def _positive_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} 必须是正整数")
    return value


def _required_text(payload, field):
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 不能为空")
    return value.strip()


def _check_evidence(evidence):
    if not isinstance(evidence, dict):
        raise ValueError("事件缺少外部凭据")
    source = _required_text(evidence, "source")
    reference = _required_text(evidence, "reference")
    digest = evidence.get("sha256")
    if digest is not None and (not isinstance(digest, str) or not _SHA256.fullmatch(digest.lower())):
        raise ValueError("外部凭据 sha256 无效")
    return {"source": source, "reference": reference,
            "sha256": digest.lower() if digest is not None else None}


def _event_hash(ledger_id, sequence, event_type, event_time, payload_json,
                recorded_at, previous_hash):
    body = _canonical_json({"ledger_id": ledger_id, "sequence": sequence,
                            "event_type": event_type, "event_time": event_time,
                            "payload_json": payload_json, "recorded_at": recorded_at,
                            "previous_hash": previous_hash})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _create_schema(conn):
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    allowed = {"manual_ledger_schema_v5", "manual_ledger_accounts_v5", "manual_ledger_events_v5"}
    if tables - allowed:
        raise ValueError("只能使用独立的 V5 人工成交账本数据库")
    if tables and "manual_ledger_schema_v5" not in tables:
        raise ValueError("人工成交账本缺少版本标识，拒绝自动迁移")
    conn.execute("CREATE TABLE IF NOT EXISTS manual_ledger_schema_v5 (version INTEGER NOT NULL)")
    rows = conn.execute("SELECT version FROM manual_ledger_schema_v5").fetchall()
    if not rows:
        conn.execute("INSERT INTO manual_ledger_schema_v5 VALUES (?)", (SCHEMA_VERSION,))
    elif rows != [(SCHEMA_VERSION,)]:
        raise ValueError("不支持的人工成交账本版本")
    conn.execute("""CREATE TABLE IF NOT EXISTS manual_ledger_accounts_v5 (
        ledger_id TEXT PRIMARY KEY, initial_cash TEXT NOT NULL, created_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL, head_sequence INTEGER NOT NULL, head_hash TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS manual_ledger_events_v5 (
        ledger_id TEXT NOT NULL REFERENCES manual_ledger_accounts_v5(ledger_id),
        sequence INTEGER NOT NULL, event_type TEXT NOT NULL, event_time TEXT NOT NULL,
        payload_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
        previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL,
        PRIMARY KEY(ledger_id, sequence), UNIQUE(ledger_id, event_hash))""")


def initialize_manual_ledger(db_path, ledger_id, initial_cash, created_at, metadata=None):
    """Create one empty account ledger without touching other project databases."""
    if not isinstance(ledger_id, str) or not ledger_id.strip():
        raise ValueError("ledger_id 不能为空")
    cash = _decimal(initial_cash, "initial_cash", positive=True)
    created = _parse_time(created_at, "created_at")
    metadata_json = _canonical_json(metadata or {})
    with closing(sqlite3.connect(str(db_path), timeout=30)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        _create_schema(conn)
        conn.execute("INSERT INTO manual_ledger_accounts_v5 VALUES (?,?,?,?,?,?)",
                     (ledger_id.strip(), str(cash), created.isoformat(), metadata_json,
                      -1, GENESIS_HASH))
    return {"ledger_id": ledger_id.strip(), "initial_cash": str(cash),
            "created_at": created.isoformat(), "last_event_hash": GENESIS_HASH}


def _read_rows(conn, ledger_id):
    account = conn.execute(
        """SELECT initial_cash,created_at,metadata_json,head_sequence,head_hash
           FROM manual_ledger_accounts_v5 WHERE ledger_id=?""",
        (ledger_id,)).fetchone()
    if account is None:
        raise KeyError(ledger_id)
    rows = conn.execute("""SELECT sequence,event_type,event_time,payload_json,recorded_at,
                           previous_hash,event_hash FROM manual_ledger_events_v5
                           WHERE ledger_id=? ORDER BY sequence""", (ledger_id,)).fetchall()
    return account, rows


def _validate_fee_components(components, fee):
    if components is None:
        return None
    required = {"commission", "transfer", "stamp", "other", "total"}
    if not isinstance(components, dict) or set(components) != required:
        raise ValueError("费用分项必须包含 commission/transfer/stamp/other/total")
    values = {key: _decimal(value, f"fee_components.{key}") for key, value in components.items()}
    if sum((values[key] for key in required - {"total"}), Decimal("0")) != values["total"]:
        raise ValueError("费用分项合计不一致")
    if values["total"] != fee:
        raise ValueError("费用分项与成交总费用不一致")
    return values


def _apply_mark(ledger, at, payload, is_trading_day):
    if is_trading_day(at.date()) is not True or at.time() < time(15):
        raise ValueError("收盘估值须在已确认交易日 15:00 后")
    if ledger.marks and at.date() <= ledger.marks[-1]["time"].date():
        raise ValueError("每日只能记录一次收盘估值")
    prices = payload.get("prices")
    if not isinstance(prices, dict):
        raise ValueError("估值缺少 prices")
    held = {code for code, lots in ledger.lots.items() if any(lot["quantity"] for lot in lots)}
    if set(prices) != held:
        raise ValueError("估值证券必须与实际持仓完全一致")
    evidence, values = {}, {}
    for code, record in prices.items():
        if not isinstance(record, dict):
            raise ValueError("估值记录无效")
        source = _required_text(record, "source")
        market_time = _parse_time(record.get("market_time"), "market_time")
        available_at = _parse_time(record.get("available_at"), "available_at")
        price = _decimal(record.get("price"), "price", positive=True)
        if (market_time.date() != at.date() or market_time.time() < time(15) or
                market_time > available_at or available_at > at):
            raise ValueError("估值价格时点不可验证")
        values[code] = price
        evidence[code] = {"price": price, "market_time": market_time,
                          "available_at": available_at, "source": source}
    ledger.marks.append({"time": at, "equity": ledger.equity(values),
                         "prices": values, "price_evidence": evidence})
    ledger._last_event = at


def _apply_event(ledger, event_type, at, payload, is_trading_day):
    evidence = _check_evidence(payload.get("evidence"))
    if event_type == "order":
        side = _required_text(payload, "side")
        order = Order(
            _required_text(payload, "order_id"), _required_text(payload, "code"), side,
            _parse_time(payload.get("signal_time"), "signal_time"),
            _decimal(payload.get("signal_price"), "signal_price", positive=True), at,
            _decimal(payload.get("limit_price"), "limit_price", positive=True),
            _positive_int(payload.get("quantity"), "quantity"),
            str(payload.get("exit_reason") or ""), arrival_price=(
                _decimal(payload["arrival_price"], "arrival_price", positive=True)
                if payload.get("arrival_price") is not None else None),
            arrival_time=(_parse_time(payload["arrival_time"], "arrival_time")
                          if payload.get("arrival_time") is not None else None))
        if side not in {"buy", "sell"} or len(order.code) != 6 or not order.code.isdigit():
            raise ValueError("证券代码或方向无效")
        _required_text(payload, "external_order_id")
        recommendation = payload.get("recommendation")
        if recommendation is not None:
            if not isinstance(recommendation, dict):
                raise ValueError("recommendation 格式无效")
            _required_text(recommendation, "run_id")
            digest = _required_text(recommendation, "report_sha256").lower()
            if not _SHA256.fullmatch(digest):
                raise ValueError("推荐报告 sha256 无效")
            if recommendation.get("rank") is not None:
                _positive_int(recommendation["rank"], "recommendation.rank")
        ledger.submit(order)
    elif event_type == "fill":
        order_id = _required_text(payload, "order_id")
        _required_text(payload, "external_fill_id")
        fee = _decimal(payload.get("fee"), "fee")
        components = _validate_fee_components(payload.get("fee_components"), fee)
        ledger.fill(order_id, at, _decimal(payload.get("price"), "price", positive=True),
                    _positive_int(payload.get("quantity"), "quantity"), fee)
        ledger.orders[order_id].fills[-1].update(
            {"actual_evidence": evidence, "external_fill_id": payload["external_fill_id"]})
        if components is not None:
            ledger.orders[order_id].fills[-1]["fee_components"] = components
    elif event_type == "cancel":
        ledger.cancel(_required_text(payload, "order_id"), at)
    elif event_type == "reject":
        ledger._check_time(at)
        order = ledger.orders[_required_text(payload, "order_id")]
        if (order.fills or order.canceled_at is not None or order.rejected_reason or
                at < order.submitted_at or at.date() != order.submitted_at.date()):
            raise ValueError("订单不可记录为拒单")
        order.rejected_reason = _required_text(payload, "reason")
        ledger._last_event = at
    elif event_type == "mark":
        _apply_mark(ledger, at, payload, is_trading_day)
    else:
        raise ValueError("不支持的人工账本事件")
    return evidence


def _replay(ledger_id, initial_cash, rows, is_trading_day):
    ledger = ExecutionLedger(initial_cash, is_trading_day=is_trading_day,
                             can_cancel=sh_sz_cancel_allowed)
    previous = GENESIS_HASH
    contexts = []
    for expected, row in enumerate(rows):
        sequence, event_type, event_time, payload_json, recorded_at, previous_hash, digest = row
        if sequence != expected or event_type not in EVENT_TYPES or previous_hash != previous:
            raise ValueError("人工账本事件序号、类型或哈希链断裂")
        expected_hash = _event_hash(ledger_id, sequence, event_type, event_time,
                                    payload_json, recorded_at, previous_hash)
        if digest != expected_hash:
            raise ValueError("人工账本事件摘要不匹配")
        try:
            payload = json.loads(payload_json)
        except json.JSONDecodeError as exc:
            raise ValueError("人工账本事件 JSON 损坏") from exc
        if _canonical_json(payload) != payload_json:
            raise ValueError("人工账本事件不是规范 JSON")
        at = _parse_time(event_time, "event_time")
        evidence = _apply_event(ledger, event_type, at, payload, is_trading_day)
        contexts.append({"sequence": sequence, "event_type": event_type,
                         "event_time": event_time, "payload": payload,
                         "recorded_at": recorded_at, "event_hash": digest,
                         "evidence": evidence})
        previous = digest
    return ledger, contexts, previous


def _validate_head(account, rows, last_hash):
    if account[3] != len(rows) - 1 or account[4] != last_hash:
        raise ValueError("人工账本尾部锚点与事件流不一致")


def append_manual_event(db_path, ledger_id, event_type, event_time, payload, *,
                        is_trading_day, recorded_at=None):
    """Validate and append exactly one observed event in a write transaction."""
    if event_type not in EVENT_TYPES or not isinstance(payload, dict):
        raise ValueError("事件类型或 payload 无效")
    at = _parse_time(event_time, "event_time")
    recorded = _parse_time(recorded_at or beijing_now(), "recorded_at")
    if recorded < at:
        raise ValueError("recorded_at 不得早于事件实际时间")
    payload_json = _canonical_json(payload)
    with closing(sqlite3.connect(str(db_path), timeout=30)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        _create_schema(conn)
        account, rows = _read_rows(conn, ledger_id)
        if at < _parse_time(account[1], "created_at"):
            raise ValueError("事件时间不得早于账本建立时间")
        if rows and recorded < _parse_time(rows[-1][4], "recorded_at"):
            raise ValueError("recorded_at 必须按录入顺序单调不减")
        _, _, previous = _replay(ledger_id, account[0], rows, is_trading_day)
        _validate_head(account, rows, previous)
        sequence = len(rows)
        event_iso, recorded_iso = at.isoformat(), recorded.isoformat()
        digest = _event_hash(ledger_id, sequence, event_type, event_iso,
                             payload_json, recorded_iso, previous)
        candidate = (sequence, event_type, event_iso, payload_json, recorded_iso, previous, digest)
        _replay(ledger_id, account[0], [*rows, candidate], is_trading_day)
        conn.execute("INSERT INTO manual_ledger_events_v5 VALUES (?,?,?,?,?,?,?,?)",
                     (ledger_id, *candidate))
        conn.execute("""UPDATE manual_ledger_accounts_v5 SET head_sequence=?,head_hash=?
                        WHERE ledger_id=?""", (sequence, digest, ledger_id))
    return {"ledger_id": ledger_id, "sequence": sequence, "event_hash": digest}


def load_manual_ledger(db_path, ledger_id, is_trading_day):
    """Read and verify an immutable SQLite snapshot of one manual ledger."""
    with sqlite_read_snapshot(db_path, missing_as_sqlite_error=True) as conn:
        if conn.execute("SELECT version FROM manual_ledger_schema_v5").fetchall() != [(SCHEMA_VERSION,)]:
            raise ValueError("不支持的人工成交账本版本")
        account, rows = _read_rows(conn, ledger_id)
    ledger, contexts, last_hash = _replay(ledger_id, account[0], rows, is_trading_day)
    _validate_head(account, rows, last_hash)
    return ledger, contexts, {"ledger_id": ledger_id, "initial_cash": account[0],
                              "created_at": account[1], "metadata": json.loads(account[2]),
                              "last_event_hash": last_hash}


def audit_manual_ledger(db_path, ledger_id, is_trading_day):
    """Return actual-trade metrics while keeping evidence limitations explicit."""
    ledger, events, account = load_manual_ledger(db_path, ledger_id, is_trading_day)
    order_events = {row["payload"]["order_id"]: row for row in events if row["event_type"] == "order"}
    fill_events = [row for row in events if row["event_type"] == "fill"]
    buy_orders = [order for order in ledger.orders.values() if order.side == "buy"]
    unlinked = [order.order_id for order in buy_orders
                if not order_events[order.order_id]["payload"].get("recommendation")]
    missing_hashes = [row["sequence"] for row in events if row["evidence"].get("sha256") is None]
    missing_fee_breakdown = [row["sequence"] for row in fill_events
                             if row["payload"].get("fee_components") is None]
    performance, performance_issue = None, None
    if ledger.marks:
        try:
            performance = performance_from_ledger(ledger)
        except ValueError as exc:
            performance_issue = str(exc)
    else:
        performance_issue = "尚无逐交易日收盘估值，不能计算组合 Sharpe、回撤或 Calmar"
    t1 = audit_t1_discipline(ledger, is_trading_day) if ledger._last_event is not None else {"cohorts": []}
    return {
        "ledger_id": ledger_id, "event_count": len(events),
        "last_event_hash": account["last_event_hash"], "hash_chain_valid": True,
        "external_evidence_authentication": "not_independently_verified",
        "buy_orders_without_recommendation_link": unlinked,
        "events_without_evidence_file_hash": missing_hashes,
        "fills_without_fee_breakdown": missing_fee_breakdown,
        "closed_lot_metrics": closed_lot_metrics(ledger),
        "execution_by_side": order_execution_metrics(ledger),
        "observed_orders": len(ledger.orders), "observed_fills": len(fill_events),
        "t1_discipline": t1, "portfolio_performance": performance,
        "portfolio_performance_issue": performance_issue,
        "evidence_complete": bool(buy_orders and fill_events) and not unlinked and
                             not missing_hashes and not missing_fee_breakdown,
        "model_performance_inference_allowed": False,
        "model_performance_note": "人工选择后的实际交易存在选择效应，不能代替全推荐队列的独立样本外检验",
    }
