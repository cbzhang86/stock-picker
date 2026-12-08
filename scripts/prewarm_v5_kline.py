"""Prewarm source-labelled daily bars before the 14:50 decision path.

BaoStock 0.9.4 exposes a full-market daily endpoint. 每次运行都必须把结果写成
data/run_state/v5_kline_prewarm.json 回执（含 success、date、codes、bars、
started_at、finished_at、sources、errors），失败也要显式落盘，不能静默退出。

历史深度：每只票至少 MIN_HISTORY_SESSIONS(60) 个交易日——20 日均额窗口、
MA20 闸门，再加余量。缓存为空、基线不足、旧快照缺少除权参考价或历史深度
不够时，自动按 60 个交易日重新下载（冷启动）；已经够深时只增量补最近一个
完整交易日。No recommendation or order is generated here.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import tempfile
from concurrent.futures import (FIRST_COMPLETED, ProcessPoolExecutor,
                                ThreadPoolExecutor, as_completed, wait)
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
logger = logging.getLogger(__name__)

BAOSTOCK_FIELDS = [
    'date', 'code', 'open', 'high', 'low', 'close', 'preclose', 'volume',
    'amount', 'adjustflag', 'turn', 'tradestatus', 'pctChg', 'peTTM',
    'pbMRQ', 'psTTM', 'pcfNcfTTM', 'isST',
]
BAOSTOCK_CODE_FIELDS = [
    'date', 'code', 'open', 'high', 'low', 'close', 'preclose', 'volume', 'amount',
    'adjustflag', 'tradestatus',
]

BAOSTOCK_SH_PREFIXES = ('600', '601', '603', '605', '688', '689')
"""BaoStock 证券代码里属于沪市的号段；不在这里的一律拼 sz.。

必须与 core/data_engine.py:215 的 DataEngine.SH_PREFIXES 保持一致——两边不一致
时，同一只票在缓存层与预热层会被拼成不同的市场前缀。2026-12-08 审查实测：
sh.689009 能取回 26 行日线，sz.689009 返回空表；原先这里缺 '689'，689009（沪市
CDR）在逐票通道永远查不到数据，冷启动分批里每一批都失败、永远到不了 60 个交易日
深度（守卫测试 tests/test_v5_prewarm.py 钉住两处号段一致）。

302（深市新代码段，例 302132）落 else 分支的 sz. 是正确的，无需单列。
"""


def baostock_symbol(code):
    """裸六位代码 -> BaoStock 要求的 sh./sz. 前缀形式。"""
    code = str(code).strip()
    return ('sh.' if code.startswith(BAOSTOCK_SH_PREFIXES) else 'sz.') + code

MIN_HISTORY_SESSIONS = 60
"""每只票必须保留的交易日根数：20 日均额窗口 + MA20 闸门 + 余量。"""
LEGACY_BOOTSTRAP_SESSIONS = 35
"""旧版引导窗口，仅用于兼容历史日志与回滚说明。"""
COLD_START_BATCH_CODES = 300
"""冷启动单批代码数（按代码分批的批大小）。

单批耗时推算：BaoStock 逐票接口实测 1.34 秒/只（一次调用取回整段 60 个交易日），
300 只 × 1.34 秒 ≈ 402 秒 < 600 秒安全线，也远低于守护进程的
KLINE_PREWARM_TIMEOUT_SECONDS=900，所以任何一批都不会把 job 拖超时。

为什么冷启动批必须走逐票通道：bulk 接口的粒度是「整市场 × 一天」，一次查询就把
5000 多只全拿回来，实测 100.9 秒/日；60 天冷启动固定约 100.9 × 60 ≈ 6054 秒，
和批里放多少只代码完全无关 —— 按代码分批对 bulk 没有任何提速作用。只有逐票通道
的成本随批大小线性增长（1.34 秒 × 批大小），分批才能真正把单批压进超时之内。

全市场 5222 只按 300 只一批拆成约 18 批，每批独立跑完并落盘，断点可续跑。
"""
RUN_STATE_RECEIPT = PROJECT_ROOT / 'data' / 'run_state' / 'v5_kline_prewarm.json'
DRY_RUN_RECEIPT_NAME = 'v5_kline_prewarm.dryrun.json'
DRY_RUN_DEFAULT_CODES = ('600000', '000001', '600519', '000651', '600036')
ATTEMPTED_STALE_DAYS = 3
RECEIPT_HISTORY_KEEP_DAYS = 45
"""回执里按交易日保留成功/失败的天数：够数「连续 5 个交易日」还能回溯一个多月。"""
"""同一次失败之后多少天内还认这条记录。

有的代码永远拿不到 60 个交易日：退市整理、长期停牌、次新股上市不足 60 根。全市场
实测（2026-09-04..2026-12-04）有 105 只有效 K 线不足 60 根，最少的只有 3 根 —— 对它们
「再拉一次」不可能改变结果，只能记成「已尽力」，否则 next_batch_offset 会永远停在
同一只票上（实测卡在 offset=148，每批只挑出 10 只，十天推不动）。

但「已尽力」不能按「这次失败了」判：一次网络抖动、一次登录态互踢不该把一批票永久
判死。判据是「真的取到过数据（bars>0）、只是深度不够」且连续失败到阈值。
"""
FAILED_ATTEMPTS_TO_SETTLE = 2
"""同一只票连续失败多少次、且每次都真的取到过数据，才判定再试也没用。"""

PUBLISH_READY_TIME = time(19, 0)
"""baostock 的当日日线几点算「已经发布」。

实测证据：旧库 data/cache/v5_kline_cache.db 里 (required_date=2026-12-04,
retrieved_at 日期=2026-12-04) 这一对快照的时间是 18:53:38；新库同一交易日的
快照是次日补的。scripts/update_kline_daily.py 的模块说明也写着 baostock
「当日数据通常要等到晚间才发布」，所以它只做事后回补、不做 15:05 当日链路。

盘后链路 15:30 跑预热时，_required_kline_date() 已经把 required 算成当天
（15:00 之后 requested == now.date()），但 baostock 此刻还没有当天的行 ——
不退回上一个已发布交易日的话，这一轮的抓取必然「覆盖不足」，回执永远
success=false，阶段 0.1 的「连续 5 个交易日 success=true」在物理上不可达
（与 5.6.14 的分批切片是同一类问题：验收条件被实现细节堵死）。

19:00 之后跑（手工补跑、晚间守护进程）仍按当天算，当天数据当天入库。
"""


def _published_day(required, now):
    """把「日历上的最近完整交易日」换成「baostock 真的已经发布了的那一天」。

    返回 (目标交易日, 是否因发布延迟而回退)。只有 required 就是今天、且当前
    早于 PUBLISH_READY_TIME 时才需要回退；其余情况原样返回，不做任何猜测。
    """
    if required is None or required != now.date() or now.time() >= PUBLISH_READY_TIME:
        return required, False
    from core.trading_calendar import last_trading_day_readonly
    previous = last_trading_day_readonly(required - timedelta(days=1))
    if previous is None or previous >= required:
        return required, False
    return previous, True


def factor_history_ready(bars, source):
    from core.data_quality_monitor import DataQualityMonitor
    from core.v5_kline_cache import SOURCE_UNITS
    if source not in SOURCE_UNITS or bars is None or 'preclose' not in bars:
        return False
    candidate = bars.copy()
    volume_unit, amount_unit = SOURCE_UNITS[source]
    candidate.attrs['v5_provenance'] = {
        'source': source, 'volume_unit': volume_unit,
        'amount_unit': amount_unit}
    references = pd.to_numeric(candidate['preclose'], errors='coerce').tail(60)
    return (len(references) >= 30 and references.notna().all() and
            (references > 0).all() and
            DataQualityMonitor.amount_factor_coverage_reason(
                [{'kline_df': candidate}]) is None)


def history_depth(bars):
    """返回快照里真实存在的交易日根数，用于 60 日深度校验。"""
    if bars is None or getattr(bars, 'empty', True) or 'date' not in bars:
        return 0
    dates = pd.to_datetime(bars['date'], errors='coerce').dropna()
    return int(dates.dt.normalize().nunique())


def history_deep_enough(bars, minimum_sessions=MIN_HISTORY_SESSIONS):
    """历史深度是否覆盖 20 日均额窗口、MA20 闸门并留有余量。"""
    return history_depth(bars) >= minimum_sessions


# 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
def cache_ready(bars, source, minimum_sessions=MIN_HISTORY_SESSIONS):
    """成交额口径合格且历史深度达标，才算可用的日线快照。"""
    return (factor_history_ready(bars, source) and
            history_deep_enough(bars, minimum_sessions))


def _fallback_note(required, calendar_required):
    """回执里那句「今天没发布、退回到哪一天」的人话说明（没回退则返回空串）。"""
    if calendar_required is None or required == calendar_required:
        return ''
    return ('baostock 尚未发布 %s 的日线（当日数据通常 %s 之后才发布），'
            '本轮按上一交易日 %s 预热'
            % (calendar_required.isoformat(), PUBLISH_READY_TIME.strftime('%H:%M'),
               required.isoformat()))


def _settled_failures(previous, required_date, *, minimum_sessions=MIN_HISTORY_SESSIONS):
    """保留仍在重试窗口内的失败记录，丢掉过期记录和已经够深的票。

    记录形状：{code: {'attempts': 次数, 'date': 'YYYY-MM-DD', 'bars': 当日根数,
    'channel_ok': 这批里其它票有没有取到数据}}。

    收两种票：
    1. 真的取到过数据、但不足 60 根 —— 历史就这么多，再拉也不会变长；
    2. 一根都没返回、**但同批其它票正常返回**（channel_ok）—— 说明通道是通的，
       是这只票本身取不到（已退市、代码失效），下一轮重试也是一样的结果。
    第二种必须挂 channel_ok 才收：整批全空是通道故障，那种情况一票都不能落定，
    否则一次 BaoStock 抖动会把整个市场判死。
    """
    kept = {}
    for code, entry in (previous or {}).items():
        if not isinstance(entry, dict):
            continue
        try:
            attempts = int(entry.get('attempts') or 0)
            day = date.fromisoformat(str(entry.get('date'))[:10])
            bars = int(entry.get('bars') or 0)
        except (TypeError, ValueError):
            continue
        channel_ok = bool(entry.get('channel_ok'))
        if attempts < 1 or not 0 <= bars < minimum_sessions:
            continue
        if bars == 0 and not channel_ok:
            continue
        if abs((required_date - day).days) > ATTEMPTED_STALE_DAYS:
            continue
        kept[str(code).zfill(6)] = {'attempts': attempts, 'date': day.isoformat(),
                                    'bars': bars, 'channel_ok': channel_ok}
    return kept


def _prune_settled(previous, required_date, *, minimum_sessions=MIN_HISTORY_SESSIONS):
    """只丢掉「没落定、而且过期」的记录，落定的票一直留着。

    _settled_failures 的 3 天窗口是给还没判死的票重试用的；落定的票不会再重试，
    它的记录唯一用途是把 settled 集合带到下一轮。按窗口一起丢掉的话，T+4 之后
    的回执就只剩最近三天的记录，settled 从 86 掉回个位数，offset 退回去重拉那些
    永远拿不到 60 根日线的票（2026-12-06 实测）。
    """
    kept = {}
    for code, entry in (previous or {}).items():
        if not isinstance(entry, dict):
            continue
        try:
            attempts = int(entry.get('attempts') or 0)
            day = date.fromisoformat(str(entry.get('date'))[:10])
            bars = int(entry.get('bars') or 0)
        except (TypeError, ValueError):
            continue
        if attempts < 1 or not 0 <= bars < minimum_sessions:
            continue
        channel_ok = bool(entry.get('channel_ok'))
        # 通道故障那种记录（bars=0 且 channel_ok=False）不落定，但必须留在表里：
        # 它带着 attempts=1 交代「这轮整批是空的」，扔了下一轮就分不清是第几次。
        fresh = abs((required_date - day).days) <= ATTEMPTED_STALE_DAYS
        settleable = bars > 0 or channel_ok
        settled = attempts >= FAILED_ATTEMPTS_TO_SETTLE and settleable
        if not (fresh or settled):
            continue
        kept[str(code).zfill(6)] = {'attempts': attempts, 'date': day.isoformat(),
                                    'bars': bars, 'channel_ok': channel_ok}
    return kept


def _sticky_failures(previous, required_date, *, minimum_sessions=MIN_HISTORY_SESSIONS):
    """读回执时用的失败表：只按票筛，不按时间筛。

    回执里的失败表已经由「date 必须等于本次 required_date」筛过一轮（见
    _load_attempted），再套 3 天新鲜度窗口是第二重过滤：冷启动跑几十轮，窗口一过
    attempts 就归零，票永远追不上 FAILED_ATTEMPTS_TO_SETTLE，而落定的票又会复活。
    3 天窗口保留在 _settled_failures 里，管的是「新写进来的记录」。
    """
    kept = {}
    for code, entry in (previous or {}).items():
        if not isinstance(entry, dict):
            continue
        try:
            attempts = int(entry.get('attempts') or 0)
            day = date.fromisoformat(str(entry.get('date'))[:10])
            bars = int(entry.get('bars') or 0)
        except (TypeError, ValueError):
            continue
        channel_ok = bool(entry.get('channel_ok'))
        if attempts < 1 or not 0 <= bars < minimum_sessions:
            continue
        if bars == 0 and not channel_ok:
            continue
        kept[str(code).zfill(6)] = {'attempts': attempts, 'date': day.isoformat(),
                                    'bars': bars, 'channel_ok': channel_ok}
    return kept


def _merge_failures(previous, batch_short, required_date, *,
                   batch_empty=(), channel_ok=False, settled=None):
    """把本批没能到 60 日深度的代码折进累计失败表（同日重跑累加）。

    batch_short 是「取到过数据但不够深」的 {code: 根数}；batch_empty 是一根都没
    返回的代码。后者只有在 channel_ok（同批其它票正常返回）时才记成可落定的失败，
    否则记一条 attempts 但不带 channel_ok，下一轮照样重试。
    """
    merged = dict(previous or {})
    today = required_date.isoformat()
    for code, bars in (batch_short or {}).items():
        code = str(code).zfill(6)
        prior = merged.get(code) or {}
        # 能返回 bar 就证明通道对这只票是通的，channel_ok 记真：这个字段的用途
        # 是区分「票本身取不到」与「整批通道故障」，不是「历史够不够长」。
        merged[code] = {'attempts': int(prior.get('attempts') or 0) + 1,
                        'date': today, 'bars': int(bars or 0),
                        'channel_ok': True}
    for code in (batch_empty or ()):
        code = str(code).zfill(6)
        prior = merged.get(code) or {}
        merged[code] = {'attempts': int(prior.get('attempts') or 0) + 1,
                        'date': today, 'bars': 0,
                        'channel_ok': bool(channel_ok or prior.get('channel_ok'))}
    # 已落定的票即使本批没被选中也必须继续留在表里：settled 集合没有别的持久化
    # 位置，表里少一条，下一轮就少落定一只，回执的 settled 会一点点漏光。
    for code in (settled or ()):
        merged.setdefault(str(code).zfill(6), {'attempts': 0, 'date': today,
                                               'bars': 0, 'channel_ok': True})
    return merged


def _carry_failures(*ledgers, minimum_sessions=MIN_HISTORY_SESSIONS):
    """把几份失败表并成一份：同一只票保留「更强」的那条，不累加次数。

    回执里的失败表要跨轮交接，而 _merge_failures 是「本批新失败 -> 次数 +1」的
    语义；拿它合并两份已经算好的表会把次数重复累加（甚至把 bars 当成根数再解析）。
    这里只做并集：次数多的优先，次数相同取 bars 大的（更接近 60 根的那次）。
    """
    merged = {}
    for ledger in ledgers:
        for code, entry in (ledger or {}).items():
            if not isinstance(entry, dict):
                continue
            code = str(code).zfill(6)
            value = {'attempts': int(entry.get('attempts') or 0),
                     'date': str(entry.get('date'))[:10],
                     'bars': int(entry.get('bars') or 0),
                     'channel_ok': bool(entry.get('channel_ok'))}
            prior = merged.get(code)
            if prior is None or value['attempts'] > prior['attempts'] or (
                    value['attempts'] == prior['attempts']
                    and value['bars'] > prior['bars']):
                merged[code] = value
    return merged

def _settled_codes(attempted):
    """连续失败到阈值、且失败是这只票自己的问题 = 再试也没用。

    两种都算：历史不足 60 根（数据源就给这么多），或一根都取不到但同批其它票
    正常（票本身失效）。整批全空的记录不带 channel_ok，永远不落定。
    """
    settled = set()
    for code, entry in (attempted or {}).items():
        if not isinstance(entry, dict):
            continue
        if int(entry.get('attempts') or 0) < FAILED_ATTEMPTS_TO_SETTLE:
            continue
        bars = int(entry.get('bars') or 0)
        if 0 < bars < MIN_HISTORY_SESSIONS:
            settled.add(str(code).zfill(6))
        elif bars == 0 and entry.get('channel_ok'):
            settled.add(str(code).zfill(6))
    return settled


def _settled_count(codes, frames, attempted):
    """完成度 = 已经够深的 + 已判定再试也没用的。"""
    settled = _settled_codes(attempted)
    return sum(1 for code in codes
               if history_deep_enough((frames or {}).get(code)) or code in settled)


def _ready_count(codes, frames, attempted, source='baostock'):
    """成交额口径合格 + 已落定的代码数（两者取并集，避免重复计数）。

    早退与快照统计都必须走这里：落定的票往往同时是 factor_history_ready 的，
    直接相加会算出 1.5 这种覆盖率。
    """
    settled = _settled_codes(attempted)
    return sum(1 for code in codes
               if code in settled
               or factor_history_ready((frames or {}).get(code), source))


CODE_COLUMNS = ('code', '代码', '股票代码', '证券代码')
NAME_COLUMNS = ('code_name', 'name', '名称', '股票简称', '证券简称')
"""名册接口的列名在多版本 akshare 之间会漂移。

2026-12-07 14:46 与 14:48 两次盘前采集都以「当前股票名册为空或证券重复」失败，
而同一台机器手工调用 ak.stock_info_a_code_name() 返回 5582 行、列名是
code/name —— 说明失败那两次拿到的列名不是这两列（旧版本给 code_name，
个别端点给中文列名）。写死单个别名时列名一变就是全空名册，且异常文本不带
实际列名，运维只能靠猜。这里改成按别名取列，取不到就把真实列名回显出来。
"""


def _pick_column(columns, aliases):
    lowered = {str(col).strip().lower(): str(col) for col in list(columns)}
    for alias in aliases:
        hit = lowered.get(alias.lower())
        if hit:
            return hit
    return None


def fetch_current_roster(engine, attempts=3, retry_sleep=2.0):
    """抓当前全市场名册（含 ST/退市标记）。

    2026-12-07 修复：原先只调一次 akshare，一次抖动就让整个股票池快照采集
    失败（当天 14:46 与 14:48 连续两次因此 exit 1，universe_v5.db 直接断到
    12-05）。名册是分 18 段翻页拉的，中间任何一段超时都会整体抛错，所以这里
    按次数重试；重试之间让 akshare 的进程内缓存有机会生效（同一天第二次调用
    实测 0.0 秒返回）。
    """
    import akshare as ak
    listed = None
    last_exc = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            listed = ak.stock_info_a_code_name()
            if listed is not None and len(listed):
                break
            last_exc = ValueError('akshare 名册接口返回空表')
        except Exception as exc:  # noqa: BLE001 - 网络抖动一律重试
            last_exc = exc
        if attempt < attempts:
            logger.warning('akshare 名册采集第 %d 次失败（%s），%.1fs 后重试',
                           attempt, str(last_exc)[:120], retry_sleep)
            time.sleep(retry_sleep)
    if listed is None or not len(listed):
        raise ValueError('akshare 名册采集失败（已重试 %d 次）：%s'
                         % (attempts, str(last_exc)[:200]))
    code_col = _pick_column(listed.columns, CODE_COLUMNS)
    name_col = _pick_column(listed.columns, NAME_COLUMNS)
    if code_col is None or name_col is None:
        raise ValueError('akshare 名册接口列名不可识别：实际列 %s'
                         % list(listed.columns))
    roster = []
    for row in listed.to_dict('records'):
        code = str(row.get(code_col) or '').zfill(6)
        name = str(row.get(name_col) or '').strip()
        if code.startswith(engine.SH_PREFIXES + engine.SZ_PREFIXES) and name:
            upper = name.upper()
            roster.append({'code': code, 'name': name, 'listed': True,
                           'st': 'ST' in upper, 'suspended': None,
                           'delisting': '退' in name})
    if not roster or len({row['code'] for row in roster}) != len(roster):
        raise ValueError('当前股票名册为空或证券重复：实际列 %s，样本 %d 行'
                         % (list(listed.columns), len(listed)))
    return roster


def fetch_current_codes(engine):
    return [row['code'] for row in fetch_current_roster(engine)
            if not row['st'] and not row['delisting']]


def prewarm(codes, fetch_one, now, workers=4):
    """Legacy bounded worker helper retained for unit and recovery tooling."""
    success = failures = 0
    if not 1 <= workers <= 8:
        raise ValueError('并发数必须在1至8之间')
    submitted = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        active = {}
        while active or (submitted < len(codes) and now().time() < time(14, 40)):
            while submitted < len(codes) and len(active) < workers and now().time() < time(14, 40):
                code = codes[submitted]
                active[pool.submit(fetch_one, code)] = code
                submitted += 1
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                active.pop(future)
                try:
                    if future.result():
                        success += 1
                    else:
                        failures += 1
                except Exception as exc:
                    logger.warning('预热失败: %s', str(exc)[:120])
                    failures += 1
    return success, failures, len(codes) - submitted


def _parse_bulk_rows(rows, expected_date, wanted_codes):
    parsed = {}
    for raw in rows:
        if len(raw) != len(BAOSTOCK_FIELDS):
            raise ValueError('BaoStock 全市场日线字段数量异常')
        row = dict(zip(BAOSTOCK_FIELDS, raw))
        code_raw = str(row['code'])
        if not code_raw.startswith(('sh.', 'sz.')):
            continue
        code = code_raw[3:].zfill(6)
        if code not in wanted_codes:
            continue
        if row['date'] != expected_date.isoformat() or row['adjustflag'] != '3':
            raise ValueError('BaoStock 日线日期或复权口径异常')
        if code in parsed:
            raise ValueError('BaoStock 全市场日线证券重复')
        try:
            preclose = float(row['preclose'])
            if preclose <= 0:
                continue
            # 停牌日 BaoStock 在 bulk 通道也把 volume/amount 返回成空字符串
            # （tradestatus='0'，OHLC 沿用前收）。这种行没有任何成交，写进快照
            # 只会把 20 日均额窗口污染成 0；而 float('') 会抛 ValueError，被
            # 下面那个 except 当成「数值无效」把整批 5000 多只一起判失败 ——
            # 2026-12-07 实测 3 只停牌票（603213/688496/002717）就让整轮预热
            # 走不到 append_snapshots，当天快照一条都没写进去，次日 14:46 决策
            # 全市场拿不到 kline_df 直接熔断。个股通道 _parse_code_rows 早就
            # 跳过这类行（见 000582 那条注释），这里补齐同一口径。
            if not str(row['volume']).strip() or not str(row['amount']).strip():
                continue
            parsed[code] = {
                'date': expected_date.isoformat(), 'open': float(row['open']),
                'high': float(row['high']), 'low': float(row['low']),
                'close': float(row['close']), 'volume': float(row['volume']),
                'amount': float(row['amount']), 'preclose': preclose}
        except (TypeError, ValueError) as exc:
            raise ValueError(f'BaoStock 日线数值无效: {code}') from exc
    return parsed


def fetch_baostock_market_days(days, codes, *, baostock_module=None):
    """Fetch completed full-market sessions under one BaoStock login."""
    if not days or not codes:
        raise ValueError('BaoStock 批量预热日期或证券为空')
    if baostock_module is None:
        import baostock as baostock_module
    if not hasattr(baostock_module, 'query_daily_history_k_AStock'):
        raise RuntimeError('需要 baostock>=0.9.4 的全市场日线接口')
    from core.baostock_rows import read_complete_rows
    login = baostock_module.login()
    if login.error_code != '0':
        raise RuntimeError('BaoStock 登录失败: ' + login.error_msg)
    by_code = {code: [] for code in codes}
    day_counts = {}
    try:
        for session_day in days:
            print(json.dumps({'event': 'baostock_market_day_start',
                              'date': session_day.isoformat()},
                             ensure_ascii=False, sort_keys=True), flush=True)
            result = baostock_module.query_daily_history_k_AStock(
                date=session_day.isoformat())
            rows = read_complete_rows(result)
            parsed = _parse_bulk_rows(rows, session_day, set(codes))
            day_counts[session_day.isoformat()] = len(parsed)
            if len(parsed) < max(1, int(len(codes) * 0.75)):
                raise RuntimeError(
                    f'BaoStock 全市场日线覆盖不足: {session_day} '
                    f'{len(parsed)}/{len(codes)}')
            for code, row in parsed.items():
                by_code[code].append(row)
            print(json.dumps({'event': 'baostock_market_day_complete',
                              'date': session_day.isoformat(),
                              'rows': len(parsed)},
                             ensure_ascii=False, sort_keys=True), flush=True)
    finally:
        baostock_module.logout()
    return by_code, day_counts


def _parse_code_rows(rows, wanted_days, expected_code):
    parsed = []
    for raw in rows:
        if len(raw) != len(BAOSTOCK_CODE_FIELDS):
            raise ValueError('BaoStock 个股日线字段数量异常')
        row = dict(zip(BAOSTOCK_CODE_FIELDS, raw))
        code_raw = str(row['code'])
        code = code_raw[3:].zfill(6) if code_raw.startswith(('sh.', 'sz.')) else ''
        if code != expected_code or row['adjustflag'] != '3':
            raise ValueError('BaoStock 个股代码或复权口径异常')
        if row['date'] not in wanted_days:
            continue
        try:
            preclose = float(row['preclose'])
            if preclose <= 0:
                continue
            # 停牌日 BaoStock 把 volume/amount 返回成空字符串（tradestatus='0'）。
            # 这种行没有成交量，写进快照只会把成交额窗口污染成 0，必须跳过而不是
            # 让整只票失败 —— 一只票 60 行里有 2 行停牌，整票丢掉就等于把它判死，
            # 实测这一条让 000582 等 9 只票每批都失败、冷启动 tenth 天推不动。
            if not str(row['volume']).strip() or not str(row['amount']).strip():
                continue
            volume = float(row['volume'])
            if volume <= 0:
                continue
            parsed.append({
                'date': row['date'], 'open': float(row['open']),
                'high': float(row['high']), 'low': float(row['low']),
                'close': float(row['close']), 'volume': volume,
                'amount': float(row['amount']), 'preclose': preclose})
        except (TypeError, ValueError) as exc:
            raise ValueError(f'BaoStock 个股日线数值无效: {code}') from exc
    if len({row['date'] for row in parsed}) != len(parsed):
        raise ValueError(f'BaoStock 个股日线日期重复: {expected_code}')
    return parsed


def _fetch_baostock_code_chunk(payload):
    """Process-isolated BaoStock connection for a code chunk."""
    codes, day_strings = payload
    import baostock as bs
    from core.baostock_rows import read_complete_rows
    login = bs.login()
    if login.error_code != '0':
        return {}, [(code, 'BaoStock 登录失败: ' + login.error_msg)
                    for code in codes]
    start, end, wanted = day_strings[0], day_strings[-1], set(day_strings)
    result, failures = {}, []
    try:
        for index, code in enumerate(codes, 1):
            bs_code = baostock_symbol(code)
            try:
                query = bs.query_history_k_data_plus(
                    bs_code, ','.join(BAOSTOCK_CODE_FIELDS),
                    start_date=start, end_date=end, frequency='d', adjustflag='3')
                rows = read_complete_rows(query)
                parsed = _parse_code_rows(rows, wanted, code)
                if parsed:
                    result[code] = parsed
            except Exception as exc:
                failures.append((code, str(exc)[:160]))
            if index % 100 == 0:
                print(json.dumps({'event': 'baostock_code_chunk_progress',
                                  'complete': index, 'total': len(codes),
                                  'failures': len(failures)},
                                 ensure_ascii=False, sort_keys=True), flush=True)
    finally:
        bs.logout()
    return result, failures


LOGIN_STATE_ERROR_MARKERS = ('用户未登录', 'BaoStock 登录失败', '未登录')
"""BaoStock 把登录态失效写进查询的错误消息；多进程共用一次登录会互相踢掉。"""


def _fetch_code_chunks(codes, day_strings, workers):
    """按进程数切块抓取，返回 (rows_by_code, failures)。"""
    chunks = [codes[index::workers] for index in range(workers)]
    chunks = [chunk for chunk in chunks if chunk]
    combined, failures = {}, []
    with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
        futures = {pool.submit(_fetch_baostock_code_chunk,
                               (chunk, day_strings)): chunk for chunk in chunks}
        for future in as_completed(futures):
            try:
                rows, failed = future.result()
            except Exception as exc:
                rows = {}
                failed = [(code, str(exc)[:160]) for code in futures[future]]
            overlap = set(combined).intersection(rows)
            if overlap:
                raise ValueError('BaoStock 个股引导证券重复')
            combined.update(rows)
            failures.extend(failed)
            print(json.dumps({'event': 'baostock_code_chunk_complete',
                              'codes_complete': len(combined),
                              'codes_total': len(codes),
                              'failures': len(failures)},
                             ensure_ascii=False, sort_keys=True), flush=True)
    return combined, failures


def fetch_baostock_code_history(days, codes, *, workers=1):
    """抓多日个股引导；默认单进程，登录态掉了就降级单进程重试，绝不静默丢票。"""
    if not 1 <= workers <= 8 or not days or not codes:
        raise ValueError('BaoStock 个股引导参数无效')
    day_strings = [day.isoformat() for day in days]
    codes = list(codes)
    combined, failures = _fetch_code_chunks(codes, day_strings, workers)
    login_lost = [item for item in failures
                  if any(marker in item[1] for marker in LOGIN_STATE_ERROR_MARKERS)]
    if login_lost and workers > 1:
        # 并发共用的 BaoStock 登录态会互相踢下线（--workers 3 实测报「用户未登录」）。
        # 这里不允许静默丢票：所有还没拿到数据的代码降级成单进程重试一遍。
        logger.warning('BaoStock 并发登录态失效 %d 只，降级单进程重试', len(login_lost))
        lost = {code for code, _ in login_lost}
        failures = [item for item in failures if item[0] not in lost]
        retry = [code for code in codes if code not in combined]
        retried, retry_failed = _fetch_code_chunks(retry, day_strings, 1)
        overlap = set(combined).intersection(retried)
        if overlap:
            raise ValueError('BaoStock 个股引导证券重复')
        combined.update(retried)
        failures.extend(retry_failed)
        print(json.dumps({'event': 'baostock_code_history_degraded',
                          'codes_retried': len(retry),
                          'codes_complete': len(combined),
                          'failures': len(failures)},
                         ensure_ascii=False, sort_keys=True), flush=True)
    day_counts = {day: sum(any(row['date'] == day for row in rows)
                           for rows in combined.values())
                  for day in day_strings}
    if failures:
        logger.warning('BaoStock 个股引导失败 %d 只，样例: %s',
                       len(failures), failures[:5])
    return combined, day_counts


def _frames_from_rows(rows_by_code, required_date, *, bases=None):
    frames = {}
    bases = bases or {}
    for code, new_rows in rows_by_code.items():
        parts = []
        if code in bases and bases[code] is not None and not bases[code].empty:
            parts.append(bases[code].loc[:, [
                'date', 'open', 'high', 'low', 'close', 'volume', 'amount',
                'preclose']])
        if new_rows:
            parts.append(pd.DataFrame(new_rows))
        if not parts:
            continue
        frame = pd.concat(parts, ignore_index=True)
        frame['date'] = pd.to_datetime(frame['date'], errors='raise')
        frame = (frame.drop_duplicates('date', keep='last').sort_values('date')
                 .tail(60).reset_index(drop=True))
        if not frame.empty and frame['date'].max().date() == required_date:
            frames[code] = frame
    return frames


def _batch_progress(total_codes, done_codes, *, required_date, batch, settled=0):
    """把「已完成 / 总数」折算成回执里的 progress，续跑靠它定位断点。

    done_codes 含已判定「再试也没用」的代码，settled 单独报一份：完成度不能只
    看 60 日深度，否则那 105 只有效 K 线不足 60 根的票会让 remaining 永远是 4761。
    """
    total = max(0, int(total_codes))
    done = min(max(0, int(done_codes)), total)
    window = batch.get('window') or {}
    return {'total_codes': total,
            'done_codes': done,
            'settled_codes': int(settled or 0),
            'remaining_codes': total - done,
            'ratio': (done / total) if total else 0.0,
            'required_date': required_date.isoformat(),
            'batch_size': int(batch.get('size') or 0),
            'batch_offset': int(batch.get('offset') or 0),
            'batch_index': int(batch.get('index') or 0),
            'batches_total': int(batch.get('total') or 1),
            'window_start': window.get('start'),
            'window_end': window.get('end')}


def next_batch_offset(path, codes, required_date, retrieved_at, attempted=None):
    """返回下一批的起点：排好序代码表里第一只还没落定的代码下标。

    「落定」= 已到 60 日深度，或已连续失败到阈值（attempted 里记着）。少了后半条，
    退市整理/长期停牌/次新票会把这个游标钉死在原地：实测 offset 卡在 148，每批
    只能挑出 10 只，剩余 4784 只永远轮不到。
    """
    from core.v5_kline_cache import read_snapshots
    ordered = sorted(set(str(code).zfill(6) for code in codes))
    if not ordered:
        return 0
    start = required_date - timedelta(days=220)
    existing = read_snapshots(path, as_of=retrieved_at, required_date=required_date,
                              start_date=start.isoformat(), source='baostock')
    settled = _settled_codes(attempted)
    for index, code in enumerate(ordered):
        if code in settled:
            continue
        if not history_deep_enough(existing.get(code)):
            return index
    return len(ordered)


def warm_bulk_cache(path, codes, required_date, retrieved_at, *,
                    bootstrap_sessions=0, minimum_coverage=0.80,
                    fetch_days=fetch_baostock_market_days,
                    fetch_codes=None, batch_size=0, batch_offset=0,
                    attempted=None):
    """Build or increment the BaoStock full-market immutable cache.

    冷启动按批推进：batch_size 只处理排好序代码表里的一段，batch_offset 是该段
    起点；每批单独落盘，progress 记录已完成/总数、剩余数量和本批交易日窗口，
    下一批据此续跑。批内已到 60 日深度的代码会被跳过，重复跑不会重复写快照。
    batch_size=0 表示不分批（旧行为）。

    fetch_codes 是逐票通道（成本随代码数线性增长）。冷启动批一旦启用分批就改用
    它：bulk 通道的成本只跟天数有关、跟批大小无关，分批压不住单批耗时（见
    COLD_START_BATCH_CODES 的推算）。没提供 fetch_codes 时保持 bulk 旧行为。

    attempted 是累计失败表（见 _settled_failures）：本批里已经落定的代码直接跳过，
    不会拿去重试，返回的 attempted 由调用方落盘，下一批据此确定起点。
    """
    from core.trading_calendar import last_trading_day_readonly, trading_days
    from core.v5_kline_cache import append_snapshots, read_snapshots
    codes = sorted(set(str(code).zfill(6) for code in codes))
    if (not codes or not isinstance(required_date, date) or
            not isinstance(retrieved_at, datetime) or retrieved_at.tzinfo is not None or
            not 0 < minimum_coverage <= 1):
        raise ValueError('批量日线预热参数无效')
    if (isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 0 or
            isinstance(batch_offset, bool) or not isinstance(batch_offset, int) or
            batch_offset < 0):
        raise ValueError('批量日线预热分批参数无效')
    transport = 'none'
    start = required_date - timedelta(days=220)
    sessions = trading_days(start, required_date)
    if not sessions or required_date.isoformat() not in sessions:
        raise RuntimeError('交易日历不能覆盖日线预热区间')

    existing = read_snapshots(
        path, as_of=retrieved_at, required_date=required_date,
        start_date=start.isoformat(), source='baostock')
    existing_ready = sum(factor_history_ready(frame, 'baostock')
                         for frame in existing.values())
    existing_deep = sum(history_deep_enough(frame) for frame in existing.values())
    target = max(1, math.ceil(len(codes) * minimum_coverage))
    batches_total = (max(1, math.ceil(len(codes) / batch_size)) if batch_size else 1)
    batch_index = min(batch_offset // batch_size, batches_total - 1) if batch_size else 0
    # 分批续跑时只有「全部代码都到 60 日深度」才算没有工作可做：80% 覆盖阈值是
    # 单次整批的成功线，拿它做早退会让最后 20% 的代码永远轮不到，续跑会卡在
    # 80% 不动，回执也只能一直写 success=false + partial。
    settled_existing = (len(_settled_codes(attempted) & set(codes))
                        if batch_size else 0)
    done_existing = _settled_count(codes, existing, attempted)
    ready_existing = _ready_count(codes, existing, attempted)
    if batch_size:
        covered = done_existing >= len(codes) and ready_existing >= target
    else:
        covered = ready_existing >= target and done_existing >= target
    if covered:
        selection = {'size': batch_size, 'offset': batch_offset,
                     'index': batch_index, 'total': batches_total, 'window': {}}
        ready_total = ready_existing
        done_total = done_existing
        return {'status': 'already_ready', 'required_date': required_date.isoformat(),
                'codes': len(codes), 'batch_codes': 0,
                'ready': sum(factor_history_ready(existing.get(code), 'baostock')
                             for code in codes),
                'deep': sum(history_deep_enough(existing.get(code)) for code in codes),
                'settled': settled_existing,
                # 早退也必须把失败表原样交接给下一轮：settled 集合只存在这张表里，
                # 这里返回空表，下一轮就读回零条记录、落定的票集体复活，offset
                # 退回 148 原地打转（2026-12-06 实测 settled 86 -> 0）。
                'settled_codes': sorted(_settled_codes(attempted) & set(codes)),
                'failed_codes': _sticky_failures(attempted, required_date),
                'coverage': ready_total / len(codes),
                'deep_coverage': done_total / len(codes),
                'min_sessions': MIN_HISTORY_SESSIONS,
                'sessions_fetched': 0, 'written': 0, 'bars': 0,
                'cold_start': False, 'fetch_start': None, 'day_counts': {},
                'progress': _batch_progress(len(codes), done_total,
                                            required_date=required_date, batch=selection,
                                            settled=settled_existing)}

    bases = {}
    cold_start = False
    if bootstrap_sessions:
        if bootstrap_sessions < MIN_HISTORY_SESSIONS:
            logger.warning('引导窗口 %d 小于要求的 %d 个交易日，按 %d 执行',
                           bootstrap_sessions, MIN_HISTORY_SESSIONS,
                           MIN_HISTORY_SESSIONS)
            bootstrap_sessions = MIN_HISTORY_SESSIONS
        cold_start = True
        fetch_dates = [date.fromisoformat(value)
                       for value in sessions[-bootstrap_sessions:]]
    else:
        previous = last_trading_day_readonly(required_date - timedelta(days=1))
        if previous is None:
            raise RuntimeError('无法确定上一完整交易日')
        bases = read_snapshots(
            path, as_of=retrieved_at, required_date=previous,
            start_date=start.isoformat(), source='baostock')
        base_ready = sum(len(frame) >= 29 for frame in bases.values())
        deep_ready = sum(history_deep_enough(frame) for frame in bases.values())
        reference_ready = sum(factor_history_ready(frame, 'baostock')
                              for frame in bases.values())
        if base_ready < target or deep_ready < target or reference_ready < target:
            # 冷启动或历史修复：库为空、基线不足、旧快照丢弃了除权参考价，或
            # 历史深度不够 60 个交易日。直接把整段真实历史重新下载一遍；只补
            # 一天补不出 20 日均额窗口，也绝不能拿前一根原始收盘价冒充 preclose。
            logger.warning(
                '日线基线不足，按 %d 个交易日重新引导: 基线 %d/%d、深度 %d、参考价 %d',
                MIN_HISTORY_SESSIONS, base_ready, len(codes), deep_ready,
                reference_ready)
            bases = {}
            cold_start = True
            fetch_dates = [date.fromisoformat(value)
                           for value in sessions[-MIN_HISTORY_SESSIONS:]]
        else:
            fetch_dates = [required_date]

    # 冷启动批只用逐票通道：单批 300 只 ≈ 402 秒，成本随批大小线性下降；
    # bulk 通道固定 ≈ 100.9 秒/日 × 60 天，分批压不进 900 秒超时。
    transport = 'bulk'
    if cold_start and batch_size and fetch_codes is not None:
        transport = 'per-code'

    window = {'start': fetch_dates[0].isoformat() if fetch_dates else None,
              'end': fetch_dates[-1].isoformat() if fetch_dates else None}
    selection = {'size': batch_size, 'offset': batch_offset, 'index': batch_index,
                 'total': batches_total, 'window': window}
    # 本批范围：只有冷启动才分批。冷启动时只取这一段并跳过已经到 60 日深度的
    # 代码，保证「同一批重跑」是幂等的、不会撞 append_snapshots 的采集时间冲突。
    #
    # 日常增量不能分批：一天的数据 bulk 通道一次就能取全（成本只跟天数有关），
    # 这里要是也按 batch_size 切片，每跑一次只补 300 只票的一天，remaining 永远
    # 归不了零、回执永远 success=false，阶段 0.1 的「连续 5 个交易日 success=true」
    # 就永远不可能达成。
    if batch_size and cold_start:
        if batch_offset > len(codes):
            raise ValueError('批量日线分批起点越界')
        batch_codes = codes[batch_offset:batch_offset + batch_size]
        settled_codes = _settled_codes(attempted)
        pending = [code for code in batch_codes
                   if code not in settled_codes
                   and not history_deep_enough(existing.get(code))]
    else:
        batch_codes = codes
        # 增量也跳过本日已到 60 日深度的代码：同一天重跑时整天早就写进库里了，
        # 这里该退化成 already_ready，而不是再花 100 秒把同一份数据重取一遍。
        pending = [code for code in batch_codes
                   if not history_deep_enough(existing.get(code))]

    def snapshot_counts(failures=None):
        after = read_snapshots(path, as_of=retrieved_at, required_date=required_date,
                               start_date=start.isoformat(), source='baostock')
        ready_total = _ready_count(codes, after, failures)
        # done 把「已判定再试也没用」也算进去：那 105 只有效 K 线不足 60 根的票
        # 永远到不了 60 根，只按深度算 remaining 会永远剩下四千多只。
        done_total = _settled_count(codes, after, failures)
        settled_total = len(_settled_codes(failures) & set(codes))
        return ready_total, done_total, settled_total

    if not pending:
        ready_all, done_codes, settled_total = snapshot_counts(attempted)
        return {'status': 'already_ready', 'required_date': required_date.isoformat(),
                'codes': len(codes), 'batch_codes': 0, 'ready': 0, 'deep': 0,
                'settled': settled_total,
                'settled_codes': sorted(_settled_codes(attempted) & set(codes)),
                'coverage': ready_all / len(codes),
                'deep_coverage': done_codes / len(codes),
                'min_sessions': MIN_HISTORY_SESSIONS,
                'sessions_fetched': 0, 'written': 0, 'bars': 0,
                'cold_start': cold_start,
                'fetch_start': window['start'], 'day_counts': {},
                'failed_codes': _sticky_failures(attempted, required_date),
                'progress': _batch_progress(len(codes), done_codes,
                                            required_date=required_date, batch=selection,
                                            settled=settled_total)}

    fetcher = fetch_codes if transport == 'per-code' else fetch_days
    rows_by_code, day_counts = fetcher(fetch_dates, pending)
    frames = _frames_from_rows(rows_by_code, required_date, bases=bases)
    # 本批没到 60 根的票分两类记账：取到过数据的记实际根数（历史就这么多，再拉
    # 也不会变长）；一根都没返回的只有在本批其它票正常返回时才记成「票本身失效」，
    # 否则整批全空是通道故障，那种情况一票都不能落定 —— 一次 BaoStock 抖动不该把
    # 整个市场判死，也不该让 4000 多只票每批原地重试。
    channel_ok = bool(rows_by_code)
    batch_short = {code: history_depth(frames.get(code)) for code in pending
                   if code in frames and not history_deep_enough(frames[code])}
    batch_empty = [code for code in pending if code not in frames]
    failed_codes = _merge_failures(_sticky_failures(attempted, required_date),
                                   batch_short, required_date,
                                   batch_empty=batch_empty,
                                   channel_ok=channel_ok)
    # 覆盖判据放宽到「成功写入 + 连续失败到阈值」：只算成功写入会让那批永远抓不
    # 到 60 根的票把整批拖成 RuntimeError，冷启动第十天还在第一批原地打转。
    batch_target = max(1, math.ceil(len(pending) * minimum_coverage))
    settle_target = len(_settled_codes(failed_codes) & set(pending))
    if len(frames) + settle_target < batch_target:
        # 失败表要跟着异常带出去：否则整批硬失败时累计的失败次数会随回执丢掉，
        # 下一轮又从零开始数，永远到不了落定阈值 —— 那正是冷启动原地打转的成因。
        error = RuntimeError(
            f'可写日线快照覆盖不足: {len(frames)}/{len(pending)}'
            f'（另有 {len(batch_short)} 只取到不足 60 根的历史，未达落定阈值）')
        error.failed_codes = failed_codes
        raise error
    if frames:
        append_snapshots(path, frames, source='baostock',
                         retrieved_at=retrieved_at, required_date=required_date)
    ready = sum(factor_history_ready(frame, 'baostock')
                for frame in frames.values())
    deep = sum(history_deep_enough(frame) for frame in frames.values())
    ready_all, done_codes, settled_total = snapshot_counts(failed_codes)
    return {'status': 'written', 'required_date': required_date.isoformat(),
            'codes': len(codes), 'batch_codes': len(pending),
            'ready': ready, 'deep': deep, 'settled': settled_total,
            'batch_settled': len(_settled_codes(failed_codes) & set(pending)),
            'coverage': ready_all / len(codes),
            'deep_coverage': done_codes / len(codes),
            'min_sessions': MIN_HISTORY_SESSIONS,
            'sessions_fetched': len(fetch_dates), 'written': len(frames),
            'bars': int(sum(len(frame) for frame in frames.values())),
            'cold_start': cold_start,
            'fetch_start': window['start'], 'day_counts': day_counts,
            'failed_codes': failed_codes,
            'settled_codes': sorted(_settled_codes(failed_codes) & set(codes)),
            'progress': _batch_progress(len(codes), done_codes,
                                        required_date=required_date, batch=selection,
                                        settled=settled_total)}


def _atomic_json(path, value):
    """原子写回执：半截 JSON 会让守护进程误判预热状态。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _load_receipt(path):
    """读上一份回执（整份）。读不到或格式坏了都当成空回执，不抛。"""
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _receipt_history(previous, required_date, *, success, keep_days=RECEIPT_HISTORY_KEEP_DAYS):
    """把本次结果并进「按交易日」的成功历史。

    回执本身每天被整份覆盖，只留最后一次的状态；验收条件却是「连续 5 个交易日
    success=true」。所以成功与否必须按日期累积下来，否则计数永远只能看到今天。
    传进来的是上一份完整回执（不是它的 history 字段）：旧回执没有 history 时，
    用它自己的 date/success 起头，升级当天也不会把历史清零。
    """
    today = date.fromisoformat(required_date)
    carried = (previous or {}).get('history')
    if not isinstance(carried, dict):
        carried = {}
        legacy_day = (previous or {}).get('date')
        if isinstance(legacy_day, str) and 'success' in (previous or {}):
            carried = {legacy_day: bool(previous.get('success'))}
    history = {}
    for day_text, ok in carried.items():
        try:
            day = date.fromisoformat(str(day_text))
        except ValueError:
            continue
        if abs((today - day).days) > keep_days:
            continue
        history[day.isoformat()] = bool(ok)
    history[today.isoformat()] = bool(success)
    return {key: history[key] for key in sorted(history)}


def _success_streak(history, required_date, *, trading_day_fn=None):
    """从 required_date 往前数连续 success=true 的交易日数（含当天）。

    非交易日直接跳过、不计数也不中断——「连续 5 个交易日」里的连续是交易日意义上的连续。
    日历不可用时立刻停手，已数的部分照实返回，绝不猜。
    """
    if trading_day_fn is None:
        from core.trading_calendar import is_trading_day_readonly as trading_day_fn
    day = date.fromisoformat(required_date)
    streak = 0
    for _ in range(30):
        try:
            flag = trading_day_fn(day)
        except Exception as exc:
            logger.warning('交易日历不可用，连续成功天数按已数的 %d 天记: %s', streak, exc)
            break
        if flag is None:
            break
        if flag:
            if not history.get(day.isoformat()):
                break
            streak += 1
        day -= timedelta(days=1)
    return streak


def _next_attempts(path, required_date):
    """沿用同一交易日的尝试次数，让守护进程的重试上限继续生效。"""
    value = _load_receipt(path)
    if not value or value.get('date') != required_date:
        return 1
    attempts = value.get('attempts')
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        return 1
    return attempts + 1


def _load_attempted(path, required_date):
    """读上一次回执里的失败表，让「连续失败到阈值」跨批次累计。

    没有这张表，冷启动每批都从零开始数，那 105 只历史不足的票永远到不了
    FAILED_ATTEMPTS_TO_SETTLE，next_batch_offset 就会一直停在同一处。
    """
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict) or value.get('date') != required_date:
        return {}
    return _sticky_failures(value.get('failed_codes'),
                             date.fromisoformat(required_date))


def write_receipt(path, *, success, required_date, codes, bars, started_at,
                  finished_at, sources, errors, status='unknown', attempts=1,
                  payload=None):
    """写预热回执。成功、失败、dry-run 都必须落盘，禁止静默退出。"""
    value = {
        'version': 1,
        'success': bool(success),
        'date': required_date,
        'codes': int(codes),
        'bars': int(bars),
        'started_at': started_at,
        'finished_at': finished_at,
        'finished_at_beijing': finished_at,
        'attempts': int(attempts),
        'sources': list(sources),
        'errors': [str(item) for item in errors],
        'status': status,
        'min_sessions': MIN_HISTORY_SESSIONS,
    }
    value['history'] = _receipt_history(_load_receipt(path), str(required_date),
                                        success=value['success'])
    value['success_streak'] = _success_streak(value['history'], str(required_date))
    if payload:
        value.update(payload)
    _atomic_json(path, value)
    return value


def _resolve_codes(args, engine, now):
    """按「小样本 → 当日快照 → 本地名册缓存 → 实时名册」的顺序解析代码表。

    返回 (codes, source)，source 会写进回执的 codes_source，这样「用了哪一级」
    在事后可查 —— 过期名册与当日快照绝不能被混为一谈。

    2026-12-06 修：原来 read_universe 返回 None 就直接走 akshare 实时名册，
    akshare 一抖动整个预热就以「当前股票池为空或证券重复」失败（凌晨实测）。
    而 DataEngine._get_all_codes() 早就有完整降级链，只是它在
    V5_SCHEDULER_RUN_ID 存在时会刻意跳过 legacy 缓存 —— 守护进程正是这么跑的，
    所以这里不复用 _get_all_codes()，而是自己按同一思路降级，并允许读过期缓存。
    """
    if args.codes:
        return sorted({str(code).strip().zfill(6)
                       for code in args.codes.split(',') if str(code).strip()}), 'explicit'
    if args.dry_run:
        # dry-run 的默认小样本也要服从 --codes-limit，否则验收命令会被放大成 5 只。
        return list(DRY_RUN_DEFAULT_CODES[:max(0, args.codes_limit)]
                    if args.codes_limit else DRY_RUN_DEFAULT_CODES), 'dry_run_defaults'
    codes, source = [], ''
    from core.v5_universe_cache import read_universe
    try:
        universe = read_universe(args.universe_db, as_of=now,
                                 max_age_seconds=24 * 60 * 60)
    except Exception as exc:
        logger.warning('股票池快照不可读，降级到本地名册缓存: %s', str(exc)[:100])
        universe = None
    if universe:
        codes, source = sorted(universe['codes']), 'universe_snapshot'
    if not codes:
        cached = engine._read_codes_cache() if engine is not None else None
        if cached:
            codes, source = list(cached), 'codes_cache_today'
    if not codes:
        stale = (engine._read_codes_cache(ignore_expiry=True)
                 if engine is not None else None)
        if stale:
            logger.warning('使用过期的 A 股名册缓存（%d 只）做日线预热', len(stale))
            codes, source = list(stale), 'codes_cache_stale'
    if not codes:
        try:
            codes, source = fetch_current_codes(engine), 'akshare_roster'
        except Exception as exc:
            raise RuntimeError(
                '日线预热股票池为空：当日快照、本地名册缓存、实时名册均不可用'
                f'（实时名册: {type(exc).__name__}: {exc}）') from exc
    codes = sorted({str(code).zfill(6) for code in codes})
    if args.codes_limit:
        codes = codes[:args.codes_limit]
    return codes, source


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'v5_kline_factor_cache.db'))
    parser.add_argument('--universe-db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'universe_v5.db'))
    parser.add_argument('--bootstrap-sessions', type=int, default=0)
    parser.add_argument('--bootstrap-transport', choices=('bulk', 'per-code'),
                        default='bulk')
    parser.add_argument('--workers', type=int, default=1,
                        help='BaoStock 并发进程数；默认单进程，并发会撞登录态')
    parser.add_argument('--batch-size', type=int, default=COLD_START_BATCH_CODES,
                        help='冷启动单批代码数；0 表示不分批一次跑完')
    parser.add_argument('--no-resume', action='store_true',
                        help='忽略缓存里已完成的代码，从第一批重新开始')
    parser.add_argument('--required-date')
    parser.add_argument('--receipt', default=str(RUN_STATE_RECEIPT),
                        help='预热回执路径；dry-run 自动改写为 .dryrun.json')
    parser.add_argument('--codes', help='逗号分隔代码，仅用于小样本验证')
    parser.add_argument('--codes-limit', type=int, default=0)
    parser.add_argument('--dry-run', action='store_true',
                        help='小样本验证：临时库 + 独立回执，不碰生产数据')
    args = parser.parse_args(argv)
    from core.data_engine import DataEngine, close_thread_conns
    from core.trading_calendar import (beijing_now, is_trading_day_readonly,
                                       last_trading_day_readonly)
    now = beijing_now().replace(tzinfo=None)
    started_at = now.isoformat()
    receipt_path = Path(args.receipt)
    db_path = Path(args.db)
    if args.dry_run:
        receipt_path = receipt_path.with_name(DRY_RUN_RECEIPT_NAME)
        db_path = (Path(tempfile.gettempdir()) /
                   f'v5_kline_dryrun_{os.getpid()}.db')
    required = None
    codes = []
    codes_source = ''
    errors = []
    attempted = {}
    payload = {}
    bars = 0
    status = 'failed'
    success = False
    try:
        if time(14, 45) <= now.time() < time(15):
            raise RuntimeError('14:45至15:00不执行日线预热')
        engine = None if args.dry_run else DataEngine(initialize_legacy=False)
        if args.required_date:
            required = date.fromisoformat(args.required_date)
        elif args.dry_run:
            required = last_trading_day_readonly(now.date())
        else:
            required = engine._required_kline_date(now.date().isoformat())
        if required is None or is_trading_day_readonly(required) is not True:
            raise RuntimeError('最近完整交易日未知')
        if required == now.date() and now.time() < time(15):
            raise RuntimeError('不能盘中采集未完成日线')
        # 发布延迟：15:30 盘后链路拿不到当天的 baostock 日线，退到上一交易日；
        # 19:00 之后跑仍按当天算（见 PUBLISH_READY_TIME）。
        calendar_required = required
        required, publish_lag = _published_day(required, now)
        if publish_lag:
            logger.warning(_fallback_note(required, calendar_required))
        codes, codes_source = _resolve_codes(args, engine, now)
        if not codes:
            raise RuntimeError('日线预热股票池为空')
        fetch_days = fetch_baostock_market_days
        # 逐票通道：冷启动分批时只按批拉本批代码，单批成本随批大小线性下降，
        # 才能把一批压进 900 秒超时之内（bulk 通道与批大小无关）。
        fetch_codes = lambda days, wanted: fetch_baostock_code_history(
            days, wanted, workers=args.workers)
        bootstrap = args.bootstrap_sessions
        if args.dry_run:
            # 全市场接口一次就是 5000 多只；小样本只能走逐票接口
            workers = max(1, min(args.workers, len(codes)))
            fetch_days = lambda days, wanted: fetch_baostock_code_history(
                days, wanted, workers=workers)
            fetch_codes = fetch_days
            bootstrap = max(bootstrap, MIN_HISTORY_SESSIONS)
        elif args.bootstrap_sessions and args.bootstrap_transport == 'per-code':
            fetch_days = lambda days, wanted: fetch_baostock_code_history(
                days, wanted, workers=args.workers)
        batch_size = args.batch_size
        if batch_size < 0:
            raise ValueError('冷启动批大小无效')
        batch_offset = 0
        attempted = {}
        if batch_size and not args.no_resume and not args.dry_run:
            # 断点续跑：排好序代码表里第一只既没到 60 日深度、也还没落定的代码
            # 就是本批起点。已经达标的代码不会重复写快照，所以同一批重跑、跨批
            # 续跑都是幂等的。
            attempted = _load_attempted(receipt_path, required.isoformat())
            batch_offset = next_batch_offset(db_path, codes, required, now,
                                             attempted=attempted)
        if batch_size and batch_offset >= len(codes):
            batch_offset = 0
        result = warm_bulk_cache(
            db_path, codes, required, now,
            bootstrap_sessions=bootstrap, fetch_days=fetch_days,
            fetch_codes=fetch_codes,
            batch_size=batch_size, batch_offset=batch_offset, attempted=attempted)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
        bars = int(result.get('bars') or 0)
        ready_coverage = float(result.get('coverage') or 0.0)
        deep_coverage = float(result.get('deep_coverage') or 0.0)
        progress = dict(result.get('progress') or {})
        done_codes = int(progress.get('done_codes') or 0)
        remaining = int(progress.get('remaining_codes') or 0)
        # 回执 success 只在「全部代码都拿到 >=60 个交易日深度」时为真。
        # 冷启动分批续跑时哪怕本批 100% 成功，只要还有 remaining 就只能写
        # success=false + status=partial，绝不允许把部分完成写成成功。
        success = bool(remaining == 0 and ready_coverage >= 0.80
                       and deep_coverage >= 0.80)
        status = result.get('status', 'written')
        # 失败表要原样交接给下一轮：本批没选中、早退分支没带上的落定票，靠
        # result['settled_codes'] 与上一轮 attempted 一起合回来，任何一条都不许丢。
        ledger = _prune_settled(_carry_failures(
            _sticky_failures(attempted, required),
            result.get('failed_codes') or {}), required)
        settled_total = len(_settled_codes(ledger) & set(codes))
        if remaining:
            status = 'partial'
            errors.append(
                f'冷启动未完成: 已完成 {done_codes}/{result["codes"]} 只'
                f'（其中 {settled_total} 只历史不足已落定、不再重试），'
                f'剩余 {remaining} 只既没到 {MIN_HISTORY_SESSIONS} 个交易日深度也未落定，'
                f'下一批从第 {int(progress.get("batch_offset") or 0) + int(progress.get("batch_size") or 0)} '
                '只续跑')
        elif deep_coverage < 0.80:
            errors.append(
                f"历史深度不足: {result.get('deep', 0)}/{result['codes']} 只达到 "
                f'{MIN_HISTORY_SESSIONS} 个交易日')
        if not remaining and ready_coverage < 0.80:
            errors.append(
                f"成交额覆盖不足: {result['ready']}/{result['codes']} 只")
        payload = {'coverage': ready_coverage,
                   'ready_coverage': ready_coverage,
                   'deep_coverage': deep_coverage,
                   'ready': result.get('ready'), 'deep': result.get('deep'),
                   'settled': settled_total,
                   'batch_settled': int(result.get('batch_settled') or 0),
                   'failed_codes': ledger,
                   'settled_codes': sorted(_settled_codes(ledger) & set(codes)),
                   'sessions_fetched': result.get('sessions_fetched'),
                   'cold_start': result.get('cold_start'),
                   'fetch_start': result.get('fetch_start'),
                   'day_counts': result.get('day_counts'),
                   'progress': progress,
                   'partial': bool(remaining),
                   'batch_size': int(args.batch_size),
                   'batch_offset': int(batch_offset),
                   'db': str(db_path), 'dry_run': bool(args.dry_run),
                   'codes_source': codes_source,
                   'calendar_date': (calendar_required.isoformat()
                                     if calendar_required else None),
                   'publish_lag': publish_lag,
                   'note': _fallback_note(required, calendar_required)}
    except Exception as exc:
        errors.append(f'{type(exc).__name__}: {exc}')
        logger.error('日线预热失败: %s', exc)
        status, success = 'failed', False
        # 整批硬失败时也要把累计失败表落盘，否则下一轮从零开始数，永远追不上
        # FAILED_ATTEMPTS_TO_SETTLE，冷启动会一直卡在同一批代码上。
        # 硬失败也要交接失败表：只看 exc 带没带 failed_codes 不够——通道整段崩掉时
        # 异常里根本没有这张表，上一轮的落定记录会跟着回执一起消失。
        broken = getattr(exc, 'failed_codes', None)
        day = required or now.date()
        carried = _prune_settled(
            _carry_failures(_sticky_failures(attempted, day),
                            broken if isinstance(broken, dict) else {}), day)
        if carried:
            payload['failed_codes'] = carried
            payload['settled'] = len(_settled_codes(carried) & set(codes))
            payload['settled_codes'] = sorted(_settled_codes(carried) & set(codes))
    finally:
        close_thread_conns()
        finished = beijing_now().replace(tzinfo=None)
        day_text = (required.isoformat() if required
                    else now.date().isoformat())
        receipt = write_receipt(
            receipt_path, success=success, required_date=day_text,
            codes=len(codes), bars=bars, started_at=started_at,
            finished_at=finished.isoformat(), sources=['baostock'],
            errors=errors, status=status,
            attempts=_next_attempts(receipt_path, day_text), payload=payload)
        print(json.dumps({'event': 'v5_kline_prewarm_receipt',
                          'path': str(receipt_path),
                          'success': receipt['success'],
                          'status': receipt['status'],
                          'bars': receipt['bars'],
                          'errors': receipt['errors']},
                         ensure_ascii=False, sort_keys=True), flush=True)
        if args.dry_run:
            # dry-run 的临时库是本次程序的中间产物，不留在磁盘上
            try:
                db_path.unlink()
            except OSError:
                # Windows 上刚关掉的连接仍可能短暂占着句柄（PermissionError），
                # 只捕 FileNotFoundError 会用它覆盖掉真正的异常。
                pass
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
