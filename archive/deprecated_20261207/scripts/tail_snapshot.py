"""14:50 的行情快照落库：尾盘单票的判断依据必须留痕。

为什么需要这个文件
------------------
`data/cache/intraday_quotes_v5.db` 此前唯一的写入方是 `scripts/eod_stock_picker.py`
（经 `scripts/collect_intraday_quotes.py:store_snapshot`）。14:50 尾盘单票链路
（`scripts/tail_pick.py`）自己从不落库，于是 `core/intraday_oos_panel_v5.py`、
`core/tail_shadow_audit_v5.py`、`scripts/audit_v5_artifacts.py` 这些审计与自我迭代
模块根本拿不到尾盘单票的输入 —— 产品定义第五节「模型算法依据数据自我迭代」断在
第一步：连「当时看到了什么价」都没有记录。

这里不重写一份写库逻辑，只做三件事：
1. 把 `DataEngine.get_all_quotes()` 的帧补齐 `store_snapshot` 要求的列
   （`quote_time` / `quote_received_at` / 四档盘口）；
2. 丢掉价格、成交量、成交额全丢的行（腾讯偶尔返回空票）；
3. 把混单位的成交量归一成「股」（腾讯对科创板回股、对其余板块回手），
   算好 `expected_codes` 与 `decision_eligible` 再交给 `store_snapshot`。

落库失败绝不能影响当天出票：调用方（`tail_pick.snapshot_live` 的 saver）负责兜住
异常，账本、快照都是旁路记录，卡片才是交付物。
"""
import argparse
import json
import os
import sys
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import pandas as pd  # noqa: E402

__all__ = [
    "SNAPSHOT_DB", "FORMAL_START_HHMM", "FORMAL_END_HHMM",
    "prepare_frame", "decision_eligible", "save_snapshot",
]

SNAPSHOT_DB = os.path.join(PROJECT_ROOT, "data", "cache", "intraday_quotes_v5.db")

# 与 `scripts/eod_stock_picker.py:_short_formal_window` 同口径：快照在 14:45–14:57
# 完成，才算「决策时点合格」。14:50 的正常运行永远落在这个窗口里。
FORMAL_START_HHMM = 1445
FORMAL_END_HHMM = 1457

# store_snapshot 的硬要求（`scripts/collect_intraday_quotes.py:21`）
_REQUIRED = ("code", "quote_time", "price", "volume", "amount",
             "bid1_price", "bid1_qty_raw", "ask1_price", "ask1_qty_raw")
# 这三列是 NOT NULL 的实数，缺了就没有落库意义
_MUST_BE_NUMBER = ("price", "volume", "amount")


def prepare_frame(frame, received_at):
    """把原始行情帧整理成 store_snapshot 能接受的形状。

    返回的新帧：列齐、code 补零、丢空行、`attrs['expected_codes']` 为市场应到只数。
    价格与成交额原样保留（腾讯的成交额已经是元），**成交量统一换算成股**：
    腾讯对科创板回股、对其余板块回手，不归一的话同一帧里的量比不可比
    （`scripts/tail_pick.py:normalize_volume` 有实测依据）。落库时一并把
    `volume_unit` 记成 `shares`，读路径就知道不用再乘。
    """
    if not isinstance(received_at, datetime):
        raise ValueError("快照时间必须是 datetime")
    if frame is None or len(frame) == 0:
        raise ValueError("行情快照为空，不落库")

    out = frame.copy()
    for column in _REQUIRED:
        if column not in out.columns:
            # 缺失列一律建成 object 空列：给 float 列赋字符串会被 pandas 拒绝
            out[column] = pd.Series([None] * len(out), index=out.index, dtype=object)

    text = out["quote_time"].astype("object")
    missing = text.isna() | (text.astype(str).str.strip() == "") | (text.astype(str) == "nan")
    if bool(missing.any()):
        out.loc[missing, "quote_time"] = received_at.strftime("%Y%m%d%H%M%S")

    # 逐行接收时间：整批用同一个值，store_snapshot 要求不晚于 received_at 且不跨日
    out["quote_received_at"] = received_at.isoformat()

    ok = pd.Series(True, index=out.index)
    for column in _MUST_BE_NUMBER:
        ok &= pd.to_numeric(out[column], errors="coerce").notna()
    out = out.loc[ok].copy()
    if out.empty:
        raise ValueError("行情里没有可落库的有效行（价格/成交量/成交额全空）")

    out["code"] = out["code"].astype(str).str.zfill(6)
    out = out.drop_duplicates(subset=["code"], keep="first")

    try:
        from scripts import tail_pick
    except ImportError:
        import tail_pick
    out = tail_pick.normalize_volume(out)

    original = frame.attrs.get("expected_codes")
    expected = int(original) if isinstance(original, int) and original > 0 else len(out)
    out.attrs["expected_codes"] = max(expected, len(out))
    return out


def decision_eligible(snapshot_at):
    """快照完成时是否仍在正式尾盘窗口（14:45–14:57）。"""
    if not isinstance(snapshot_at, datetime):
        return False
    return (snapshot_at.hour == 14
            and FORMAL_START_HHMM % 100 <= snapshot_at.minute < FORMAL_END_HHMM % 100)


def save_snapshot(frame, received_at, *, db_path=None, scheduler_run_id=None,
                  universe_snapshot=None):
    """落一条快照，返回回执 dict。抛异常由调用方决定要不要吞。"""
    try:
        from scripts.collect_intraday_quotes import store_snapshot
    except ImportError:  # 以脚本方式运行时 scripts 包可能不在路径上
        from collect_intraday_quotes import store_snapshot

    prepared = prepare_frame(frame, received_at)
    path = db_path or SNAPSHOT_DB
    eligible = decision_eligible(received_at)
    rows = store_snapshot(path, prepared, received_at,
                          universe_snapshot=universe_snapshot,
                          scheduler_run_id=scheduler_run_id,
                          decision_eligible=eligible,
                          volume_unit="shares")
    return {"db": path, "snapshot_at": received_at.isoformat(), "rows": int(rows),
            "decision_eligible": eligible,
            "expected_codes": int(prepared.attrs["expected_codes"])}


def main(argv=None):
    """抓一次实时快照并落库（含交易时段与正式窗口校验，复用 tail_pick 的取数逻辑）。"""
    parser = argparse.ArgumentParser(description="把一次全市场快照落进 intraday_quotes_v5.db")
    parser.add_argument("--db", default=SNAPSHOT_DB)
    parser.add_argument("--universe-db",
                        default=os.path.join(PROJECT_ROOT, "data", "cache", "universe_v5.db"))
    args = parser.parse_args(argv)

    try:
        from scripts import tail_pick
    except ImportError:
        import tail_pick

    stored = {}

    def _saver(frame, received):
        stored.update(save_snapshot(frame, received, db_path=args.db,
                                    scheduler_run_id="tail_snapshot_%s"
                                    % received.strftime("%Y%m%dT%H%M%S")))
        return stored

    tail_pick.snapshot_live(args.universe_db, saver=_saver)
    if not stored:
        print("[快照] 未落库", flush=True)
        return 1
    print(json.dumps(stored, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
