"""按交易日把全市场日线补进 kline_cache。

## 为什么需要这个脚本

`data/cache/kline_cache.db` 是尾盘短线选股（scripts/eod_stock_picker.py）的数据源之一，
但它的写入方只有三处：

1. `scripts/prefetch_kline_fullmarket.py` —— 新浪源，**只在周日**由 daily_job 触发；
2. `core/data_engine.py::_save_kline_to_cache` —— 只写当日被 eod/详评链路碰到的票；
3. 人工跑脚本。

结果是周一到周四盘后跑选股时，缓存最后一天往往还停在上周日，闸门与池子都在用陈旧
数据计算；2026-12-05 实测缓存最后一天 2026-12-04 是当晚手工预取的产物，按周日节奏
12-08（周一）盘后仍然只会看到 12-04。

## 两个数据源，用途不同

- `sina`（默认）：收盘后即可取到当日 K 线，与缓存历史同源，`amount` 用
  `volume * close` 估算（新浪不提供成交额）。**当日盘后补数据只能用它。**
  实测缓存里 600000 在 2026-12-04 的 amount 恰为 `78101866 * 10.41`，即全库 amount
  都是同一套估算口径，横截面排序因此是一致的。
- `baostock`：`query_daily_history_k_AStock(date=...)` 一次返回全市场 5224 行，
  `amount` 是真实成交额。但当日数据通常要等到晚间才发布（2026-12-04 的快照
  `retrieved_at` 是 18:53），所以它只适合**事后回补**，不适合 15:05 的当日链路。
  实测一天 74.1 秒。

## 口径

- 只写 `volume > 0` 且 `close > 0` 的行：停牌日不写，否则 vol20 会被 0 污染。
- 不复权原始价，与缓存既有口径一致（baostock 用 `adjustflag="3"`）。
- `INSERT OR REPLACE`，重复跑同一天幂等。
- 回补上限 `--max-days`（默认 10），落后更多时要求人工确认，不静默补一个月。
- **默认拉完全市场**（2026-12-05 定）。此前有过「覆盖够 200 只就停」的版本，理由是
  「市场截面同时点同接口，多拉换不来信息」——但它错在把「横截面统计够用」当成「选股
  够用」：当日成交额分位与 20 日均额（`strategies/short_term.py`）依赖的是**每只票
  自己的 20 日均额**，只补 200 只等于让 96% 的票停在昨日，缓存最后一天就成了 200 只的
  截面。实测全市场 5224 只在 12 并发下 93.3 秒拉完（0 失败），比省下来的时间值钱得多。
  真要截断只能显式传 `--stop-codes N`（`--min-codes` 是源覆盖下限，不是停止条件）。

用法：

    python scripts/update_kline_daily.py                    # 补到最近交易日（新浪）
    python scripts/update_kline_daily.py --source baostock  # 事后用真实成交额回补
    python scripts/update_kline_daily.py --date 2026-12-04 --workers 12
    python scripts/update_kline_daily.py --dry-run --json

退出码：0 = 已最新或补写成功；1 = 数据面失败（拿不到交易日历、源覆盖不足）。
"""

import argparse
import json
import os
import sqlite3
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
SCRIPTS = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

KLINE_DB = os.path.join(ROOT, "data", "cache", "kline_cache.db")
RECEIPT_PATH = os.path.join(ROOT, "data", "run_state", "kline_daily_update.json")
MAX_BACKFILL_DAYS = 10
# 源覆盖下限：拿到不足这么多只票就认为当天数据没发布 / 源异常，不写库。
# 这不是「拉够就停」的开关——默认要拉完全市场（见模块 docstring）。
MIN_CODES = 200
# 截断开关：None = 拉完全市场（默认）；给正整数 = 当天拿到这么多只不同代码就停止派单。
# 只有明确知道「今天只需要一个截面样本」时才该用它，例如离线调试。
COVERAGE_STOP_CODES = None
# 「今天已经补过了」的判据不是 MAX(date)，而是今天这一行覆盖了多少只票。
# 2026-12-06 事故推演：14:50 的 eod 链路会顺带把当日盘中的 K 线写进缓存（几十只），
# 15:30 的盘后链路若只看 MAX(date) 就会判 already_current 直接跳过，于是用几十只的
# 截面算池内 amt20 分位——闸门和候选全失真。低于这个覆盖率一律重拉全市场。
MIN_COVERAGE = 0.98

BAOSTOCK_FIELDS = (
    "date", "code", "open", "high", "low", "close", "preclose", "volume",
    "amount", "adjustflag", "turn", "tradestatus", "pctChg", "peTTM",
    "pbMRQ", "psTTM", "pcfNcfTTM", "isST",
)


def _ro_path(path):
    return "file:%s?mode=ro" % path.replace(os.sep, "/")


def rows_per_code(path, day):
    """指定交易日每只票在库里有多少行（正常是 1，重复写入会变成 2 以上）。

    2026-12-06 新增：宽表按 20 个交易日窗口 pivot，同一 (code,date) 若有重复行，
    pivot 会抛 `Index contains duplicate entries`。这里用主键上的 range 扫描，
    代价只有毫秒级。
    """
    conn = sqlite3.connect(_ro_path(path), uri=True)
    try:
        rows = conn.execute(
            "SELECT code, COUNT(*) FROM kline_cache WHERE date = ? GROUP BY code",
            (day.isoformat() if isinstance(day, date) else str(day),)).fetchall()
    finally:
        conn.close()
    return {code: int(count) for code, count in rows}


def recent_rows(path, start_day, end_day):
    """读一段日期的全市场日线到内存：dict(date -> {code: (close, volume, amount)})。

    只取选股真正用到的三列。2026-12-06 新增：判断「今天该不该补」不能只看
    MAX(date)——全市场预取跑到一半被看门狗杀掉时，库里既有今天、也有几千只票缺
    今天，MAX(date) 却已经等于今天，补齐逻辑会误判为「已最新」。
    """
    start = start_day.isoformat() if isinstance(start_day, date) else str(start_day)
    end = end_day.isoformat() if isinstance(end_day, date) else str(end_day)
    conn = sqlite3.connect(_ro_path(path), uri=True)
    try:
        cur = conn.execute(
            "SELECT date, code, close, volume, amount FROM kline_cache "
            "WHERE date >= ? AND date <= ?", (start, end))
        out = {}
        for day, code, close, volume, amount in cur:
            out.setdefault(day, {})[code] = (close, volume, amount)
    finally:
        conn.close()
    return out


def last_cached_date(path=KLINE_DB):
    """缓存里最后一根日线的日期（ISO 字符串），空库返回 None。"""
    conn = sqlite3.connect(_ro_path(path), uri=True)
    try:
        row = conn.execute("SELECT MAX(date) FROM kline_cache").fetchone()
    finally:
        conn.close()
    return row[0] if row and row[0] else None


def missing_sessions(path, target_date, *, max_days=MAX_BACKFILL_DAYS):
    """缓存里缺的交易日（含 target_date），升序返回 date 列表。"""
    from core.trading_calendar import last_trading_day, trading_days
    if not isinstance(target_date, date):
        raise ValueError("目标日期无效")
    target = last_trading_day(target_date)
    if target is None:
        raise RuntimeError("交易日历不能确定最近交易日")
    cached = last_cached_date(path)
    if cached and cached >= target.isoformat():
        return []
    anchor = date.fromisoformat(cached) if cached else target
    # trading_days() 返回的是 ISO 字符串列表（不是 date 对象）
    days = [str(day)[:10] for day in (trading_days(anchor, target) or [])]
    todo = [day for day in days if not cached or day > cached]
    if not todo:
        return []
    if len(todo) > max_days:
        raise RuntimeError("需补 %d 个交易日，超过上限 %d（缓存停在 %s）"
                           % (len(todo), max_days, cached or "空库"))
    return [date.fromisoformat(day) for day in todo]


def _cache_codes(path):
    conn = sqlite3.connect(_ro_path(path), uri=True)
    try:
        return [row[0] for row in
                conn.execute("SELECT DISTINCT code FROM kline_cache")]
    finally:
        conn.close()


def resolve_codes(path, *, fetch_codes=None):
    """全市场代码清单：调用方注入 > 新浪预取同款 akshare 清单 > 缓存已有代码。"""
    if fetch_codes is not None:
        return list(fetch_codes())
    try:
        import prefetch_kline_fullmarket as pkf
        codes = list(pkf._get_codes())
        if codes:
            return codes
    except Exception:
        pass
    return _cache_codes(path)


def sina_symbol(code):
    """裸代码 -> 新浪要求的 sh/sz 前缀形式。

    2026-12-08：此前"非 6/9 一律 sz"，920xxx（北交所）会被拼成 sh920xxx、
    200xxx（深 B）会被拼成 sz200xxx，两边都只会拿回空数组——空数组既不计入
    failures，也凑不满 min_codes 的判据，最后被读成「这只票今天没数据」。
    6/9 开头是沪市（9 是沪 B，例 900901），0/3 开头是深市；其余直接拒绝，
    由调用方按失败计数处理。
    """
    code = str(code).strip()
    if code.startswith("920"):
        raise ValueError("不在沪深 A 股口径内: %s" % code)
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("0", "3")):
        return "sz" + code
    raise ValueError("不在沪深 A 股口径内: %s" % code)


def _coverage_reached(day, target):
    """返回一个「覆盖够了就停」的判据：某天已拿到的不同代码数达到 target。

    新浪这条路不需要凑齐全市场——补当日行情只要 200 只票有数据，全市场日线就
    已经是当天真实完整的市场截面（同一时点、同一接口、同一复权口径）。硬凑
    5224 只只是把 42 秒变成 42 秒（有缓存时）或更久，换不来任何额外信息。
    """
    def _stop(rows):
        if target <= 0:
            return False
        return len({row[0] for row in rows if row[1] == day}) >= target
    return _stop


def fetch_sina_days(codes, wanted, *, workers=8, fetch_one=None, datalen=8,
                    should_stop=None):
    """新浪逐票拉日线，只保留 wanted（ISO 字符串集合）里的日期。

    datalen 默认 8：盘后补当日行情只需要最近几根，拉 600 根是十倍的带宽与
    十倍的解析时间（实测 600 只票 datalen=600 需要 3 分钟以上）。
    新浪的 symbol 必须带 sh/sz 前缀，裸代码一律返回空——这是本脚本踩过的坑。

    should_stop(rows) 为真时不再派新票（已派出的等它们回来），用于
    「覆盖够了就停」——见 _coverage_reached。

    返回 (rows, failures)；rows 是可直接写库的元组列表。
    """
    if fetch_one is None:
        import prefetch_kline_fullmarket as pkf
        fetch_one = pkf._sina_fetch
    wanted = set(wanted)
    rows, failures = [], []

    def _one(code):
        try:
            return code, fetch_one(sina_symbol(code), datalen) or []
        except Exception as exc:
            return code, exc

    pool_size = max(1, workers)
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        pending = {}
        idx, total = 0, len(codes)
        while idx < total or pending:
            # 保持在飞数量 <= pool_size*2：一次把 5000 个 future 全塞进队列，就
            # 没有位置在「覆盖已经够」时停下来了。
            while idx < total and len(pending) < pool_size * 2:
                pending[pool.submit(_one, codes[idx])] = codes[idx]
                idx += 1
            done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for future in done:
                pending.pop(future, None)
                code, payload = future.result()
                if isinstance(payload, Exception):
                    failures.append((code, str(payload)[:120]))
                    continue
                for bar in payload:
                    if len(bar) != 7 or str(bar[0]) not in wanted:
                        continue
                    day, open_, high, low, close, volume, amount = bar
                    if not volume or not close:
                        continue
                    rows.append((code, day, float(open_), float(high), float(low),
                                 float(close), float(volume), float(amount)))
            if should_stop is not None and should_stop(rows):
                for future in pending:
                    future.cancel()
                break
    return rows, failures


def parse_baostock_rows(rows, session_day):
    """把 BaoStock 全市场一日结果解析成 {code: row}。"""
    parsed = {}
    for raw in rows:
        if len(raw) != len(BAOSTOCK_FIELDS):
            raise ValueError("BaoStock 全市场日线字段数量异常")
        row = dict(zip(BAOSTOCK_FIELDS, raw))
        code_raw = str(row["code"])
        if not code_raw.startswith(("sh.", "sz.")):
            continue
        if row["date"] != session_day.isoformat():
            raise ValueError("BaoStock 日线日期与请求不一致")
        if str(row["adjustflag"]) != "3":
            raise ValueError("BaoStock 复权口径异常")
        try:
            close = float(row["close"])
            volume = float(row["volume"])
            amount = float(row["amount"])
        except (TypeError, ValueError):
            continue
        if str(row.get("tradestatus", "1")) != "1" or volume <= 0 or close <= 0:
            continue
        code = code_raw[3:].zfill(6)
        parsed[code] = {
            "date": row["date"],
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": close,
            "volume": volume,
            "amount": amount if amount > 0 else volume * close,
        }
    return parsed


def fetch_baostock_days(days, *, baostock_module=None):
    """一次登录抓多个交易日的全市场日线。"""
    if not days:
        return {}
    if baostock_module is None:
        import baostock as baostock_module
    from core.baostock_rows import read_complete_rows
    login = baostock_module.login()
    if login.error_code != "0":
        raise RuntimeError("BaoStock 登录失败: " + login.error_msg)
    out = {}
    try:
        for session_day in days:
            result = baostock_module.query_daily_history_k_AStock(
                date=session_day.isoformat())
            rows = read_complete_rows(result)
            parsed = parse_baostock_rows(rows, session_day)
            out[session_day.isoformat()] = [
                (code, day["date"], day["open"], day["high"], day["low"],
                 day["close"], day["volume"], day["amount"])
                for code, day in sorted(parsed.items())]
    finally:
        baostock_module.logout()
    return out


def write_rows(path, rows):
    """批量写 kline_cache（幂等）。"""
    if not rows:
        return 0
    conn = sqlite3.connect(path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        conn.executemany(
            "INSERT OR REPLACE INTO kline_cache "
            "(code,date,open,high,low,close,volume,amount) VALUES (?,?,?,?,?,?,?,?)",
            rows)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def update(target_date=None, *, path=KLINE_DB, source="sina", max_days=MAX_BACKFILL_DAYS,
           workers=8, dry_run=False, fetch_codes=None, fetch_one=None,
           fetch_bulk=None, datalen=8, min_codes=MIN_CODES,
           stop_codes=COVERAGE_STOP_CODES):
    """把缓存补齐到 target_date（默认今天）。返回回执 dict。"""
    from core.trading_calendar import beijing_now
    # 2026-12-08：默认目标日与回执时间都用北京时间，避免主机时区不是 UTC+8 时
    # 把「今天」算成前一天（回执里的 target_date 会与库里的真实日期错开）。
    target = target_date or beijing_now().date()
    receipt = {"started_at": beijing_now().replace(tzinfo=None).isoformat(timespec="seconds"),
               "target_date": target.isoformat(), "source": source,
               "db": os.path.relpath(path, ROOT).replace(os.sep, "/"),
               "dry_run": bool(dry_run), "success": False,
               "last_cached_before": None, "last_cached_after": None,
               "days": [], "codes": 0, "rows": 0, "written": 0,
               "failures": 0, "reason": None}
    try:
        if source not in ("sina", "baostock"):
            raise ValueError("未知数据源: %s" % source)
        receipt["last_cached_before"] = last_cached_date(path)
        # 2026-12-06：缺不缺不再只看 MAX(date)。全市场预取跑到一半被杀时，库里既有
        # 今天、也有几千只票缺今天，MAX(date) 却已经是今天——那正是盘后清单最需要
        # 完整截面的时候。改成读最近 20 个交易日到内存，按「每只票自己的行数」判断：
        # 某票今天没有行 → 缺；某票在最近 20 个交易日里被重复写入 → 也要整段重拉，
        # 否则宽表 pivot 会因重复索引直接抛错。
        from core.trading_calendar import last_trading_day
        target_day = last_trading_day(target)
        if target_day is None:
            raise RuntimeError("交易日历不能确定最近交易日")
        window_start = target_day - timedelta(days=40)
        window = recent_rows(path, window_start, target_day)
        wanted_iso = [target_day.isoformat()]
        today_codes = window.get(target_day.isoformat()) or {}
        if today_codes:
            dup = {code: count for code, count in
                   rows_per_code(path, target_day).items() if count > 1}
            if dup:
                wanted_iso = sorted(window)
                receipt["reason"] = "duplicate_rows"
            else:
                known = set(_cache_codes(path)) | set(today_codes)
                missing_n = len(known - set(today_codes))
                if missing_n < len(known) * (1 - MIN_COVERAGE):
                    receipt.update({"success": True, "reason": "already_current",
                                    "last_cached_after": receipt["last_cached_before"],
                                    "covered_codes": len(today_codes),
                                    "coverage": round(
                                        len(today_codes) / max(len(known), 1), 4)})
                    return receipt
                receipt["missing_codes"] = missing_n
        todo = [date.fromisoformat(day) for day in wanted_iso]
        if not today_codes:
            todo = missing_sessions(path, target, max_days=max_days)
        if not todo:
            receipt.update({"success": True, "reason": "already_current",
                            "last_cached_after": receipt["last_cached_before"]})
            return receipt
        wanted = [day.isoformat() for day in todo]
        if source == "sina":
            codes = resolve_codes(path, fetch_codes=fetch_codes)
            receipt["codes"] = len(codes)
            # 默认拉完全市场（stop_codes 为 None）。池内 amt20 分位要求每只票都有
            # 自己的 20 日均额，截断会让缓存最后一天变成「部分票」的截面。
            stop = (_coverage_reached(wanted[-1], int(stop_codes))
                    if stop_codes else None)
            rows, failures = fetch_sina_days(codes, wanted, workers=workers,
                                             fetch_one=fetch_one,
                                             datalen=datalen, should_stop=stop)
            receipt["failures"] = len(failures)
            if failures:
                print("拉取失败 %d 只，示例: %s" % (len(failures), failures[:3]),
                      file=sys.stderr)
            if len({row[0] for row in rows}) < min_codes:
                raise RuntimeError("新浪日线覆盖不足：只有 %d 只返回数据"
                                   % len({row[0] for row in rows}))
            by_day = {}
            for row in rows:
                by_day.setdefault(row[1], 0)
                by_day[row[1]] += 1
            receipt["rows"] = len(rows)
            if not dry_run:
                receipt["written"] = write_rows(path, rows)
            receipt["days"] = [{"date": day, "rows": by_day.get(day, 0)}
                               for day in wanted]
        else:
            fetcher = fetch_bulk or fetch_baostock_days
            payload = fetcher(todo)
            for day in wanted:
                rows = payload.get(day) or []
                if len(rows) < min_codes:
                    raise RuntimeError("BaoStock 全市场日线覆盖不足: %s %d 行"
                                       % (day, len(rows)))
                receipt["rows"] += len(rows)
                written = 0 if dry_run else write_rows(path, rows)
                receipt["written"] += written
                receipt["days"].append({"date": day, "rows": len(rows),
                                        "written": written})
        receipt["success"] = True
        receipt["last_cached_after"] = (receipt["last_cached_before"] if dry_run
                                        else last_cached_date(path))
        if not dry_run:
            # 补完之后再数一遍今天这一行覆盖了多少只票：这是「真的补齐了」的唯一
            # 证据，`last_cached_after` 只说明日期推进了，不说明截面完整。
            covered = len(rows_per_code(path, target_day))
            receipt["covered_codes"] = covered
            # codes 在 sina 分支是 int（数量），旧代码对它取 len() 会抛
            # TypeError 并被外层 except 吞成 reason，导致 coverage 永不落盘
            # （2026-12-07 修复）。这里统一按「数量」解释。
            _declared = receipt.get("codes") or 0
            if not isinstance(_declared, int):
                _declared = len(_declared)
            known_n = max(int(_declared),
                          len({row[0] for row in rows}) if source == "sina" else 0,
                          covered)
            receipt["coverage"] = (round(covered / known_n, 4)
                                   if known_n else None)
    except Exception as exc:
        receipt["reason"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    receipt["finished_at"] = datetime.now().isoformat(timespec="seconds")
    return receipt


def write_receipt(receipt, path=RECEIPT_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(receipt, handle, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="补齐 kline_cache 全市场日线")
    parser.add_argument("--date", help="目标交易日（默认今天，自动回退到最近交易日）")
    parser.add_argument("--db", default=KLINE_DB)
    parser.add_argument("--source", choices=["sina", "baostock"], default="sina")
    parser.add_argument("--max-days", type=int, default=MAX_BACKFILL_DAYS)
    parser.add_argument("--workers", type=int, default=12,
                        help="并发数；全市场 5224 只在 12 并发下实测 93 秒、0 失败")
    parser.add_argument("--datalen", type=int, default=8,
                        help="新浪每条拉多少根日K（补当日行情 8 根足够）")
    parser.add_argument("--min-codes", type=int, default=MIN_CODES,
                        help="源覆盖下限：不足这么多只票就判当天数据未发布")
    parser.add_argument("--stop-codes", type=int, default=0,
                        help="新浪路径：拿到这么多只就停（0=拉完全市场，默认）")
    parser.add_argument("--dry-run", action="store_true", help="只抓不写")
    parser.add_argument("--json", action="store_true", help="输出回执 JSON")
    args = parser.parse_args(argv)
    target = date.fromisoformat(args.date) if args.date else date.today()
    receipt = update(target, path=args.db, source=args.source,
                     max_days=args.max_days, workers=args.workers,
                     dry_run=args.dry_run, datalen=args.datalen,
                     min_codes=args.min_codes,
                     stop_codes=args.stop_codes or None)
    if not args.dry_run:
        try:
            write_receipt(receipt)
        except OSError as exc:
            print("回执写入失败（不影响数据）: %s" % exc, file=sys.stderr)
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        state = "OK" if receipt["success"] else "FAILED"
        print("[%s] %s: %s -> %s" % (state, receipt["source"],
                                     receipt["last_cached_before"],
                                     receipt["last_cached_after"]))
        for item in receipt["days"]:
            print("  补写 %s: %d 行" % (item["date"], item["rows"]))
        if receipt["failures"]:
            print("  拉取失败 %d 只" % receipt["failures"])
        if receipt["reason"]:
            print("  原因: %s" % receipt["reason"])
    return 0 if receipt["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
