# -*- coding: utf-8 -*-
"""短线卖出参数的**唯一来源** —— 规划文档 5.5.3 / 5.5.4 执行卡的代码化（2026-12-05）。

为什么要有这个模块
------------------
在本次收口之前，全工程对"短线怎么卖"有三套互相矛盾的说法：

  · config.yml:157-160 的 short_term.sell：take_profit 0.02 / stop_loss -0.02 /
    time_stop_days 3（外加 stop_mode / atr_mult 两个回测开关）；
  · reports/market_briefing.py:481 写死的脚注文本："T+1 开盘 +2% 止盈 / -2% 止损 /
    T+3 时间止损"；
  · 回测侧 core/backtest_engine.py、core/scoring_model.py 各自的 .get(..., 0.02) 兜底。

而 5.5.3 的实测结论恰好相反：**常规止盈/止损在组合层面是负贡献**（-5% 止损把年化从
+26.4% 打到 +15.5%、最大回撤反而从 -8.8% 扩大到 -27.5%），唯一值得保留的是"收盘 -9%
灾难止损"（防退市、防连续跌停），而"固定持有期到点卖"在组合层面既收益最高、回撤最小。

所以本模块把 5.5 的口径收成常量 + 四个函数，作为**唯一来源**；from_config 是兼容层，
保证即使 config.yml 还是旧的 ±2% / T+3，调用方也拿不到 -2%（只会拿到新口径 + 一条 warning）。

口径约定
--------
· 止损/止盈一律用**小数**表达（-0.09 即 -9%），与 config.yml 及 core/backtest_engine.py 一致。
· take_profit / stop_loss 为 None 表示**明确不设**，不是"未配置"、更不是"用默认值"。
· -9% 灾难止损是**收盘价**触发、**次日开盘**执行——盘中触发会在最低点卖出（5.5.4 注意第 2 条）。
· 本模块不引用成交成本：成本常数的唯一来源是 core/costs.py，本文案不写任何成本数字。

对外接口
--------
  HOLD_DAYS / EXIT_MODE / CATASTROPHE_STOP / TAKE_PROFIT / STOP_LOSS  —— 权威常量
  plan(entry_price=None, **kw) -> dict    单只票执行卡
  describe() -> str                       简报渲染用中文说明（替代 market_briefing.py:481 的写死文本）
  describe_lines() -> list                同上，按行返回，便于简报逐行 append
  from_config(cfg) -> dict                配置兼容层（旧口径不回流）
"""

import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# 5.5 定稿参数：本模块是全工程唯一来源
#   改动这里等于改动全系统的卖出口径，必须同步 docs/核心选股能力升级规划_20261205.md §5.5
# ──────────────────────────────────────────────────────────────
HOLD_DAYS = 4                 # 固定持有 4 个交易日，第 4 日收盘卖出（5.5.2）
EXIT_MODE = 'close_on_day_n'  # 退出方式：第 N 个交易日收盘价卖出
CATASTROPHE_STOP = -0.09      # 收盘价较成本跌破 9%，次日开盘卖（5.5.3 唯一保留的止损）
TAKE_PROFIT: Optional[float] = None   # 明确不设（5.5.3：止盈在组合层面不占优，且会砍掉赢家）
STOP_LOSS: Optional[float] = None     # 明确不设常规止损（5.5.3：止损是把波动兑现成亏损）

# 旧口径签名（config.yml:157-160 的现状）——**仅用于识别**并覆盖，任何情况下都不会被返回。
# 单独列出来是为了让 from_config 能明确说出"你这份是旧口径"，而不是含糊地 warning。
_LEGACY_SIGNATURE = {'take_profit': 0.02, 'stop_loss': -0.02, 'time_stop_days': 3}

# 用于识别"调用方直接传进来的是 sell 段本身"（而不是完整 config）
_SELL_KEYS = ('take_profit', 'stop_loss', 'time_stop_days', 'hold_days',
              'catastrophe_stop', 'exit_mode')

_EPS = 1e-9
_WEEKDAY_CN = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')

# warning 去重缓存：长驻进程（v5 调度守护）每个交易日都会渲染简报，
# 同一份配置冲突没必要天天刷屏。键里带冲突内容，配置真的变了会重新告警。
# 做法与 core/costs.py 的 _WARNED 一致。
_WARNED: set = set()


# ──────────────────────────────────────────────────────────────
# 小工具：类型归一 / 文本格式（不对外承诺）
# ──────────────────────────────────────────────────────────────
def _as_float(value: Any) -> Optional[float]:
    """转 float；bool / 非数值 / NaN / inf 一律返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _as_positive_int(value: Any) -> Optional[int]:
    """转正整数；0 / 负数 / 非整 / 非数值一律返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value == int(value) and value > 0:
            return int(value)
        return None
    if isinstance(value, str) and value.strip().isdigit():
        num = int(value.strip())
        return num if num > 0 else None
    return None


def _pct_text(value: float) -> str:
    """小数 → 百分比文本：-0.09 → '-9%'，0.125 → '12.5%'（正数不带 '+'）。"""
    return f"{value * 100:.4g}%"


def _as_date(value: Any) -> Optional[date]:
    """date / datetime / 'YYYY-MM-DD'（可带时间）→ date；无法解析返回 None。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _add_trading_days(start: date, days: int) -> date:
    """按"跳过周末"估算 +days 个交易日。

    这里**故意不**接 core.trading_calendar：本函数只服务于给人看的 exit_date_hint，
    接日历会在缓存缺失时让 plan() 抛异常（一个纯计算函数不该依赖数据文件）。
    节假日会顺延，hint 文本里已注明"遇节假日按交易日历顺延"。
    """
    cur, added = start, 0
    while added < days:
        cur += timedelta(days=1)
        if cur.weekday() < 5:      # 0=周一 … 4=周五
            added += 1
    return cur


def _warn_once(key: tuple, message: str) -> None:
    """同一条（配置冲突）只 warning 一次。"""
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(message)


def _reset_warn_cache() -> None:
    """清空 warning 去重缓存——仅测试使用，生产代码不需要调用。"""
    _WARNED.clear()


def _find_sell_section(cfg: Any):
    """定位 sell 段，返回 (sell_dict, 来源描述)。

    依次尝试：
      1. 完整 config：cfg['short_term']['sell']（config.yml 的真实结构）
      2. 已是 short_term 段：cfg['sell']（strategies/*.py 里的 self.config 就是这一层）
      3. 直接传入 sell 段本身（含任一已知 sell 键）
      4. 都没有 → ({}, '未找到 sell 段')
    """
    if not isinstance(cfg, dict):
        return {}, '未提供配置'
    short = cfg.get('short_term')
    if isinstance(short, dict) and isinstance(short.get('sell'), dict):
        return short['sell'], "config['short_term']['sell']"
    if isinstance(cfg.get('sell'), dict):
        return cfg['sell'], "config['sell']"
    if any(key in cfg for key in _SELL_KEYS):
        return cfg, '已直接传入 sell 段'
    return {}, '未找到 sell 段'


def _rationale() -> str:
    """参数依据（代码里写死的是**结论**，不是"默认值"，所以直接给出来源）。"""
    return (
        "持有 4 个交易日到点卖：5.5.2 里 3/4/5 日的年化差异（+54%~+70%）与 t 值差异"
        "（+3.1~+3.5）在统计上不显著，选 4 日是因为 2026 年只有这一档仍是 +18%"
        "（3 日 +6%、5 日 +1%）——信号衰减期要选最近一年仍然有效的那一档。"
        "不设常规止损：5.5.3 组合层面 -5% 止损把年化从 +26.4% 打到 +15.5%、最大回撤反而"
        "从 -8.8% 扩大到 -27.5%，止损不是风控，是把波动兑现成亏损。"
        "不设止盈：止盈同样在组合层面不占优，且会把赢家砍在起点上。"
        "只留 -9% 灾难止损：收盘价触发、次日开盘执行，实测与完全不设几乎无差异"
        "（+60.7% vs +61.5%），保留它纯粹为防退市 / 连续跌停这类个股黑天鹅，不是为了控回撤。"
    )


# ──────────────────────────────────────────────────────────────
# 公开接口
# ──────────────────────────────────────────────────────────────
def plan(entry_price: Optional[float] = None, **kw) -> dict:
    """返回单只票的执行卡（5.5.4 那张卡的程序版本）。

    参数
    ----
    entry_price : 买入价，用于算 -9% 灾难止损的触发价；缺省/非法时
                  catastrophe_stop_price 为 None，其余字段照常返回。
    **kw        : 仅接受下列覆盖项（其余参数一律忽略并 warning）：
                    hold_days        持有交易日数（默认 HOLD_DAYS=4）
                    catastrophe_stop 灾难止损小数（默认 -0.09；必须为负）
                    exit_mode        退出方式（默认 'close_on_day_n'）
                    entry_date       买入日 date/datetime/'YYYY-MM-DD'（默认今天，仅影响 hint）
                  take_profit / stop_loss 会被显式忽略：5.5.3 已证伪常规止盈止损，
                  留着这个口子等于让 ±2% 从后门回流。

    返回
    ----
    dict：
        hold_days               int    持有交易日数
        exit_mode               str    'close_on_day_n'
        catastrophe_stop        float  -0.09（小数）
        take_profit             None   明确不设
        stop_loss               None   明确不设
        exit_date_hint          str    中文提示（含估算日期）
        rationale               str    参数依据
        catastrophe_stop_price  float|None  触发价 = 买入价 × (1 - 0.09)，保留 4 位小数
    """
    ignored: List[str] = []

    # 显式覆盖（回测/实验用）；非法值一律回落到 5.5 定值，不抛异常
    hold_days = _as_positive_int(kw.pop('hold_days', None)) or HOLD_DAYS
    catastrophe_stop = _as_float(kw.pop('catastrophe_stop', None))
    if catastrophe_stop is None or catastrophe_stop >= 0:
        catastrophe_stop = CATASTROPHE_STOP
    exit_mode = kw.pop('exit_mode', None) or EXIT_MODE
    entry_date = kw.pop('entry_date', None)

    # 旧口径后门：收下但不采纳
    for legacy_key in ('take_profit', 'stop_loss'):
        value = kw.pop(legacy_key, None)
        if value is not None:
            ignored.append(f"{legacy_key}={value}")
    if ignored:
        message = ("plan() 收到 " + "、".join(ignored)
                   + "：5.5.3 明确不设止盈与常规止损，已忽略（只保留 -9% 灾难止损）")
        _warn_once(('plan', tuple(ignored)), message)

    if kw:
        # 未知参数不静默丢弃，但也不影响返回值（避免调用方以为生效了）
        message = f"plan() 忽略未知参数：{sorted(kw)}"
        _warn_once(('plan-unknown', tuple(sorted(kw))), message)

    base = _as_date(entry_date) or date.today()
    exit_day = _add_trading_days(base, hold_days)
    exit_date_hint = (
        f"T+{hold_days} 收盘卖出（买入日 {base.isoformat()} 起算，"
        f"自然日估算 {exit_day.isoformat()} {_WEEKDAY_CN[exit_day.weekday()]}；"
        f"遇节假日按交易日历顺延）"
    )

    price = _as_float(entry_price)
    stop_price = round(price * (1.0 + catastrophe_stop), 4) if price and price > 0 else None

    return {
        'hold_days': hold_days,
        'exit_mode': exit_mode,
        'catastrophe_stop': catastrophe_stop,
        'take_profit': TAKE_PROFIT,
        'stop_loss': STOP_LOSS,
        'exit_date_hint': exit_date_hint,
        'rationale': _rationale(),
        'catastrophe_stop_price': stop_price,
    }


def describe() -> str:
    """简报渲染用中文说明，**替代 reports/market_briefing.py:481 写死的脚注**。

    返回多行文本（每行一条纪律）。文本里不含任何 ±2% 字样——那套口径已被 5.5.3 证伪，
    不允许再从渲染层回流。
    """
    return (
        f"短线卖出纪律：持满 {HOLD_DAYS} 个交易日，第 {HOLD_DAYS} 日收盘卖出（不提前、不延后）\n"
        f"灾难止损仅此一条：收盘价较买入价跌破 {_pct_text(abs(CATASTROPHE_STOP))}，次日开盘卖出\n"
        "不设：止盈、移动止损、MA5 止损、盘中任何动作\n"
        "仓位：3 个位置各占总资金 1/3；有空位才建仓，满位等下一位空出；"
        "空仓不是失败，现金也是仓位"
    )


def describe_lines() -> List[str]:
    """describe() 的按行版本——简报逐行 append 时用，省得调用方自己 split。"""
    return describe().splitlines()


def from_config(cfg: dict) -> dict:
    """从 config.yml 的 sell 段读取参数，并做**旧口径兼容层**。

    接受三种入参：完整 config（读 short_term.sell）、short_term 段（读 sell）、
    或 sell 段本身；None / 空 / 结构不符时静默返回 5.5 定值。

    兼容规则（这是本函数存在的理由）
    --------------------------------
    · take_profit / stop_loss：**任何值都不采纳**（5.5.3 明确不设）。配了就打 warning，
      返回的仍是 None。→ 即使 config.yml 还写着 0.02 / -0.02，调用方也拿不到 -2%。
    · time_stop_days：旧键，不采纳；配了就打 warning，并说明"已按 5.5 覆盖为持 4 日"。
    · hold_days / catastrophe_stop：新口径键，合法时采纳；偏离 5.5 定值额外 warning
      （可以调，但绝不静默漂移）。
    · exit_mode：只有 'close_on_day_n' 被认可（其他模式没有实现），不一致时 warning 并
      保持默认值。

    返回
    ----
    dict：与 plan() 同构（含 catastrophe_stop_price=None），另加
        source                  str        配置来源描述（排障用）
        legacy_config_detected  bool       是否识别到旧口径签名（±2% / T+3）
        warnings                list[str]  本次产生的告警文本（无告警时为 []）
    """
    sell, where = _find_sell_section(cfg)
    warnings: List[str] = []

    # ── 1) 旧口径 / 冲突项：全部不采纳，但要说明白 ──
    conflicts: List[str] = []
    legacy_detected = False

    tp = _as_float(sell.get('take_profit'))
    if tp is not None and abs(tp) > _EPS:
        if abs(tp - _LEGACY_SIGNATURE['take_profit']) <= _EPS:
            legacy_detected = True
        conflicts.append(f"take_profit={tp}（5.5.3 已取消止盈）")

    sl = _as_float(sell.get('stop_loss'))
    if sl is not None and abs(sl) > _EPS:
        if abs(sl - _LEGACY_SIGNATURE['stop_loss']) <= _EPS:
            legacy_detected = True
        conflicts.append(f"stop_loss={sl}（5.5.3 已取消常规止损，只留 -9% 灾难止损）")

    tsd = _as_positive_int(sell.get('time_stop_days'))
    if tsd is not None:
        if tsd == _LEGACY_SIGNATURE['time_stop_days']:
            legacy_detected = True
        conflicts.append(f"time_stop_days={tsd}（改为持有 {HOLD_DAYS} 个交易日到点卖）")

    if conflicts:
        head = ('配置是旧口径（±2% 止盈止损 / T+3 时间止损），已按 5.5 覆盖。'
                if legacy_detected else '配置项与 5.5 新口径冲突，已按 5.5 覆盖。')
        message = (f"{head}来源 {where}：" + "；".join(conflicts)
                   + f" → 实际生效：持 {HOLD_DAYS} 日 / 仅 "
                     f"{_pct_text(abs(CATASTROPHE_STOP))} 灾难止损 / 不设止盈与常规止损")
        warnings.append(message)
        _warn_once(('from_config', where, tuple(conflicts)), message)

    # ── 2) 新口径键：合法则采纳，偏离则告警 ──
    hold_days = _as_positive_int(sell.get('hold_days'))
    if hold_days is None:
        hold_days = HOLD_DAYS
    elif hold_days != HOLD_DAYS:
        message = (f"hold_days={hold_days} 偏离 5.5 定值 {HOLD_DAYS}（已采纳，请确认是有意为之，"
                   f"并同步 docs/核心选股能力升级规划_20261205.md §5.5）")
        warnings.append(message)
        _warn_once(('from_config-hold', hold_days), message)

    catastrophe_stop = _as_float(sell.get('catastrophe_stop'))
    if catastrophe_stop is None:
        catastrophe_stop = CATASTROPHE_STOP
    elif catastrophe_stop >= 0 or abs(catastrophe_stop) < 0.02:
        message = (f"catastrophe_stop={catastrophe_stop} 非法（必须是 -0.02 以下的负小数，"
                   f"如 -0.09），已回落到 {CATASTROPHE_STOP}")
        warnings.append(message)
        _warn_once(('from_config-cat-invalid', catastrophe_stop), message)
        catastrophe_stop = CATASTROPHE_STOP
    elif abs(catastrophe_stop - CATASTROPHE_STOP) > _EPS:
        message = (f"catastrophe_stop={catastrophe_stop} 偏离 5.5 定值 {CATASTROPHE_STOP}"
                   f"（已采纳，请确认是有意为之）")
        warnings.append(message)
        _warn_once(('from_config-cat', catastrophe_stop), message)

    exit_mode = sell.get('exit_mode')
    if isinstance(exit_mode, str) and exit_mode.strip() and exit_mode.strip() != EXIT_MODE:
        message = (f"exit_mode={exit_mode!r} 不受支持（只有 {EXIT_MODE!r} 有实现），"
                   f"已保持 {EXIT_MODE!r}")
        warnings.append(message)
        _warn_once(('from_config-mode', exit_mode), message)

    return {
        'hold_days': hold_days,
        'exit_mode': EXIT_MODE,
        'catastrophe_stop': catastrophe_stop,
        'take_profit': TAKE_PROFIT,
        'stop_loss': STOP_LOSS,
        'exit_date_hint': (f"T+{hold_days} 收盘卖出（次日开盘成交，"
                           f"第 {hold_days} 个交易日收盘离场）"),
        'rationale': _rationale(),
        'catastrophe_stop_price': None,   # 与 plan() 同构；算触发价需要买入价
        'source': where,
        'legacy_config_detected': legacy_detected,
        'warnings': warnings,
    }
