#!/usr/bin/env python3
"""长周期基准覆盖审计（只读工具）。

只读扫描 data/cache 下的 kline/数据文件与 reports 下的回测报告，统计每个
benchmark_code 的缓存可用交易日数、最新日期、是否达到 60 交易日门槛及缺口。
输出稳定文本与 JSON 摘要；证据不足时明确输出「样本不足，不能下结论」。

本工具不写业务数据、不补数、不外推任何缺失交易日。缓存里没有记录不等于
当时未获取报价；缓存中的行情行也不构成任何成交证据，代理/近似数据一律
不作为成交证据使用。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

DEFAULT_BENCHMARK_CODES = ("399300", "000852")
DEFAULT_THRESHOLD = 60
MISSING_VERDICT = "样本不足，不能下结论"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TEXT_SUFFIXES = {".md", ".txt", ".json", ".csv"}
_MAX_TEXT_BYTES = 2 * 1024 * 1024
_MAX_MENTIONS = 100
_MAX_ERRORS = 100

try:
    from core.numeric import is_finite, opt_float  # type: ignore
    _NUMERIC_SOURCE = "core/numeric.py"
except Exception:  # pragma: no cover - 仅在数值模块不可用时触发
    import math

    def is_finite(value: Any) -> bool:
        if value is None or isinstance(value, bool):
            return False
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            return False

    def opt_float(value: Any) -> Optional[float]:
        return float(value) if is_finite(value) else None

    _NUMERIC_SOURCE = "local-fallback (core/numeric.py unavailable)"


def normalize_date(value: Any) -> Optional[str]:
    """把日期归一化为 YYYY-MM-DD；脏日期一律返回 None，不猜测、不填补。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 10 and (len(text) == 10 or text[10] in " T"):
            head = text[:10]
            if _ISO_DATE_RE.match(head):
                try:
                    return date.fromisoformat(head).isoformat()
                except ValueError:
                    return None
        return None
    try:
        return value.date().isoformat()  # type: ignore[union-attr]
    except Exception:
        return None


def _row_parts(record: Any) -> tuple[Any, Any]:
    if isinstance(record, dict):
        return record.get("date"), record.get("close")
    if isinstance(record, (tuple, list)) and len(record) >= 2:
        return record[0], record[1]
    return None, None


def audit_code_records(
    code: str,
    records: Iterable[Any],
    threshold: int = DEFAULT_THRESHOLD,
) -> dict[str, Any]:
    """纯函数：按有效日期去重统计某基准的缓存可用交易日。"""
    limit = int(threshold)
    valid: dict[str, float] = {}
    dirty_dates = 0
    invalid_close = 0
    rows_seen = 0
    for record in records:
        rows_seen += 1
        raw_date, raw_close = _row_parts(record)
        day = normalize_date(raw_date)
        if day is None:
            dirty_dates += 1
            continue
        price = opt_float(raw_close)
        if price is None or not is_finite(price) or price <= 0:
            invalid_close += 1
            continue
        if day not in valid:
            valid[day] = price

    days = sorted(valid)
    count = len(days)
    gap = max(0, limit - count)
    meets = count >= limit
    verdict = (
        "样本充足：缓存可用 %d 个交易日 >= %d 天门槛" % (count, limit)
        if meets
        else "%s：缓存可用 %d 个交易日 < %d 天门槛，缺口 %d 天"
        % (MISSING_VERDICT, count, limit, gap)
    )
    return {
        "code": str(code),
        "available_trading_days": count,
        "latest_date": days[-1] if days else None,
        "meets_minimum": meets,
        "threshold": limit,
        "gap_days": gap,
        "dirty_dates": dirty_dates,
        "invalid_close_rows": invalid_close,
        "rows_seen": rows_seen,
        "verdict": verdict,
    }


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def scan_cache_databases(
    cache_dir: Path,
    codes: Sequence[str],
    errors: list[str],
) -> tuple[dict[str, list[tuple[Any, Any]]], dict[str, set[str]], list[str]]:
    """只读扫描 data/cache 下的 SQLite 文件；单库异常仅记录，不阻断。"""
    records: dict[str, list[tuple[Any, Any]]] = {code: [] for code in codes}
    sources: dict[str, set[str]] = {code: set() for code in codes}
    scanned: list[str] = []
    if not cache_dir.is_dir():
        errors.append("cache dir missing: %s" % cache_dir)
        return records, sources, scanned

    for db_path in sorted(cache_dir.rglob("*.db")):
        scanned.append(db_path.name)
        try:
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        except Exception as exc:
            errors.append("open %s: %s" % (db_path.name, exc))
            continue
        try:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )]
        except Exception as exc:
            errors.append("tables %s: %s" % (db_path.name, exc))
            tables = []
        for table in tables:
            try:
                cols = [row[1] for row in conn.execute(
                    "PRAGMA table_info(%s)" % _quote_ident(str(table))
                )]
            except Exception as exc:
                errors.append("PRAGMA %s:%s: %s" % (db_path.name, table, exc))
                continue
            lower = {str(col).lower(): col for col in cols}
            code_col = lower.get("code")
            date_col = lower.get("date")
            if not code_col or not date_col:
                continue
            close_col = next(
                (lower[key] for key in ("close", "close_price", "price", "adj_close")
                 if key in lower),
                None,
            )
            if not close_col:
                errors.append(
                    "skip %s:%s: code/date present but no close column; "
                    "proxy columns are never used as trade evidence" % (db_path.name, table)
                )
                continue
            select = "%s, %s" % (_quote_ident(date_col), _quote_ident(close_col))
            sql = "SELECT %s FROM %s WHERE %s = ?" % (
                select, _quote_ident(str(table)), _quote_ident(code_col)
            )
            for code in codes:
                try:
                    rows = conn.execute(sql, (str(code),)).fetchall()
                except Exception as exc:
                    errors.append("SELECT %s:%s:%s: %s" % (db_path.name, table, code, exc))
                    continue
                if not rows:
                    continue
                sources[code].add("%s:%s" % (db_path.name, table))
                records[code].extend((row[0], row[1]) for row in rows)
        conn.close()
    return records, sources, scanned


def scan_text_files(
    dirs: Sequence[Path],
    codes: Sequence[str],
    errors: list[str],
    name_filter: Optional[Callable[[Path], bool]] = None,
) -> dict[str, Any]:
    """只读扫描文本报告，收集基准相关行作为证据线索，不解读为成交证据。"""
    needles = [str(code) for code in codes] + [
        "基准窗口", "基准可用", "基准不足", "benchmark"
    ]
    files_scanned = 0
    skipped_large = 0
    mentions: list[dict[str, str]] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if len(mentions) >= _MAX_MENTIONS:
                break
            if not path.is_file() or path.suffix.lower() not in _TEXT_SUFFIXES:
                continue
            if name_filter is not None and not name_filter(path):
                continue
            try:
                if path.stat().st_size > _MAX_TEXT_BYTES:
                    skipped_large += 1
                    continue
            except Exception as exc:
                errors.append("stat %s: %s" % (path.name, exc))
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                errors.append("read %s: %s" % (path.name, exc))
                continue
            files_scanned += 1
            try:
                label = str(path.relative_to(_PROJECT_ROOT))
            except Exception:
                label = str(path)
            for line in text.splitlines():
                stripped = line.strip()
                if any(needle.lower() in stripped.lower() for needle in needles):
                    mentions.append({"file": label, "text": stripped[:200]})
                    if len(mentions) >= _MAX_MENTIONS:
                        break
    return {
        "files_scanned": files_scanned,
        "skipped_large": skipped_large,
        "mentions": mentions,
    }


def load_benchmark_codes(config_path: Path, errors: list[str]) -> list[str]:
    try:
        import yaml

        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        raw = (data.get("backtest") or {}).get("benchmark_codes") or []
    except Exception as exc:
        errors.append("load benchmark_codes from %s: %s" % (config_path.name, exc))
        return []
    if isinstance(raw, str):
        raw = [raw]
    result: list[str] = []
    for item in raw:
        value = str(item).strip()
        if value and value not in result:
            result.append(value)
    return result


def build_summary(
    codes: Sequence[str],
    records: dict[str, list[tuple[Any, Any]]],
    sources: dict[str, set[str]],
    threshold: int,
    databases_scanned: Sequence[str],
    text_info: dict[str, Any],
    errors: Sequence[str],
    data_cache: Path,
    reports_dir: Path,
) -> dict[str, Any]:
    benchmarks = []
    for code in codes:
        item = audit_code_records(code, records.get(code, []), threshold=threshold)
        item["sources"] = sorted(sources.get(code, set()))
        benchmarks.append(item)
    all_meet = bool(benchmarks) and all(item["meets_minimum"] for item in benchmarks)
    overall = (
        "全部基准样本充足：均达到 %d 个交易日门槛" % threshold
        if all_meet
        else "%s：存在未达到 %d 交易日门槛的基准，不能据此下结论"
        % (MISSING_VERDICT, threshold)
    )
    hit_dbs = sorted({name.split(":")[0] for code in codes for name in sources.get(code, set())})
    notes = [
        "仅统计 data/cache 中已缓存的日线行；缓存缺失不等于当时未获取报价，"
        "不能据此认定当时已获取报价，不能据此模拟盘口成交。",
        "本工具不填补、不外推、不合成任何缺失交易日；代理数据或近似数据一律不作为成交证据。",
        "最新日期仅反映缓存中最后一条有效日期，不代表该日存在真实成交。",
    ]
    return {
        "schema_version": "1.0",
        "threshold_trading_days": int(threshold),
        "numeric_source": _NUMERIC_SOURCE,
        "benchmark_codes": list(codes),
        "benchmarks": benchmarks,
        "overall_verdict": overall,
        "sources": {
            "data_cache": str(data_cache),
            "reports_dir": str(reports_dir),
            "databases_scanned": list(databases_scanned),
            "databases_with_benchmark_rows": hit_dbs,
            "text_files_scanned": text_info["files_scanned"],
            "text_files_skipped_large": text_info["skipped_large"],
            "text_mentions": text_info["mentions"][:_MAX_MENTIONS],
        },
        "scan_errors": list(errors)[:_MAX_ERRORS],
        "notes": notes,
    }


def format_text(summary: dict[str, Any]) -> str:
    """稳定文本输出：同一次扫描输入总是产生同样的文本。"""
    lines = [
        "=== 长周期基准覆盖审计（只读） ===",
        "门槛: %s 交易日" % summary["threshold_trading_days"],
    ]
    for item in summary["benchmarks"]:
        lines.append(
            "[%s] 缓存可用交易日=%d 最新日期=%s 达标=%s 缺口=%d 天 "
            "脏日期=%d 无效价格=%d -> %s"
            % (
                item["code"],
                item["available_trading_days"],
                item["latest_date"] or "N/A",
                "是" if item["meets_minimum"] else "否",
                item["gap_days"],
                item["dirty_dates"],
                item["invalid_close_rows"],
                item["verdict"],
            )
        )
    source = summary["sources"]
    lines.append(
        "数据源: DB扫描=%d 命中DB=%d 文本文件扫描=%d 大文件跳过=%d"
        % (
            len(source["databases_scanned"]),
            len(source["databases_with_benchmark_rows"]),
            source["text_files_scanned"],
            source["text_files_skipped_large"],
        )
    )
    lines.append("总体: %s" % summary["overall_verdict"])
    for note in summary["notes"]:
        lines.append("备注: %s" % note)
    for error in summary["scan_errors"][:5]:
        lines.append("扫描告警: %s" % error)
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="长周期基准覆盖审计（只读工具）")
    parser.add_argument("--root", default=str(_PROJECT_ROOT), help="项目根目录")
    parser.add_argument("--config", default=None, help="config.yml 路径")
    parser.add_argument("--data-cache", default=None, help="data/cache 路径")
    parser.add_argument("--reports", default=None, help="回测报告目录")
    parser.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    parser.add_argument("--benchmark-codes", default=None, help="逗号分隔，覆盖配置中的代码")
    parser.add_argument("--format", choices=("text", "json", "both"), default="both")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    config_path = Path(args.config).resolve() if args.config else root / "config.yml"
    cache_dir = Path(args.data_cache).resolve() if args.data_cache else root / "data" / "cache"
    reports_dir = Path(args.reports).resolve() if args.reports else root / "reports"
    errors: list[str] = []

    codes = load_benchmark_codes(config_path, errors)
    if args.benchmark_codes:
        codes = [part.strip() for part in args.benchmark_codes.split(",") if part.strip()]
    if not codes:
        codes = list(DEFAULT_BENCHMARK_CODES)

    records: dict[str, list[tuple[Any, Any]]] = {code: [] for code in codes}
    sources: dict[str, set[str]] = {code: set() for code in codes}
    databases_scanned: list[str] = []
    try:
        records, sources, databases_scanned = scan_cache_databases(cache_dir, codes, errors)
    except Exception as exc:  # 异常不得阻断主流程
        errors.append("scan_cache_databases crashed: %s" % exc)

    def cache_filter(path: Path) -> bool:
        name = path.name.lower()
        return any(key in name for key in ("kline", "bench", "report", "calendar", "trade"))

    text_info: dict[str, Any] = {
        "files_scanned": 0, "skipped_large": 0, "mentions": []
    }
    try:
        text_info = scan_text_files(
            [cache_dir, reports_dir], codes, errors, name_filter=None
        )
    except Exception as exc:
        errors.append("scan_text_files crashed: %s" % exc)

    summary = build_summary(
        codes, records, sources, args.threshold, databases_scanned,
        text_info, errors, cache_dir, reports_dir,
    )
    if args.format in ("text", "both"):
        print(format_text(summary))
    if args.format in ("json", "both"):
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
