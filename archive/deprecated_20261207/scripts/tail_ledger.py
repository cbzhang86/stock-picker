# -*- coding: utf-8 -*-
"""尾盘单票账本 —— 决策记录 + T+1 开盘对账 + 熔断（2026-12-06 新增）。

产品定义（docs/产品定义_20261206.md）第六条的三种验收，全落在这一个文件上：

  1. 每个交易日 14:53 前必有一只票或明确「今日不出手」 → record_decision()
  2. T+1 开盘卖出价记进账本，每日对账、20 笔后偏差 < 40% → settle() + summarize()
  3. 连续 10 笔跑输基准 → 自动停止推荐，等人看 → halt_state()

     口径 2026-12-07 改过：原判据是「连续 10 笔净收益为负」。但基准本身是
     -0.4219%/笔，隔夜负漂移是全市场的常态 —— 拿绝对收益做判据，停掉的是
     「今天大盘绿」，不是「这套选股变差了」。实测见 HALT_STREAK 处。

为什么用 jsonl 而不是再建一个 sqlite 库：一天一条、一个月 20 条，人应该能直接
打开看。核对工具最不该做的事，是让人为了看一眼数字先学会写 SQL。
既有的 core/manual_execution_ledger_v5.py 是券商流水级的事件哈希链（order/fill/
cancel），那是审计用的；这里是决策级对账，两者不是一套东西，也不该合并。

一句话：卡片告诉你今天买什么，账本告诉你这套东西还灵不灵。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from core.costs import load_costs                      # noqa: E402
from core.trading_calendar import beijing_now          # noqa: E402

# 开盘价来源。与 scripts/tail_pick.KLINE_DB 同一个库；这里写字面量是为了让账本
# 不依赖选股脚本（tail_pick 反过来要 import 账本，成环）。
KLINE_DB = 'data/cache/kline_cache.db'

__all__ = [
    "LEDGER_PATH", "EXPECTED_NET_PER_TRADE", "DEVIATION_LIMIT",
    "MIN_TRADES_FOR_DEVIATION", "HALT_STREAK", "HALT_WINDOW",
    "HALT_EXCESS_FLOOR", "HALT_WATCH_STREAK",
    "round_trip_cost", "decision_record", "record_decision",
    "load_ledger", "write_ledger", "load_opens", "settle",
    "halt_state", "summarize", "format_summary", "manual_reset",
]

TAIL_DIR = os.path.join(PROJECT_ROOT, "data", "run_state", "tail")
LEDGER_PATH = os.path.join(TAIL_DIR, "ledger.jsonl")

# 验收基准 = **池内等权隔夜**，不是这条规则的历史成绩。
#
# 2026-12-06 用生产池口径重测（core/tail_acceptance_v5.py，2024-10-08 -> 2026-12-02，
# 已扣 0.3115% 往返成本）：池内每天所有可成交样本等权、次日开盘全卖，
# 日均 -0.4478%（全部 525 个交易日）/ -0.4219%（择时闸门开启的 332 个交易日）。
# 生产只在闸门开启日出手（scripts/tail_pick.py：闸门关闭一律不出手），实盘账本里
# 只会有闸门开启日的记录，所以对账基准取后者 -0.4219%。
# 换句话说「闭着眼睛在池里等权买一篮子」本来就是亏的，闸门只让它少亏一点。
#
# 原来的 +0.695%/笔（产品定义第三节旧版，348 个交易日）已作废：那批样本没有剔除
# 「当日收盘涨停、次日一字板开盘」，收益是买不进去的纸面跳空；而且它把分位算在
# 全市场可成交宇宙上，生产脚本 scripts/tail_pick.py 的 pct 是在池内算的。
#
# 对账要看两层：excess_ppt（实盘比池基准好/差几个百分点）与 deviation
# （超出基准幅度的相对比例，分母取绝对值 —— 基准为负时比值才有方向）。
EXPECTED_NET_PER_TRADE = -0.004219

# 验收 2：20 笔之后，实盘净收益与基准的偏差 < 40%。
MIN_TRADES_FOR_DEVIATION = 20
DEVIATION_LIMIT = 0.40

# 验收 3：连续 10 笔**跑输基准** → 停止推荐，等人看。
#
# 为什么不是「连续 10 笔净收益为负」（2026-12-07 改口径）：
#   基准 EXPECTED_NET_PER_TRADE 本身是 -0.4219%/笔。全市场隔夜负漂移是常态，
#   生产池里策略单笔为正的比例只有 19.0%，连亏 10 笔是**正常**结果。
#   332 个闸门开启日的实跑回放：旧判据触发 10 次，首次 2025-02-18；若无人
#   reset，此后 269 个交易日（81.0%）都在停摆。而触发之后 10 天的平均超额
#   +0.1508 个百分点，还高于全样本的 +0.1369 —— 它在系统正常时把系统停了。
#   改成相对基准后，同一批样本里最长只连负 5 笔，一次都没到 10。
# 换句话说：熔断该盯的是「选股有没有失灵」，不是「这两天大盘绿不绿」。
HALT_STREAK = 10

# 结构性跑输：最近 20 笔的平均超额跌破 -0.10 个百分点 → 也停推。
# 连负口径只能抓住「连续错」，抓不住「错得不多但一直错」——实测里那样的时候
# 最长只连负 5 笔，永远够不到 10。窗口口径看的是累积效果。
HALT_WINDOW = 20
HALT_EXCESS_FLOOR = -0.0010          # 小数口径，= -0.10 个百分点

# 旧判据留作告警：连亏 10 笔但相对基准没跑输 → 只印一行，不拦推荐。
# 那正是「市场在跌、我们没跌更多」的样子，停推只会把样本也停掉。
HALT_WATCH_STREAK = 10

_DECISION = "decision"
_RESET = "manual_reset"


# ---------------------------------------------------------------------------
# 成本：只从 core/costs.py 取，绝不在这里写死第二份
# ---------------------------------------------------------------------------
def round_trip_cost(costs=None):
    """往返成本（小数）：买一次 + 卖一次。

    公式与 scripts/analyze_trade_decomposition.py:43 完全一致：
    滑点双向 + 佣金双向 + 印花税（仅卖出）+ 过户费双向 ≈ 0.311%。
    """
    c = costs or load_costs()
    return (float(c["slippage"]) * 2 + float(c["commission_rate"]) * 2
            + float(c["stamp_duty"]) + float(c["transfer_fee"]))


# ---------------------------------------------------------------------------
# 账本读写：一天一条，按 decision_date 去重（重跑当天不会记两条）
# ---------------------------------------------------------------------------
def load_ledger(path=LEDGER_PATH):
    """读回账本；文件不存在返回空列表，坏行跳过（不让一行脏数据废掉整本账）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return []
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def write_ledger(records, path=LEDGER_PATH):
    """整本重写（先写 .tmp 再 os.replace）：中途崩掉也不会留下半本账。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline=chr(10)) as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + chr(10))
    os.replace(tmp, path)
    return path


def _merge(records, rec):
    """把一条记录并进账本：同一天只留一条，其余按日期排。"""
    day = str(rec.get("decision_date"))
    kept = [r for r in records
            if not (r.get("type") == _DECISION and str(r.get("decision_date")) == day)]
    kept.append(rec)
    kept.sort(key=lambda r: (str(r.get("decision_date") or ""),
                             str(r.get("at") or ""),
                             0 if r.get("type") == _DECISION else 1))
    return kept


def _after_last_reset(records):
    """人工复核（manual_reset）之后才算数：熔断是「等人看」，不是永久停机。"""
    idx = -1
    for i, rec in enumerate(records):
        if rec.get("type") == _RESET:
            idx = i
    return records[idx + 1:]


# ---------------------------------------------------------------------------
# 记账
# ---------------------------------------------------------------------------
def decision_record(dec):
    """把一张决策卡（tail_pick.py 落盘的 json）转成一条账本记录。"""
    picks = dec.get("picks") or []
    if dec.get("halted"):
        status = "halted"
    elif picks:
        status = "ready"
    elif dec.get("error"):
        status = "failed"
    else:
        status = "cash"
    rec = {
        "type": _DECISION,
        "decision_date": str(dec.get("decision_date") or "")[:10],
        "status": status,
        "exit_date": (str(dec.get("exit_date"))[:10] if dec.get("exit_date") else None),
        "code": None,
        "name": None,
        "buy_px": None,
        # 14:50 快照价只是参考价，真实成交价由使用者盘后自行填（fill 字段）；
        # 默认按参考价记账，并在记录里标明来源，事后能看出这一笔是不是估算的。
        "buy_px_source": "snapshot_1450",
        "vr20": None,
        "ret1": None,
        "gate_open": dec.get("gate_open"),
        "gate_mkt": dec.get("gate_mkt"),
        "gate_ma20": dec.get("gate_ma20"),
        "pool_size": dec.get("pool_size"),
        "band_size": dec.get("band_size"),
        "note": dec.get("note") or "",
        "snapshot_at": dec.get("snapshot_at"),
        "sell_px": None,
        "gross_ret": None,
        "net_ret": None,
        "settled_at": None,
    }
    if picks:
        p = picks[0]
        rec["code"] = str(p.get("code")).zfill(6)
        rec["name"] = str(p.get("name") or "")
        rec["buy_px"] = round(float(p.get("price")), 2)
        rec["vr20"] = p.get("vr20")
        rec["ret1"] = p.get("ret1")
    return rec


def record_decision(dec, *, path=LEDGER_PATH):
    """把当天决策记进账本（同一天重复跑只覆盖，不累加）。"""
    rec = decision_record(dec)
    if len(rec["decision_date"]) != 10:
        raise ValueError("决策缺 decision_date，不写账本")
    records = _merge(load_ledger(path), rec)
    write_ledger(records, path)
    return rec


def manual_reset(*, note, path=LEDGER_PATH, now=None):
    """人工复核后恢复推荐：只在账本里追加一条，不删除任何历史。"""
    rec = {
        "type": _RESET,
        "at": (now or beijing_now()).isoformat(),
        "note": str(note or "").strip(),
    }
    if not rec["note"]:
        raise ValueError("manual_reset 必须写一句复核结论")
    records = load_ledger(path)
    records.append(rec)
    write_ledger(records, path)
    return rec


# ---------------------------------------------------------------------------
# 对账：T+1 开盘价
# ---------------------------------------------------------------------------
def load_opens(codes, day, db_path=KLINE_DB):
    """取指定几只票在指定日的开盘价；只查需要的行，不全表扫。"""
    codes = [str(c).zfill(6) for c in dict.fromkeys(codes) if c]
    if not codes or not day:
        return {}
    marks = ",".join("?" * len(codes))
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        rows = con.execute(
            "SELECT code, open FROM kline_cache WHERE date = ? AND code IN (%s)" % marks,
            [str(day)[:10]] + codes).fetchall()
    finally:
        con.close()
    out = {}
    for code, px in rows:
        try:
            v = float(px)
        except (TypeError, ValueError):
            continue
        if v > 0:                       # 0 是残缺写入，不是"能以 0 元成交"
            out[str(code).zfill(6)] = v
    return out


def _pending(rec):
    return (rec.get("type") == _DECISION and rec.get("status") == "ready"
            and rec.get("net_ret") is None and rec.get("code") and rec.get("exit_date")
            and rec.get("buy_px") is not None and float(rec.get("buy_px") or 0) > 0)


def settle(records, *, db_path=KLINE_DB, costs=None, now=None):
    """把到期且行情已到的记录按 T+1 开盘价结算；返回 (records, 本次结算笔数)。"""
    cost = round_trip_cost(costs)
    pending = [r for r in records if _pending(r)]
    if not pending:
        return records, 0
    by_day = {}
    for rec in pending:
        by_day.setdefault(str(rec["exit_date"])[:10], []).append(str(rec["code"]).zfill(6))
    opens = {}
    for day, codes in by_day.items():
        for code, px in load_opens(codes, day, db_path).items():
            opens[(code, day)] = px
    stamp = (now or beijing_now()).isoformat()
    out, done = [], 0
    for rec in records:
        if not _pending(rec):
            out.append(rec)
            continue
        code = str(rec["code"]).zfill(6)
        day = str(rec["exit_date"])[:10]
        px = opens.get((code, day))
        if not px:
            out.append(rec)             # 卖出日还没行情（停牌/数据未到），明天再结
            continue
        buy = float(rec["buy_px"])
        gross = px / buy - 1.0
        out.append(dict(rec, sell_px=round(px, 2), gross_ret=round(gross, 6),
                        net_ret=round(gross - cost, 6), settled_at=stamp))
        done += 1
    return out, done


# ---------------------------------------------------------------------------
# 熔断与汇总
# ---------------------------------------------------------------------------
def halt_state(records, *, streak_limit=HALT_STREAK, window=HALT_WINDOW,
               excess_floor=HALT_EXCESS_FLOOR, watch_limit=HALT_WATCH_STREAK):
    """连续多少笔**跑输基准**；到阈值就停推。人工 reset 之前的记录才参与计数。

    两条停推路径，任一成立即 halted：
      1. 连胜口径：连续 excess_streak 笔超额 < 0，到 streak_limit 笔；
      2. 窗口口径：最近 window 笔的平均超额跌破 excess_floor。
    另有 watch（只告警不拦）：连亏 watch_limit 笔，但相对基准并没跑输。

    超额 = net_ret - EXPECTED_NET_PER_TRADE，两者都是小数口径（-0.0035 这种）。
    """
    settled = [r for r in _after_last_reset(records)
               if r.get("type") == _DECISION and r.get("net_ret") is not None]
    settled.sort(key=lambda r: str(r.get("decision_date") or ""))

    net_streak = 0
    for rec in reversed(settled):
        if float(rec["net_ret"]) < 0:
            net_streak += 1
        else:
            break

    excess = [float(r["net_ret"]) - EXPECTED_NET_PER_TRADE for r in settled]
    excess_streak = 0
    for value in reversed(excess):
        if value < 0:
            excess_streak += 1
        else:
            break

    span = int(window)
    recent = excess[-span:] if span > 0 else []
    excess_mean = (sum(recent) / len(recent)) if span > 0 and len(recent) >= span else None

    by_streak = excess_streak >= int(streak_limit)
    by_window = excess_mean is not None and excess_mean < float(excess_floor)
    reasons = []
    if by_streak:
        reasons.append("连续 %d 笔跑输基准（阈值 %d 笔）" % (excess_streak, streak_limit))
    if by_window:
        reasons.append("最近 %d 笔平均跑输基准 %.2f 个百分点（下限 %.2f）"
                       % (span, -excess_mean * 100.0, -float(excess_floor) * 100.0))
    halted = bool(reasons)
    # reason 只写「为什么」，不写「已熔断」——那是调用方（卡片/终端/回执）的措辞，
    # 拼在这里会和它们自己的前缀重复成「已熔断：…，已熔断，等人工复核」。
    return {
        "halted": halted,
        "streak": excess_streak,
        "limit": int(streak_limit),
        "net_streak": net_streak,
        "watch": (not halted) and net_streak >= int(watch_limit),
        "watch_limit": int(watch_limit),
        "window": span,
        "excess_mean": (round(excess_mean, 6) if excess_mean is not None else None),
        "excess_floor": float(excess_floor),
        "reason": "；".join(reasons) if halted else "",
    }


def summarize(records, *, costs=None):
    """账本摘要：明细、复利、胜率、与基准的偏差、熔断状态。"""
    recs = [r for r in _after_last_reset(records) if r.get("type") == _DECISION]
    trades = [r for r in recs if r.get("net_ret") is not None]
    nets = [float(r["net_ret"]) for r in trades]
    cum = 1.0
    for x in nets:
        cum *= (1.0 + x)
    avg = (sum(nets) / len(nets)) if nets else None
    excess = (avg - EXPECTED_NET_PER_TRADE) if avg is not None else None
    # 基准是负的，比值只能对「幅度」取，否则符号会翻转：实盘 -0.30%/笔
    # 比基准 -0.4478%/笔 好，算出来必须是正的偏离。
    deviation = ((avg - EXPECTED_NET_PER_TRADE) / abs(EXPECTED_NET_PER_TRADE)
                 if avg is not None else None)
    wins = sum(1 for x in nets if x > 0)
    return {
        "n_days": len(recs),
        "n_ready": sum(1 for r in recs if r.get("status") == "ready"),
        "n_cash": sum(1 for r in recs if r.get("status") == "cash"),
        "n_failed": sum(1 for r in recs if r.get("status") == "failed"),
        "n_halted": sum(1 for r in recs if r.get("status") == "halted"),
        "n_trades": len(trades),
        "n_unsettled": sum(1 for r in recs
                           if r.get("status") == "ready" and r.get("net_ret") is None),
        "avg_net": (round(avg, 6) if avg is not None else None),
        "win_rate": (round(wins / len(nets), 4) if nets else None),
        "cum_net": round(cum - 1.0, 6),
        "best": (round(max(nets), 6) if nets else None),
        "worst": (round(min(nets), 6) if nets else None),
        "expected_net": EXPECTED_NET_PER_TRADE,
        "excess_ppt": (round(excess * 100.0, 4) if excess is not None else None),
        "deviation": (round(deviation, 4) if deviation is not None else None),
        "deviation_ready": len(nets) >= MIN_TRADES_FOR_DEVIATION,
        "deviation_limit": DEVIATION_LIMIT,
        "round_trip_cost": round(round_trip_cost(costs), 6),
        "halt": halt_state(records),
    }


def format_summary(summary):
    """渲染成人读文本（终端与回执共用一套说法）。"""
    def _pct(v, digits=3):
        return "—" if v is None else ("%+.*f%%" % (digits, v * 100))

    def _ppt(v, digits=4):
        return "—" if v is None else ("%+.*f 个百分点" % (digits, v))

    halt = summary.get("halt") or {}
    lines = [
        "尾盘单票账本",
        "-" * 48,
        "决策 %d 天：出票 %d ／ 不出手 %d ／ 失败 %d ／ 熔断 %d"
        % (summary["n_days"], summary["n_ready"], summary["n_cash"],
           summary["n_failed"], summary["n_halted"]),
        "已结算 %d 笔（待结算 %d 笔）：平均单笔 %s，胜率 %s"
        % (summary["n_trades"], summary["n_unsettled"], _pct(summary["avg_net"]),
           "—" if summary["win_rate"] is None else "%.1f%%" % (summary["win_rate"] * 100)),
        "累计（按笔复利）%s ／ 最好 %s ／ 最差 %s"
        % (_pct(summary["cum_net"]), _pct(summary["best"]), _pct(summary["worst"])),
        "基准 %s/笔（池等权隔夜，往返成本 %.3f%%）：实盘超额 %s，相对偏差 %s"
        % (_pct(summary["expected_net"]), summary["round_trip_cost"] * 100,
           _ppt(summary.get("excess_ppt")), _pct(summary["deviation"])),
    ]
    if summary["avg_net"] is not None and not summary["deviation_ready"]:
        lines.append("  样本 %d 笔，满 %d 笔才判偏差是否超 %.0f%%"
                     % (summary["n_trades"], MIN_TRADES_FOR_DEVIATION,
                        DEVIATION_LIMIT * 100))
    if halt.get("halted"):
        lines.append("**已熔断**：%s" % halt.get("reason"))
    elif halt.get("watch"):
        lines.append("告警：连亏 %d 笔，但相对基准没跑输 → 不停推"
                     % halt.get("net_streak", 0))
    else:
        lines.append("熔断计数：连续跑输基准 %d 笔 / 阈值 %d"
                     % (halt.get("streak", 0), halt.get("limit", HALT_STREAK)))
    return chr(10).join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _default_card(day):
    if not day:
        # 不传日期就找今天的卡片：19:35 的复盘任务每天都要结账，
        # 让人每次手打日期只会让它某天悄悄跳过。
        day = beijing_now().strftime("%Y-%m-%d")
    return os.path.join(TAIL_DIR, "%s.json" % day)


def _read_card(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh) or {}


def main(argv=None):
    ap = argparse.ArgumentParser(description="尾盘单票账本：记录、对账、熔断")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("settle", help="记当天决策（可选）并把到期的记录结算掉")
    p.add_argument("--card", default=None, help="当天卡片 json；不传则按 --date（缺省=今天）找")
    p.add_argument("--date", default=None, help="按日期找卡片（YYYY-MM-DD，缺省=今天）")
    p.add_argument("--db", default=KLINE_DB)
    p.add_argument("--ledger", default=LEDGER_PATH)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("stats", help="账本摘要与熔断状态")
    p.add_argument("--ledger", default=LEDGER_PATH)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("reset", help="人工复核后恢复推荐（只追加一条复核记录）")
    p.add_argument("--note", required=True, help="复核结论，必须写")
    p.add_argument("--ledger", default=LEDGER_PATH)

    args = ap.parse_args(argv)
    cmd = args.cmd or "stats"

    if cmd == "reset":
        try:
            rec = manual_reset(note=args.note, path=args.ledger)
        except ValueError as exc:
            print("[error] %s" % exc, file=sys.stderr)
            return 2
        print("[ok] 已记录人工复核：%s" % rec["at"])
        return 0

    records = load_ledger(args.ledger)

    if cmd == "settle":
        card = args.card or _default_card(args.date)
        if os.path.exists(card):
            dec = _read_card(card)
            rec = record_decision(dec, path=args.ledger)
            print("[记账] %s %s%s" % (
                rec["decision_date"], rec["status"],
                "" if not rec["code"] else " %s %s" % (rec["code"], rec["name"])),
                flush=True)
            records = load_ledger(args.ledger)
        else:
            print("[记账] 跳过：今天的卡片不存在（%s）" % card, flush=True)
        records, done = settle(records, db_path=args.db)
        if done:
            write_ledger(records, args.ledger)
        print("[结算] 本次 %d 笔" % done, flush=True)

    summary = summarize(records)
    if getattr(args, "json", False):
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2))
    else:
        print(format_summary(summary))
    return 2 if summary["halt"]["halted"] else 0


if __name__ == "__main__":
    sys.exit(main())
