# -*- coding: utf-8 -*-
"""A 股交易日历（集中式，带本地持久化缓存）

背景（2026-09-06 性能与稳定性迭代）：
  - 预取脚本原来靠 `weekday()` 猜"周六/周日"分流批次，法定节假日
    （春节/国庆连休、调休补班）完全无法覆盖，长假的闲置配额白白浪费；
  - 回测引擎在日历获取失败时降级为"周一到周五"，会把休市日与调休日
    误判为交易日，污染回测日期轴；
  - 全工程大量朴素 `datetime.now()`，部署时区非 Asia/Shanghai 时日期口径漂移。

设计：
  - 优先读本地缓存 data/cache/trade_calendar.json（{years: {...}, updated: ...}）；
  - 缓存缺失/过期才联网（akshare tool_trade_date_hist_sina），拉取后写盘；
  - 联网失败返回 None 表示"未知"，**绝不回退 weekday 猜测**（由调用方决定
    保守行为），避免把休市日当交易日。

对外接口（新增模块，不改动任何既有接口的返回结构）：
    is_trading_day(d) -> bool | None      None=未知
    is_trading_day_strict(d) -> bool      未知时抛 ValueError
    last_trading_day(d) -> date | None
    next_trading_day(d) -> date | None
    trading_days(start, end) -> list[str] | None
    beijing_now() -> datetime             统一时区入口
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CACHE_PATH = os.path.join(_ROOT, 'data', 'cache', 'trade_calendar.json')
_RUNTIME_CACHE_PATH = os.path.join(_ROOT, 'data', 'run_state', 'v5_trade_calendar.json')
_LOCK = threading.Lock()

# 缓存覆盖年份范围（跨年后自动扩展）
_MIN_YEAR = 2024
_CALENDAR_TTL_DAYS = 30  # 日历更新频率：节假日前会公布，30 天足够

_memory = {'years': {}, 'updated': None}


def beijing_now() -> datetime:
    """统一时区入口：返回 Asia/Shanghai 当前时间（naive，方便与既有代码比较）。

    全工程应以此替代朴素 datetime.now()，避免部署时区非北京时日期口径漂移。
    """
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def _cached_days_from_path(path, sd, ed, *, require_fresh):
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        updated = _to_date(data['updated'])
        age = (beijing_now().date() - updated).days
        years = data['years']
        is_runtime = Path(path).resolve() == Path(_RUNTIME_CACHE_PATH).resolve()
        if is_runtime and data.get('source') != 'akshare.tool_trade_date_hist_sina':
            return None
        if ((require_fresh and (age < 0 or age > _CALENDAR_TTL_DAYS)) or
                any(not years.get(str(y)) for y in range(sd.year, ed.year + 1))):
            return None
        dates = set()
        for year in range(sd.year, ed.year + 1):
            year_days = []
            for value in years[str(year)]:
                day = _to_date(value)
                if day.year != year:
                    return None
                year_days.append(day)
                if sd <= day <= ed:
                    dates.add(day)
            # A partial-year cache cannot establish that a missing day is a holiday.
            if min(year_days).month != 1 or min(year_days).day > 15 or max(year_days).month != 12 or max(year_days).day < 15:
                return None
            if is_runtime and len(set(year_days)) < 200:
                return None
        return sorted(dates)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _readonly_cache_paths():
    return tuple(dict.fromkeys((_RUNTIME_CACHE_PATH, _CACHE_PATH)))


def cached_trading_days_readonly(start, end):
    """Return fresh cached days without refreshing or writing either cache."""
    sd, ed = _to_date(start), _to_date(end)
    if sd > ed:
        return None
    for path in _readonly_cache_paths():
        days = _cached_days_from_path(path, sd, ed, require_fresh=True)
        if days is not None:
            return days
    return None


def is_trading_day_readonly(day=None):
    day = _to_date(day)
    days = cached_trading_days_readonly(day, day)
    return None if days is None else day in days


def cached_trading_day_hint(day=None):
    """Return a non-mutating stale-calendar hint for reference work only.

    Unlike :func:`is_trading_day_readonly`, this deliberately ignores cache
    age.  It still requires a structurally complete target year and therefore
    must never authorize a formal recommendation, acceptance evidence, or a
    historical signal write.  Its sole purpose is to avoid suppressing a
    clearly labelled reference briefing while a calendar refresh is pending.
    """
    try:
        target = _to_date(day)
        for path in _readonly_cache_paths():
            days = _cached_days_from_path(path, target, target, require_fresh=False)
            if days is not None:
                return target in days
        return None
    except (ValueError, TypeError):
        return None


def refresh_v5_runtime_calendar(*, path=None, now=None, fetch_fn=None):
    """Atomically save a validated free-source calendar without touching user cache."""
    path = Path(path or _RUNTIME_CACHE_PATH)
    now = now or beijing_now()
    if not isinstance(now, datetime) or now.tzinfo is not None:
        raise ValueError('now 必须是无时区北京时间')
    if fetch_fn is None:
        import akshare as ak
        fetch_fn = ak.tool_trade_date_hist_sina
    frame = fetch_fn()
    try:
        values = frame['trade_date']
    except (KeyError, TypeError) as exc:
        raise ValueError('免费源交易日历缺少 trade_date') from exc
    years = {}
    for value in values:
        parsed = _to_date(value)
        years.setdefault(str(parsed.year), set()).add(parsed.isoformat())
    target = sorted(_to_date(value) for value in years.get(str(now.year), ()))
    if (len(target) < 200 or min(target).month != 1 or min(target).day > 15 or
            max(target).month != 12 or max(target).day < 15):
        raise ValueError(f'免费源未提供完整 {now.year} 年交易日历')
    payload = {'updated': now.date().isoformat(),
               'retrieved_at_beijing': now.isoformat(),
               'source': 'akshare.tool_trade_date_hist_sina',
               'years': {year: sorted(days) for year, days in years.items()}}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return {'path': str(path.resolve()), 'updated': payload['updated'],
            'source': payload['source'], 'years': sorted(payload['years']),
            'target_year_days': len(target)}


def last_trading_day_readonly(day=None):
    day = _to_date(day)
    days = cached_trading_days_readonly(day - timedelta(days=30), day)
    return days[-1] if days else None


def _ensure_loaded(force_refresh: bool = False) -> bool:
    """加载日历到内存。返回 True=内存中有可用日历数据。"""
    with _LOCK:
        if _memory['years'] and not force_refresh:
            return True
        # 1) 本地缓存
        try:
            if os.path.exists(_CACHE_PATH):
                with open(_CACHE_PATH, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                years = data.get('years') or {}
                updated = data.get('updated')
                if years:
                    _memory['years'] = years
                    _memory['updated'] = updated
                    stale = True
                    if updated:
                        try:
                            age = (datetime.now() - datetime.strptime(updated, '%Y-%m-%d')).days
                            stale = age > _CALENDAR_TTL_DAYS
                        except Exception:
                            stale = True
                    if not stale and not force_refresh:
                        return True
        except Exception as e:
            logger.warning(f"交易日历缓存读取失败: {str(e)[:60]}")

        # 2) 联网刷新（akshare）；失败则保留旧缓存（可能过期但可用）
        try:
            import akshare as ak
            df = ak.tool_trade_date_hist_sina()
            years = {}
            for v in df['trade_date']:
                s = str(v)
                if len(s) >= 8:
                    years.setdefault(s[:4], set()).add(s[:10])
            _memory['years'] = {y: sorted(days) for y, days in years.items()}
            _memory['updated'] = datetime.now().strftime('%Y-%m-%d')
            try:
                os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
                tmp = _CACHE_PATH + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump({'updated': _memory['updated'],
                               'years': {y: days for y, days in _memory['years'].items()}}, f)
                os.replace(tmp, _CACHE_PATH)
            except Exception as e:
                logger.warning(f"交易日历缓存写入失败: {str(e)[:60]}")
            return True
        except Exception as e:
            logger.warning(f"交易日历联网获取失败: {str(e)[:80]}")
            return bool(_memory['years'])


def _to_date(d) -> date:
    if d is None:
        return beijing_now().date()
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    return datetime.strptime(str(d)[:10], '%Y-%m-%d').date()


def _all_days() -> set:
    s = set()
    for days in _memory['years'].values():
        s.update(days)
    return s


def _covered_years() -> set:
    return {int(y) for y in _memory['years']}


def trading_days(start, end) -> list:
    """返回 [start, end] 闭区间内的交易日列表（升序），未知时返回 None。

    2026-09-22 修复（缺陷排查 P2-1）：区间末端**超出日历覆盖年份**时返回 None
    （未知），而不是返回一个不完整的列表 —— 原实现只在 `ed.year > max_year + 1`
    时告警（off-by-one，恰好漏掉最危险的那一年），并把"未覆盖"当"没有交易日"
    返回，调用方（如 backtest_engine）会静默按空日历跑。
    """
    if not _ensure_loaded():
        return None
    sd, ed = _to_date(start), _to_date(end)
    years = _covered_years()
    if years and ed.year > max(years):
        logger.warning(f"交易日历缓存未覆盖 {ed.year} 年（已覆盖至 {max(years)}）"
                       f"→ 返回 None（未知）而非不完整列表")
        return None
    all_days = _all_days()
    out, cur = [], sd
    while cur <= ed:
        ds = cur.strftime('%Y-%m-%d')
        if ds in all_days:
            out.append(ds)
        cur += timedelta(days=1)
    return out


def is_trading_day(d=None):
    """是否为交易日。返回 True/False，日历不可用或年份未覆盖时返回 None（未知，不猜）。

    2026-09-22 修复（缺陷排查 P2-1）：原实现在"年份超出覆盖范围"时返回 **False**
    —— 把"未知"伪装成"非交易日"。后果：2027 年首个交易日会走"非交易日"分支，
    `daily_job` 跳过尾盘选股、交易日守卫拒绝写入，且日志写"为非交易日"。
    现改为返回 None（未知），由调用方按保守策略处理。
    """
    if not _ensure_loaded():
        return None
    dt = _to_date(d)
    years = _covered_years()
    if years and dt.year > max(years):
        logger.warning(f"交易日历未覆盖 {dt.year} 年（已覆盖至 {max(years)}）"
                       f"→ is_trading_day 返回 None（未知）")
        return None
    return dt.strftime('%Y-%m-%d') in _all_days()


def is_trading_day_strict(d=None) -> bool:
    """严格判定：日历不可用时抛异常（用于"绝不能误判"的场景）。"""
    r = is_trading_day(d)
    if r is None:
        raise ValueError("交易日历不可用（缓存缺失且联网失败），拒绝猜测交易日")
    return r


def last_trading_day(d=None):
    """不晚于 d 的最后一个交易日（d 为交易日时返回 d 自身）；未知返回 None。"""
    if not _ensure_loaded():
        return None
    all_days = _all_days()
    cur = _to_date(d)
    for _ in range(30):
        ds = cur.strftime('%Y-%m-%d')
        if ds in all_days:
            return cur
        cur -= timedelta(days=1)
    return None


def next_trading_day(d=None):
    """严格晚于 d 的下一个交易日；未知返回 None。"""
    if not _ensure_loaded():
        return None
    all_days = _all_days()
    cur = _to_date(d) + timedelta(days=1)
    for _ in range(30):
        ds = cur.strftime('%Y-%m-%d')
        if ds in all_days:
            return cur
        cur += timedelta(days=1)
    return None


def refresh() -> bool:
    """强制刷新日历（可挂到月度 cron）。"""
    return _ensure_loaded(force_refresh=True)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    today = beijing_now().date()
    print('今天:', today, '是否交易日:', is_trading_day(today))
    print('上一交易日:', last_trading_day(today))
    print('下一交易日:', next_trading_day(today))
