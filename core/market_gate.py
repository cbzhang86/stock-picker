# -*- coding: utf-8 -*-
"""市场宽度闸门（2026-12-07 上线）。

## 是什么

宽度 = **收盘价站上 20 日均线的股票占比**（全池，不用指数）。
它衡量「上涨的股票有多少只」，而不是「指数涨了多少点」——后者被权重股绑架，
前者才是短线选股真正依赖的赚钱效应。

## 为什么（证据 data/run_state/_m59.out / _m60.out / _m62.out）

全样本 686 个交易日、可成交宇宙 2,737,609 行，入场=决策日收盘、持有 5 日、
ATR k=4 止损、扣 0.3115%：

| 闸门 | 年化 | 最大回撤 | Sharpe |
|---|---|---|---|
| 无闸门 | +9.09% | -31.1% | 0.61 |
| breadth > 0.30 | +21.00% | -26.3% | 0.92 |
| **breadth > 0.40** | **+34.52%** | **-12.7%** | **1.49** |
| breadth > 0.45 | +22.54% | -11.7% | 1.03 |
| breadth > 0.55 | +15.06% | -19.1% | 0.79 |

- 0.40 是唯一峰值，且是回撤最小的档之一；
- 半样本：前半 +44.67%（sh 1.62）/ 后半 +25.07%（sh 1.35），两段都强；
  对照 0.35 是 +41.99% -> +12.62%、0.45 是 +34.17% -> +11.93%，**只有 0.40 两段都稳**；
- 安慰剂（随机挑同样多的日子建仓，30 次）：年化均值 +6.69%、p95 +14.99%，
  真实闸门 +14.95% 落在 **93.3 分位** -> 确实在挑时机，不是「少交易所以少亏」；
- 代价：686 天里 382 天开闸（55.7%），约 45% 的交易日空仓。

## 动态只数（用户 2026-12-07 要求「按市场情况最多 3 只」）

宽度越高，排名靠后的名次期望越正，故按宽度放宽只数（实测平均 2.13 只）：

| 宽度 | 只数 |
|---|---|
| >= 0.65 | 3 |
| 0.55 ~ 0.65 | 2 |
| < 0.55 | 1 |

代价：年化 +34.52%（纯 1 只）-> +30.36%（分层），换来强宽度日的分散。

## 设计约束

1. **算不出来就放行**：DB 缺失 / 有效股票数不足 / 任何异常 -> open=True、
   top_n=None，回退调用方既有逻辑。绝不让新模块把整条链路弄崩。
2. **零网络、零配额**：磁盘只读 data/cache/kline_cache.db；另用调用方已有的
   当日行情快照 DataFrame，不额外发起请求。
3. **无前视**：磁盘历史只用 date < as_of 的日线，当日部分只用决策时刻已有的
   14:50 快照价；MA20 用 20 根（回测含当日 / 实盘 = 前 19 根 + 当日快照价），
   历史不足 19 根的票不进分母（不按中性值填充）。
4. **口径与回测一致**：宽度 = 当日价 > 当日 MA20 的占比（_m62.py 的口径）。
   回测用当日收盘；实盘 14:50 用当日快照最新价作为「当日收盘」代理，
   由 compute_breadth_intraday() 合成，与回测的差异只有最后 7 分钟，属已知近似。
5. **回测要快**：回测逐日调用 evaluate()，故 preload() 一次载入、之后全是查表；
   实盘只算最近 25 个交易日（一次查询）。
"""
import logging
import os
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

GATE_DEFAULTS = {
    'enabled': True,
    'breadth_min': 0.40,
    'lookback_days': 20,
    'min_codes': 200,
    'top_n_tiers': [[0.65, 3], [0.55, 2]],
    'fallback_top_n': 1,
}

# 进程级缓存：键 = (db 路径, mtime, 窗口, 最少票数, start, end) -> 宽度 DataFrame
_SERIES_CACHE = {}


def default_db_path() -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'data', 'cache', 'kline_cache.db')


def breadth_series(db_path: str = None, lookback_days: int = 20,
                   min_codes: int = 200, start: str = None, end: str = None):
    """返回 DataFrame，index=交易日(YYYY-MM-DD 字符串)，列 breadth / n_valid。

    breadth = 当日收盘 > 当日 MA(lookback) 的票数 / 窗口与收盘都有效的票数。
    start 给定时区间头部 lookback 个交易日的 MA 不完整，调用方自行保证边界。
    数据不足或异常一律返回空 DataFrame（调用方放行）。
    """
    empty = pd.DataFrame({'breadth': pd.Series(dtype='float64'),
                          'n_valid': pd.Series(dtype='float64'),
                          'n_codes': pd.Series(dtype='float64')})
    path = db_path or default_db_path()
    if not os.path.exists(path):
        logger.warning('宽度闸门：K 线缓存不存在 %s -> 宽度算不出来，闸门放行', path)
        return empty
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    key = (path, round(float(mtime), 3), int(lookback_days), int(min_codes),
           str(start or ''), str(end or ''))
    cached = _SERIES_CACHE.get(key)
    if cached is not None:
        return cached
    where, params = [], []
    if start:
        where.append('date >= ?')
        params.append(str(start))
    if end:
        where.append('date <= ?')
        params.append(str(end))
    sql = 'SELECT date, code, close FROM kline_cache'
    if where:
        sql = sql + ' WHERE ' + ' AND '.join(where)
    try:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            raw = pd.read_sql_query(sql, conn, params=params)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('宽度闸门：读 K 线失败 %s: %s -> 宽度算不出来，闸门放行',
                       type(exc).__name__, str(exc)[:120])
        return empty
    if raw is None or raw.empty:
        return empty
    close = pd.to_numeric(raw['close'], errors='coerce').to_numpy(dtype='float64',
                                                               copy=False)
    keep = np.isfinite(close)
    if not keep.any():
        return empty
    df = pd.DataFrame({'date': raw['date'].to_numpy()[keep].astype(str),
                       'code': raw['code'].to_numpy()[keep].astype(str),
                       'close': close[keep]})
    raw = None
    try:
        wide = df.pivot_table(index='date', columns='code', values='close',
                              aggfunc='last').sort_index()
    except Exception as exc:
        logger.warning('宽度闸门：透视失败 %s: %s -> 宽度算不出来，闸门放行',
                       type(exc).__name__, str(exc)[:120])
        return empty
    df = None
    ma = wide.rolling(int(lookback_days), min_periods=int(lookback_days)).mean()
    valid = wide.notna() & ma.notna()
    n_valid = valid.sum(axis=1).to_numpy(dtype='float64')
    # 2026-12-08 审查（MED 假 0）：compute_breadth 原来把 n_codes 硬编码成 0，
    # 报告里「有效票 5184 / 全池 0 只」自相矛盾。当日有收盘价的票数才是分母侧口径。
    n_codes = wide.notna().sum(axis=1).to_numpy(dtype='float64')
    n_above = ((wide > ma) & valid).sum(axis=1).to_numpy(dtype='float64')
    with np.errstate(invalid='ignore', divide='ignore'):
        ratio = np.where(n_valid >= float(min_codes),
                         n_above / np.maximum(n_valid, 1.0), np.nan)
    index = pd.Index([str(x) for x in wide.index], name='date')
    out = pd.DataFrame({'breadth': ratio, 'n_valid': n_valid,
                        'n_codes': n_codes}, index=index)
    ok = np.isfinite(out['breadth'].to_numpy(dtype='float64', copy=False))
    out = out[ok]
    if len(_SERIES_CACHE) > 8:
        _SERIES_CACHE.clear()
    _SERIES_CACHE[key] = out
    logger.debug('宽度闸门：序列已载入 %d 个交易日', len(out))
    return out


def _recent_dates(as_of_date, need, db_path):
    """取 <= as_of_date 的最近 need 个交易日（倒序 limit）。"""
    if not os.path.exists(db_path):
        return []
    try:
        conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            cur = conn.cursor()
            if as_of_date:
                cur.execute('SELECT DISTINCT date FROM kline_cache WHERE date <= ? '
                            'ORDER BY date DESC LIMIT ?', (str(as_of_date), int(need)))
            else:
                cur.execute('SELECT DISTINCT date FROM kline_cache '
                            'ORDER BY date DESC LIMIT ?', (int(need),))
            return [str(r[0]) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('宽度闸门：取交易日失败 %s: %s -> 宽度算不出来，闸门放行',
                       type(exc).__name__, str(exc)[:120])
        return []


def compute_breadth(as_of_date=None, db_path: str = None, lookback_days: int = 20,
                    min_codes: int = 200):
    """算 as_of_date（含）当日宽度，返回 dict 或 None。

    历史回放/盘后诊断路径：只取最近 lookback+5 个交易日（一次查询）。
    as_of_date 为 None 时取缓存里最新的交易日。
    实盘 14:50 决策不要以 None 调用本函数——当日 K 线桶尚未落库（15:10+ 才写），
    会拿到 T−1；应调用 compute_breadth_intraday() 用当日快照合成当日宽度。
    """
    path = db_path or default_db_path()
    dates = _recent_dates(as_of_date, int(lookback_days) + 5, path)
    if len(dates) < int(lookback_days):
        logger.warning('宽度闸门：可用交易日 %d < %d -> 宽度算不出来，闸门放行', len(dates), lookback_days)
        return None
    series = breadth_series(db_path=path, lookback_days=lookback_days,
                            min_codes=min_codes,
                            start=min(dates), end=max(dates))
    if series is None or series.empty:
        return None
    label = str(series.index[-1])
    return {'breadth': float(series['breadth'].iloc[-1]),
            'n_valid': int(series['n_valid'].iloc[-1]),
            'n_codes': (int(series['n_codes'].iloc[-1])
                        if 'n_codes' in series.columns else 0),
            'date': label,
            'lookback_days': int(lookback_days)}


def compute_breadth_intraday(quotes_df, as_of_date, db_path: str = None,
                             lookback_days: int = 20, min_codes: int = 200):
    """用当日 14:50 行情快照 + T−1 及以前的日线合成当日宽度（实盘口径）。

    2026-12-09：实盘 14:50 决策时 kline_cache 当日桶尚未写入（盘后 15:10+ 才落库），
    compute_breadth(as_of_date=None) 会拿到 T−1，造成相对回测的信号漂移。
    本函数把当日快照最新价当作「当日收盘」代理，MA20 = 前 19 根日线收盘 +
    当日快照价（共 20 根），与回测 rolling(20) 含当日一致，全部输入决策时可得。

    quotes_df 需含 code / price 两列；code 归一为 6 位。算不出来一律返回 None
    （调用方放行），绝不静默回退到 T−1。
    """
    if quotes_df is None or getattr(quotes_df, 'empty', True):
        return None
    if as_of_date is None:
        logger.warning('宽度闸门：缺少决策日期 -> 宽度算不出来，闸门放行')
        return None
    try:
        cols = set(quotes_df.columns)
        if 'code' not in cols or 'price' not in cols:
            logger.warning('宽度闸门：快照缺 code/price 列 -> 宽度算不出来，闸门放行')
            return None
        q = quotes_df.loc[:, ['code', 'price']].copy()
        q['code'] = q['code'].astype(str).str.zfill(6)
        q['price'] = pd.to_numeric(q['price'], errors='coerce')
        q = q[np.isfinite(q['price'].to_numpy(dtype='float64', copy=False))]
        q = q[q['price'] > 0]
        if q.empty:
            return None
        q = q.drop_duplicates(subset='code', keep='last')
        n_codes = int(len(q))
        codes = sorted(q['code'].tolist())
        path = db_path or default_db_path()
        if not os.path.exists(path):
            logger.warning('宽度闸门：K 线缓存不存在 %s -> 宽度算不出来，闸门放行', path)
            return None
        day = str(as_of_date)
        need = int(lookback_days) - 1
        if need < 1:
            return None
        # 只取 T−1 及以前；60 个自然日覆盖 19 根交易日 + 长假余量。
        start = (pd.Timestamp(day) - pd.Timedelta(days=60)).strftime('%Y-%m-%d')
        prior_sums = {}
        conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            for i in range(0, len(codes), 500):
                chunk = codes[i:i + 500]
                marks = ','.join('?' for _ in chunk)
                sql = ('SELECT code, close FROM kline_cache WHERE date < ? '
                       'AND date >= ? AND code IN (' + marks + ') '
                       'ORDER BY code, date DESC')
                params = [day, start] + chunk
                raw = pd.read_sql_query(sql, conn, params=params)
                if raw is None or raw.empty:
                    continue
                raw['code'] = raw['code'].astype(str).str.zfill(6)
                raw['close'] = pd.to_numeric(raw['close'], errors='coerce')
                raw = raw[np.isfinite(raw['close'].to_numpy(dtype='float64', copy=False))]
                raw = raw[raw['close'] > 0]
                for code, grp in raw.groupby('code', sort=False):
                    closes = grp['close'].to_numpy(dtype='float64', copy=False)[:need]
                    if len(closes) == need:
                        prior_sums[code] = float(closes.sum())
        finally:
            conn.close()
        n_valid = 0
        n_above = 0
        for code, price in zip(q['code'].tolist(),
                               q['price'].to_numpy(dtype='float64', copy=False)):
            s = prior_sums.get(code)
            if s is None:
                continue
            ma = (s + float(price)) / float(lookback_days)
            n_valid += 1
            if float(price) > ma:
                n_above += 1
        if n_valid < int(min_codes):
            logger.warning('宽度闸门：当日快照有效票 %d < %d（19 根历史不足）-> 宽度算不出来，闸门放行',
                           n_valid, int(min_codes))
            return None
        return {'breadth': float(n_above) / float(n_valid), 'n_valid': int(n_valid),
                'n_codes': int(n_codes), 'date': day,
                'lookback_days': int(lookback_days)}
    except Exception as exc:
        logger.warning('宽度闸门：当日快照宽度计算异常 %s: %s -> 宽度算不出来，闸门放行',
                       type(exc).__name__, str(exc)[:120])
        return None


class MarketGate(object):
    """宽度闸门 + 按宽度决定的推荐只数。

    cfg 来自 config.yml 的 short_term.buy.market_gate：

        market_gate:
          enabled: true
          breadth_min: 0.40
          lookback_days: 20
          min_codes: 200
          top_n_tiers: [[0.65, 3], [0.55, 2]]
          fallback_top_n: 1
    """

    def __init__(self, cfg=None, db_path: str = None):
        cfg = dict(cfg or {})
        self.enabled = bool(cfg.get('enabled', GATE_DEFAULTS['enabled']))
        self.breadth_min = _as_float(cfg.get('breadth_min'),
                                     GATE_DEFAULTS['breadth_min'])
        self.lookback_days = _as_int(cfg.get('lookback_days'),
                                     GATE_DEFAULTS['lookback_days'])
        self.min_codes = _as_int(cfg.get('min_codes'), GATE_DEFAULTS['min_codes'])
        tiers = []
        for item in (cfg.get('top_n_tiers') or GATE_DEFAULTS['top_n_tiers']):
            try:
                thr, n = float(item[0]), int(item[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if n >= 1:
                tiers.append((thr, n))
        tiers.sort(key=lambda kv: -kv[0])
        self.top_n_tiers = tiers or [tuple(x) for x in GATE_DEFAULTS['top_n_tiers']]
        self.fallback_top_n = max(1, _as_int(cfg.get('fallback_top_n'),
                                            GATE_DEFAULTS['fallback_top_n']))
        self._db_path = db_path
        self._cache = {}
        self._series = None

    # ── 预载（回测入口） ─────────────────────────────────────
    def preload(self, start: str = None, end: str = None):
        """一次性载入区间宽度，之后 evaluate() 全是查表。返回 DataFrame 或 None。"""
        if self._series is not None:
            return self._series
        try:
            frame = breadth_series(db_path=self._db_path,
                                   lookback_days=self.lookback_days,
                                   min_codes=self.min_codes,
                                   start=start, end=end)
            self._series = frame if frame is not None and not frame.empty else None
        except Exception as exc:
            logger.debug('宽度闸门：预载失败 %s: %s', type(exc).__name__, str(exc)[:80])
            self._series = None
        return self._series

    # ── 只数 ────────────────────────────────────────────────
    def top_n_for(self, breadth):
        """宽度 -> 推荐只数。breadth 为 None 时返回 None（调用方回退）。"""
        if breadth is None:
            return None
        try:
            b = float(breadth)
        except (TypeError, ValueError):
            return None
        if not np.isfinite(b):
            return None
        for thr, n in self.top_n_tiers:
            if b >= thr:
                return int(n)
        return int(self.fallback_top_n)

    # ── 闸门 ────────────────────────────────────────────────
    def evaluate(self, as_of_date=None, force_refresh: bool = False, quotes=None):
        """返回 {open, breadth, top_n, n_valid, date, reason}。

        open=False 表示当日不该建仓（宽度不足）；breadth is None 表示宽度算不出来，
        此时**一律放行**，不改变既有行为。

        quotes：实盘传当日 14:50 行情快照 DataFrame（含 code/price），改由
        compute_breadth_intraday() 合成当日宽度；不传（回测/盘后诊断）时保持
        原有按 kline_cache 历史交易日取值的路径。
        """
        if not self.enabled:
            return {'open': True, 'breadth': None, 'top_n': None, 'n_valid': 0,
                    'date': None,
                    'reason': '宽度闸门已关闭（market_gate.enabled=false）'}
        if quotes is not None:
            # 实盘：当日快照口径，每次重算，不写 _cache（避免跨 run 污染）。
            try:
                got = compute_breadth_intraday(
                    quotes, as_of_date, db_path=self._db_path,
                    lookback_days=self.lookback_days, min_codes=self.min_codes)
            except Exception as exc:
                logger.warning('宽度闸门：当日快照宽度计算异常 %s: %s -> 宽度算不出来，闸门放行',
                               type(exc).__name__, str(exc)[:120])
                got = None
        else:
            key = str(as_of_date) if as_of_date else '__latest__'
            if force_refresh or key not in self._cache:
                self._cache[key] = self._lookup(as_of_date)
            got = self._cache[key]
        if not got:
            return {'open': True, 'breadth': None, 'top_n': None, 'n_valid': 0,
                    'date': None,
                    'reason': '宽度算不出来（K 线缓存缺失或有效票不足）-> 放行'}
        b = float(got['breadth'])
        top_n = self.top_n_for(b)
        # 阈值语义与回测严格一致：breadth > 0.40（_m62 口径），不是 >=
        is_open = b > self.breadth_min
        reason = ('市场宽度 %.1f%%（%d 只站上 MA%d 的占比）%s 闸门 %.0f%% -> %s，只数 %s'
                  % (b * 100.0, int(got.get('n_valid') or 0), int(self.lookback_days),
                     '>' if is_open else '<=', self.breadth_min * 100.0,
                     '开闸' if is_open else '关闸', top_n))
        return {'open': bool(is_open), 'breadth': b, 'top_n': int(top_n),
                'n_valid': int(got.get('n_valid') or 0),
                'n_codes': int(got.get('n_codes') or 0),
                'date': got.get('date'),
                'reason': reason}

    # ── 内部 ────────────────────────────────────────────────
    def _lookup(self, as_of_date):
        if self._series is not None and not self._series.empty:
            frame = self._series
            if as_of_date:
                frame = frame[frame.index <= str(as_of_date)]
            if frame.empty:
                return None
            return {'breadth': float(frame['breadth'].iloc[-1]),
                    'n_valid': int(frame['n_valid'].iloc[-1]),
                    'n_codes': (int(frame['n_codes'].iloc[-1])
                                if 'n_codes' in frame.columns else 0),
                    'date': str(frame.index[-1])}
        try:
            return compute_breadth(as_of_date=as_of_date, db_path=self._db_path,
                                   lookback_days=self.lookback_days,
                                   min_codes=self.min_codes)
        except Exception as exc:
            logger.warning('宽度闸门：计算异常 %s: %s -> 宽度算不出来，闸门放行',
                           type(exc).__name__, str(exc)[:120])
            return None


def _as_float(value, default):
    # 委托 core.numeric（SSOT 契约：禁止本地手写有限性判定，见 tests/test_architecture_ssot_20260923.py）
    from core import numeric as _numeric
    return _numeric.float_or(value, float(default))


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)

