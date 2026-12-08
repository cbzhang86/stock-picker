"""
每日因子数据采集器

将每日交易中获取的资金流、北向、热点、龙虎榜等因子数据持久化
到 SQLite，供后续回测读取。使这些因子逐步积累历史数据。

用法：
  collector = FactorDataCollector()
  collector.collect(data_engine, enriched_stocks, hot_df, recommendations)
"""

import logging
from core import numeric
import math
import os
import re
import sqlite3
from datetime import date
from typing import Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)


# 2026-09-23（审查报告 R1）：委托 core.numeric（契约 A 唯一实现）
_finite = numeric.is_finite

# 默认数据库路径
DEFAULT_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    'data', 'cache', 'factor_daily.db'
)

# 建表 SQL
SCHEMA = {
    'capital_flow': """
        CREATE TABLE IF NOT EXISTS capital_flow (
            date TEXT NOT NULL,
            code TEXT NOT NULL,
            accumulated_net REAL,
            PRIMARY KEY (date, code)
        )
    """,
    'north_flow': """
        CREATE TABLE IF NOT EXISTS north_flow (
            date TEXT NOT NULL,
            code TEXT NOT NULL,
            holding_change REAL,   -- 持股量变化（股数），asharehub northbound_holdings vol 差值
            PRIMARY KEY (date, code)
        )
    """,
    'hot_stocks': """
        CREATE TABLE IF NOT EXISTS hot_stocks (
            date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            PRIMARY KEY (date, code)
        )
    """,
    'dragon_tiger': """
        CREATE TABLE IF NOT EXISTS dragon_tiger (
            date TEXT NOT NULL,
            code TEXT NOT NULL,
            net_buy_wan REAL DEFAULT 0,
            institution_net_wan REAL DEFAULT 0,
            has_record INTEGER DEFAULT 0,
            PRIMARY KEY (date, code)
        )
    """,
    # 因子原始值（2026-09-05 架构对标 #6）：0-100 映射前的 raw 数值。
    # 供未来的标准化/正交化/ML 使用——评分路径不变，仅增量落库。
    'factor_raw': """
        CREATE TABLE IF NOT EXISTS factor_raw (
            date TEXT NOT NULL,
            code TEXT NOT NULL,
            volume_ratio REAL,
            rps_20 REAL,
            turnover REAL,
            pct_chg REAL,
            amount REAL,
            raw_return_20 REAL,
            PRIMARY KEY (date, code)
        )
    """,
}


class FactorDataCollector:
    """每日因子数据采集器"""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _init_db(self):
        """初始化数据库表"""
        conn = sqlite3.connect(self.db_path)
        try:
            for sql in SCHEMA.values():
                conn.execute(sql)
            conn.commit()
        finally:
            conn.close()
        logger.debug(f"因子仓库已初始化: {self.db_path}")

    def collect(self, data_engine, enriched_stocks: List[Dict],
                hot_df: pd.DataFrame, recommendations: List[Dict],
                trade_date: str = None):
        """
        采集当日所有因子数据

        参数：
          data_engine: DataEngine 实例
          enriched_stocks: 详评阶段的候选股列表（含 factor_library 所需数据）
          hot_df: 同花顺强势股 DataFrame
          recommendations: 最终推荐列表
          trade_date: 交易日期（默认今天）
        """
        if trade_date is None:
            trade_date = date.today().isoformat()

        conn = sqlite3.connect(self.db_path)

        # 2026-09-22 修复（缺陷排查 P1-13）：子步骤隔离 + 逐步提交。
        # 原实现把 5 个子步骤写在同一个 try 里、末尾才 commit → 任何一步抛异常
        # （如龙虎榜字段为 null 触发 float(None)）都会 `rollback()` 掉**当日全部**
        # 写入（含已成功的 capital_flow/north_flow/hot_stocks/factor_raw），
        # 且调用方只记 warning → 当日因子库静默空洞（回测快照出现日期缺口）。
        # 现每个子步骤独立提交：失败只影响它自己，并在日志中留下可定位的失败清单。
        steps = [
            ('capital_flow', lambda: self._save_capital_flow(conn, enriched_stocks, trade_date)),
            ('north_flow', lambda: self._save_north_flow(conn, enriched_stocks, trade_date)),
            ('hot_stocks', lambda: self._save_hot_stocks(conn, hot_df, trade_date)),
            ('dragon_tiger', lambda: self._save_dragon_tiger(conn, recommendations, trade_date)),
            ('factor_raw', lambda: self._save_factor_raw(conn, enriched_stocks, trade_date)),
        ]
        failed = []
        try:
            for name, fn in steps:
                try:
                    fn()
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    failed.append(name)
                    logger.warning(f"因子采集子步骤失败（仅跳过该步）: {name}: {str(e)[:100]}")

            n_flow = sum(1 for s in enriched_stocks
                         if s.get('main_fund_accumulated') is not None)
            n_north = sum(1 for s in enriched_stocks
                          if s.get('north_flow_accumulated') is not None)
            logger.info(
                f"因子数据已采集: {trade_date} | "
                f"资金流 {n_flow}/{len(enriched_stocks)} | "
                f"北向 {n_north}/{len(enriched_stocks)} | "
                f"热点 {len(hot_df) if hot_df is not None else 0} | "
                f"龙虎榜 {len(recommendations)}"
                + (f" | ⚠️ 失败子步骤: {failed}" if failed else "")
            )
        finally:
            conn.close()

    # ── 各因子写入 ──────────────────────────────────────────

    def _save_factor_raw(self, conn, stocks: list, trade_date: str):
        """保存因子原始值（缺数据的字段写 NULL，不写 0——与评分层中性化口径一致）

        T3 因子扩容（2026-09-06）：新增 limit_up_streak / vol_surge_5d 两列
        （ALTER TABLE 增量迁移，老库自动补列，旧数据不受影响）。
        """
        self._ensure_factor_raw_columns(conn)
        rows = []
        for s in stocks:
            factors = s.get('_factor_scores') or {}
            rows.append((
                trade_date, str(s['code']).zfill(6),
                s.get('volume_ratio'), s.get('rps_20'), s.get('turnover'),
                s.get('pct_chg'), s.get('amount'), s.get('raw_return_20'),
                factors.get('limit_up_streak'), factors.get('vol_surge_5d'),
            ))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO factor_raw "
                "(date, code, volume_ratio, rps_20, turnover, pct_chg, amount, raw_return_20, "
                " limit_up_streak, vol_surge_5d) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    def _ensure_factor_raw_columns(self, conn):
        """增量迁移：老库缺新列时自动补齐（幂等）。"""
        expected = {'limit_up_streak': 'REAL', 'vol_surge_5d': 'REAL'}
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(factor_raw)").fetchall()}
            for col, ctype in expected.items():
                if col not in cols:
                    conn.execute(f"ALTER TABLE factor_raw ADD COLUMN {col} {ctype}")
        except Exception as e:
            logger.warning(f"factor_raw 列迁移失败（按原结构继续）: {e}")

    def _save_capital_flow(self, conn, stocks: list, trade_date: str):
        """保存主力资金流"""
        rows = []
        for s in stocks:
            net = s.get('main_fund_accumulated')
            if net is not None:
                rows.append((trade_date, str(s['code']).zfill(6), float(net)))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO capital_flow (date, code, accumulated_net) VALUES (?, ?, ?)",
                rows
            )

    def _save_north_flow(self, conn, stocks: list, trade_date: str):
        """保存北向资金"""
        rows = []
        for s in stocks:
            net = s.get('north_flow_accumulated')
            if net is not None:
                rows.append((trade_date, str(s['code']).zfill(6), float(net)))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO north_flow (date, code, holding_change) VALUES (?, ?, ?)",
                rows
            )

    def _save_hot_stocks(self, conn, hot_df: pd.DataFrame, trade_date: str):
        """保存同花顺强势股（自适应列名）"""
        if hot_df is None or hot_df.empty:
            return
        # 自适应列名：中文 > 英文 > 前两列
        code_col = None
        name_col = None
        for cand in ['代码', 'code', 'Code', '股票代码']:
            if cand in hot_df.columns:
                code_col = cand
                break
        for cand in ['名称', 'name', 'Name', '股票名称']:
            if cand in hot_df.columns:
                name_col = cand
                break
        if code_col is None:
            # 兜底：取前两列
            cols = hot_df.columns.tolist()
            code_col = cols[0] if len(cols) > 0 else None
            name_col = cols[1] if len(cols) > 1 else None
        if code_col is None:
            return

        rows = []
        for _, row in hot_df.iterrows():
            raw_code = row.get(code_col)
            # 2026-09-22 修复（缺陷排查 P1-13）：pandas 缺失值为 NaN 时
            # `str(nan)='nan'` → `zfill(6)='000nan'`（真值）→ 通过下面的
            # `if code:` 写入，产出永远无法匹配的假代码行（hot_stocks 脏行根因；
            # 2026-09-20 只清理了历史脏行，未改写入逻辑）。
            # short_term.py 对同一来源是 `if pd.notna(c)` 过滤，两处口径不一致。
            if raw_code is None or not pd.notna(raw_code):
                continue
            code = str(raw_code).strip().zfill(6)
            name = str(row.get(name_col, '')) if name_col else ''
            # 只接受 6 位纯数字代码，其余（含 'nan'/'--'/空串）一律拒收
            if re.fullmatch(r'\d{6}', code):
                rows.append((trade_date, code, name))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO hot_stocks (date, code, name) VALUES (?, ?, ?)",
                rows
            )

    def _save_dragon_tiger(self, conn, recommendations: list, trade_date: str):
        """保存推荐标的的龙虎榜数据"""
        rows = []
        for rec in recommendations:
            code = str(rec.get('code', '') or '').zfill(6)
            # 2026-09-22 修复（第二轮回归 P3-4）：元信息条目（skip_reason/
            # top_unqualified 标记，code 为空）会落成 `000000` 假代码行，
            # 与 hot_stocks 的拒收口径不一致。空 code 一律跳过。
            if not re.fullmatch(r'\d{6}', code) or code == '000000':
                continue
            dt = rec.get('dragon_tiger', {})
            if dt and dt.get('records'):
                latest = dt['records'][0]
                inst = dt.get('institution', {}) or {}
                # 2026-09-22 修复（缺陷排查 P1-13）：`float(latest.get('net_buy_wan', 0))`
                # 的默认值只在键缺失时生效 —— 值为 null 时抛 TypeError；
                # 而本函数所有写入共用一个 connection、末尾才 commit
                # → 一次异常把当日 capital_flow / north_flow / hot_stocks /
                # factor_raw **全部回滚**（当日因子库空洞）。
                _nbw = latest.get('net_buy_wan', 0)
                _ina = inst.get('net_amt', 0)
                rows.append((
                    trade_date, code,
                    float(_nbw) if _finite(_nbw) else 0.0,
                    float(_ina) if _finite(_ina) else 0.0,
                    1
                ))
            else:
                # 也记录「没有龙虎榜」的事实
                rows.append((trade_date, code, 0, 0, 0))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO dragon_tiger "
                "(date, code, net_buy_wan, institution_net_wan, has_record) "
                "VALUES (?, ?, ?, ?, ?)",
                rows
            )

    # ── 读取（供回测使用） ──────────────────────────────────

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def load_capital_flow(self, date_str: str, code: str) -> Optional[float]:
        """读取某日某股的主力资金数据"""
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT accumulated_net FROM capital_flow WHERE date=? AND code=?",
                (date_str, code)
            ).fetchone()
            return float(row[0]) if row else None
        finally:
            if conn:
                conn.close()

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def load_north_flow(self, date_str: str, code: str) -> Optional[float]:
        """读取某日某股的北向数据"""
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT holding_change FROM north_flow WHERE date=? AND code=?",
                (date_str, code)
            ).fetchone()
            return float(row[0]) if row else None
        finally:
            if conn:
                conn.close()

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def load_hot_stocks(self, date_str: str) -> set:
        """读取某日的强势股列表"""
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            rows = conn.execute(
                "SELECT code FROM hot_stocks WHERE date=?", (date_str,)
            ).fetchall()
            return set(r[0] for r in rows)
        finally:
            if conn:
                conn.close()

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def load_dragon_tiger(self, date_str: str, code: str) -> Optional[Dict]:
        """读取某日某股的龙虎榜数据"""
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT net_buy_wan, institution_net_wan, has_record "
                "FROM dragon_tiger WHERE date=? AND code=?",
                (date_str, code)
            ).fetchone()
            if row:
                return {
                    'net_buy_wan': row[0],
                    'institution_net_wan': row[1],
                    'has_record': bool(row[2]),
                }
            return None
        finally:
            if conn:
                conn.close()

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_stats(self) -> Dict:
        """返回仓库统计信息"""
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            stats = {}
            for table in ['capital_flow', 'north_flow', 'hot_stocks', 'dragon_tiger']:
                row = conn.execute(
                    f"SELECT COUNT(DISTINCT date), COUNT(*) FROM {table}"
                ).fetchone()
                stats[table] = {'days': row[0], 'rows': row[1]}
            return stats
        finally:
            if conn:
                conn.close()
