#!/usr/bin/env python3
"""Record manual broker executions without connecting to a broker.

Every mutating command requires explicit event data.  The optional evidence
file is hashed but is never copied, uploaded or parsed by this command.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.manual_execution_ledger_v5 import (  # noqa: E402
    append_manual_event,
    audit_manual_ledger,
    initialize_manual_ledger,
)
from core.trading_calendar import is_trading_day_readonly  # noqa: E402


DEFAULT_DB = ROOT / "data" / "run_state" / "v5_manual_trade_ledger.db"


def _json_file(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _evidence(args):
    return {"source": args.evidence_source, "reference": args.evidence_reference,
            "sha256": _sha256(args.evidence_file) if args.evidence_file else None}


def _add_evidence(parser):
    parser.add_argument("--evidence-source", required=True,
                        help="例如 broker_order_export 或 broker_statement")
    parser.add_argument("--evidence-reference", required=True,
                        help="外部凭据编号或本机只读归档位置")
    parser.add_argument("--evidence-file",
                        help="可选：计算该凭据文件 SHA-256；不复制、不解析文件")


def _append(args, kind, payload, event_time):
    result = append_manual_event(args.db, args.ledger_id, kind, event_time,
                                 {**payload, "evidence": _evidence(args)},
                                 is_trading_day=is_trading_day_readonly,
                                 recorded_at=args.recorded_at)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser():
    parser = argparse.ArgumentParser(
        description="V5 人工订单/成交追加账本（不连接券商、不自动下单）")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="建立一个独立人工账户账本")
    init.add_argument("--ledger-id", required=True)
    init.add_argument("--initial-cash", required=True)
    init.add_argument("--created-at", required=True, help="无时区北京时间 ISO")
    init.add_argument("--metadata-json", help="可选 JSON 文件")

    order = sub.add_parser("order", help="记录已人工提交的订单")
    order.add_argument("--ledger-id", required=True)
    order.add_argument("--order-id", required=True)
    order.add_argument("--external-order-id", required=True)
    order.add_argument("--code", required=True)
    order.add_argument("--side", required=True, choices=("buy", "sell"))
    order.add_argument("--signal-time", required=True)
    order.add_argument("--signal-price", required=True)
    order.add_argument("--submitted-at", required=True)
    order.add_argument("--limit-price", required=True)
    order.add_argument("--quantity", required=True, type=int)
    order.add_argument("--arrival-price")
    order.add_argument("--arrival-time")
    order.add_argument("--exit-reason", default="")
    order.add_argument("--recommendation-run-id")
    order.add_argument("--recommendation-rank", type=int)
    order.add_argument("--recommendation-report-file")
    order.add_argument("--recorded-at")
    _add_evidence(order)

    fill = sub.add_parser("fill", help="记录券商回报中的真实成交")
    fill.add_argument("--ledger-id", required=True)
    fill.add_argument("--order-id", required=True)
    fill.add_argument("--external-fill-id", required=True)
    fill.add_argument("--filled-at", required=True)
    fill.add_argument("--price", required=True)
    fill.add_argument("--quantity", required=True, type=int)
    fill.add_argument("--fee", required=True, help="该成交最终总费用")
    fill.add_argument("--fee-components-json",
                      help="commission/transfer/stamp/other/total 的 JSON 文件")
    fill.add_argument("--recorded-at")
    _add_evidence(fill)

    cancel = sub.add_parser("cancel", help="记录已生效的撤单")
    cancel.add_argument("--ledger-id", required=True)
    cancel.add_argument("--order-id", required=True)
    cancel.add_argument("--canceled-at", required=True)
    cancel.add_argument("--recorded-at")
    _add_evidence(cancel)

    reject = sub.add_parser("reject", help="记录券商拒单")
    reject.add_argument("--ledger-id", required=True)
    reject.add_argument("--order-id", required=True)
    reject.add_argument("--rejected-at", required=True)
    reject.add_argument("--reason", required=True)
    reject.add_argument("--recorded-at")
    _add_evidence(reject)

    mark = sub.add_parser("mark", help="记录 15:00 后的持仓收盘估值")
    mark.add_argument("--ledger-id", required=True)
    mark.add_argument("--marked-at", required=True)
    mark.add_argument("--prices-json", required=True,
                      help="代码到 price/market_time/available_at/source 的 JSON 映射")
    mark.add_argument("--recorded-at")
    _add_evidence(mark)

    audit = sub.add_parser("audit", help="只读复核哈希链、T+1 和含费结果")
    audit.add_argument("--ledger-id", required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            metadata = _json_file(args.metadata_json) if args.metadata_json else {}
            args.db.parent.mkdir(parents=True, exist_ok=True)
            result = initialize_manual_ledger(args.db, args.ledger_id, args.initial_cash,
                                              args.created_at, metadata)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "order":
            recommendation = None
            supplied = (args.recommendation_run_id, args.recommendation_rank,
                        args.recommendation_report_file)
            if any(value is not None for value in supplied):
                if any(value is None for value in supplied):
                    raise ValueError("推荐关联必须同时提供 run-id、rank 和 report-file")
                recommendation = {"run_id": args.recommendation_run_id,
                                  "rank": args.recommendation_rank,
                                  "report_sha256": _sha256(args.recommendation_report_file)}
            payload = {"order_id": args.order_id, "external_order_id": args.external_order_id,
                       "code": args.code, "side": args.side, "signal_time": args.signal_time,
                       "signal_price": args.signal_price, "limit_price": args.limit_price,
                       "quantity": args.quantity, "exit_reason": args.exit_reason,
                       "arrival_price": args.arrival_price, "arrival_time": args.arrival_time,
                       "recommendation": recommendation}
            _append(args, "order", payload, args.submitted_at)
        elif args.command == "fill":
            components = _json_file(args.fee_components_json) if args.fee_components_json else None
            _append(args, "fill", {"order_id": args.order_id,
                    "external_fill_id": args.external_fill_id, "price": args.price,
                    "quantity": args.quantity, "fee": args.fee,
                    "fee_components": components}, args.filled_at)
        elif args.command == "cancel":
            _append(args, "cancel", {"order_id": args.order_id}, args.canceled_at)
        elif args.command == "reject":
            _append(args, "reject", {"order_id": args.order_id,
                    "reason": args.reason}, args.rejected_at)
        elif args.command == "mark":
            _append(args, "mark", {"prices": _json_file(args.prices_json)}, args.marked_at)
        else:
            report = audit_manual_ledger(args.db, args.ledger_id, is_trading_day_readonly)
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
