"""
数据引擎 — 多源A股数据汇聚层

数据源：
  1. 腾讯API (qt.gtimg.cn) — 实时行情快照（✅ 通，不封IP）
  2. mootdx (通达信TCP 7709) — K线、财务快照、F10（✅ 通，永不封IP）
  3. baostock — 历史K线（❌ 慢，降级备用）
  4. akshare — 股票代码列表（✅ 通），资金流/北向（❌ 被网络限制）

注意：akshare 底层走东方财富服务器，在中国大陆以外的网络环境下
所有东方财富 API 可能不可用。代码中已做好降权处理。

数据源优先级原则（参考 a-stock-data V3.2）：
  1. mootdx (TCP) — 永不封IP，K线首选
  2. 腾讯财经 (HTTP) — 不封IP，实时行情首选
  3. 新浪/同花顺 — 低封禁风险
  4. 东财 — 仅用于独有数据（龙虎榜/板块归属等），已内置限流
"""

import os
import sqlite3
import atexit
import math
from core import numeric
import numbers
import time
import random
import logging
import threading
import json
from datetime import datetime, timedelta
from typing import Optional, List, Dict

import pandas as pd
import numpy as np
import requests
from cachetools import TTLCache

# 全局绕过系统代理
_session = requests.Session()
_session.trust_env = False
os.environ['NO_PROXY'] = '*'
os.environ['no_proxy'] = '*'

logger = logging.getLogger(__name__)

# 东财 datacenter 公开 Web token（2026-09-18 全项目审查 P3）：原硬编码在多处 URL 中，
# 现集中定义并支持环境变量覆盖（限流/吊销时可替换）。该 token 是东财网页端公开值，
# 非私密凭据；仍不应散落在业务代码里。
EASTMONEY_WEB_TOKEN = os.environ.get('EASTMONEY_TOKEN',
                                     '894050c76af8597a853f5b408b759f5d')


def sanitize_nan(obj):
    """递归清洗 NaN/Inf → None（2026-09-05 审查 P2-7）

    背景：Python 的 json.dumps 默认允许 NaN 字面量（不符合 JSON 标准），
    SQLite JSON 列读回时 json.loads 会还原成 float('nan')，进入评分路径后
    所有数值比较静默为 False，悄悄污染因子分。此函数在写入前把
    float('nan')/float('inf')/float('-inf') 统一转为 None（JSON null）。
    配合 json.dumps(..., allow_nan=False) 形成双保险：若清洗遗漏会直接抛错
    （写入失败进日志），而不是把毒数据写进缓存。

    2026-09-22 修复（第二轮回归 P2-6 · 实证）：原实现 `isinstance(obj, float)`
    **漏判 numpy 标量** —— `np.float64('nan')` 不是 python float，
    `np.float64('inf')` 同理；它们进入 json.dumps 时会被转成 python float 并以
    `NaN` 字面量落盘（实测 allow_nan=False 也不报错，因为 dumps 在序列化时
    已把它转成 float 且 allow_nan 只拦截 python float 的 nan…实测确实未拦截），
    读回后污染因子分。改用 `numbers.Real`（覆盖 numpy 数值类型）统一判定。
    """
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, numbers.Real):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, dict):
        return {k: sanitize_nan(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_nan(v) for v in obj]
    return obj

# ── 线程级 sqlite 只读连接缓存（性能迭代 2026-09-06，见 _get_read_conn）──
import threading as _threading
_thread_local = _threading.local()


def close_thread_conns():
    """关闭当前线程复用的只读连接（长任务结束/进程退出前调用，释放 WAL 句柄）。"""
    conns = getattr(_thread_local, 'conns', None)
    if not conns:
        return
    for c in list(conns.values()):
        try:
            c.close()
        except Exception:
            pass
    _thread_local.conns = {}


atexit.register(close_thread_conns)

# 模块级全市场行情二级缓存（跨 DataEngine 实例共享，键为分钟级快照）。
# 2026-09-07 回访修复：改 TTLCache 有界（防长进程内存增长），返回副本
# （防调用方原地修改污染共享缓存）
from cachetools import TTLCache as _TTLCache
_QUOTES_CACHE = _TTLCache(maxsize=8, ttl=300)


# ── 东财防封：全局节流 + 会话复用 ────────────────────────────────
# 参考 a-stock-data V3.2 的 em_get() 设计
# 所有 eastmoney.com 接口一律走 em_get()：串行限流 + 复用 Keep-Alive 会话
EM_SESSION = requests.Session()
EM_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
})
EM_SESSION.trust_env = False
EM_MIN_INTERVAL = 0.5          # 两次东财请求最小间隔(秒) — 0.5s实测安全，原1.0s太保守
_em_last_call = [0.0]          # 模块级上次请求时间戳


def em_get(url: str, params: dict = None, headers: dict = None,
           timeout: int = 15, **kwargs):
    """东财统一请求入口：自动节流 + 复用 session + 默认 UA。
    所有 eastmoney.com 接口都应通过它请求，避免高频被封 IP。"""
    wait = EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
    if wait > 0:
        # 性能（2026-09-06）：随机抖动 0.1~0.5s → 0.05~0.25s。实测端到端
        # em_get 29 次共睡眠 23.2s（平均 0.8s/次），抖动降档后单次间隔仍为
        # 0.55~0.75s，防封余量保留，预计省 ~4s
        time.sleep(wait + random.uniform(0.05, 0.25))
    try:
        return EM_SESSION.get(url, params=params, headers=headers, timeout=timeout, **kwargs)
    finally:
        _em_last_call[0] = time.time()


class DataEngine:
    """核心数据引擎 — 汇聚多源A股数据"""

    # 2026-09-23（交接单 A6）：ASHareHub 日配额的**预留量**单一常量。
    # 必须放在类属性（而非 __init__）——既有测试用 `DataEngine.__new__(DataEngine)`
    # 构造轻量对象再调 `_mark_asharehub_quota_exhausted`，实例属性不存在会 AttributeError。
    # 真实闸门 = _asharehub_budget - ASHAREHUB_RESERVE（默认 90/100）。
    # `scripts/daily_job.QUOTA_RESERVE` 必须与之相等（守卫测试断言）。
    ASHAREHUB_RESERVE = 10
    # 2026-09-23（交接单 A5 决策）：**生产 eod 的额度地板**。
    # 单次 eod 的设计预算 = 55 次（moneyflow 10 + tech 10 + concepts 20 + financial 15，
    # 见 strategies/short_term.py 的注释），与预取单次预算 90 之和 145 > 日配额 100
    # → 二者不可同日共存。策略：
    #   · 预取在**交易日**（通常有 eod）运行时，必须给生产留下这 55 次；
    #   · 非交易日（预取的主场景）无 eod，地板为 0 → 可用满剩余额度（吞吐不变）。
    # 配额上限的任何路径都不得击穿"日配额 100"这一硬约束。
    ASHAREHUB_PROD_FLOOR = 55

    def __init__(self, config: dict = None, *, initialize_legacy: bool = True):
        self.config = config or {}
        self.cache = TTLCache(maxsize=100, ttl=60)
        self._all_codes = None
        self._big_deal_cache = None
        self._ths_fund_flow_cache = None
        self._asharehub_client = None  # 懒加载
        self._northbound_cache = {}   # {code: {date: vol}}
        self._lockup_cache = {}           # 解禁日历缓存（2026-06-16 新增）
        self._lockup_cache_date = None
        self._lockup_cache_horizon = 0
        self._mootdx_client = None  # 懒加载，重用TCP连接
        # 修复（2026-09-06 审查）：熔断标志原为类级可变字典，多实例会共享/交叉
        # 污染熔断状态。改为 __init__ 中实例化副本（类级保留作为默认模板）
        self._source_available = dict(DataEngine._source_available)
        # 稳定性（2026-09-06 迭代）：客户端懒初始化锁——3 线程池并发下
        # check-then-act 竞态会创建多个连接实例（mootdx TCP 客户端非线程安全）
        self._client_init_lock = threading.Lock()
        # 熔断分级：连续失败计数（单次瞬时/脏数据错误不再整源熔断一整天）
        self._asharehub_fail_counts = {}
        self._asharehub_fail_threshold = 3
        self._kline_cache_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'data', 'cache', 'kline_cache.db'
        )
        self._v5_kline_cache_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'data', 'cache',
            'v5_kline_factor_cache.db'
        )
        if initialize_legacy:
            self._init_kline_cache()

        # AShareHub 非交易日预取缓存（technical/concepts/financial 低频数据，
        # 周六用闲置配额预取 → 交易日读缓存不烧配额）
        self._asharehub_prefetch_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'data', 'cache', 'asharehub_prefetch.db'
        )
        if initialize_legacy:
            self._init_asharehub_prefetch()

        # 东财预取缓存（板块归属/龙虎榜，限流+WAF，非交易日预取到本地缓存）
        self._eastmoney_prefetch_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'data', 'cache', 'eastmoney_prefetch.db'
        )
        if initialize_legacy:
            self._init_eastmoney_prefetch()

        # 预取模式：预取脚本置 True，强制 live 拉取（绕过缓存读）。
        # 否则周六预取会命中上周缓存 → 写回同样内容 → 数据永不刷新。
        self._prefetch_mode = False

        # 2026-12-08：补上两个在交易却被漏掉的板块前缀 ——
        #   689（沪市 CDR，例 689009 九号公司-WD）：原先不在 SH_PREFIXES，
        #       kline_cache 里它活到 2026-12-07（有日线），却进不了股票池，
        #       全市场行情也拼不出 sh689009，等于永久缺席。
        #   302（深市新代码段，例 302132 中航成飞）：同理，有日线但在池外。
        # 920（北交所）**故意不加**：股票池描述固定为「不含北交所」，
        # 且 kline_cache 里 920% 前缀实测 0 行。
        # 改这里必须同步板宽口径（risk_filter.BOARD_LIMITS /
        # factor_library 的 20cm 判定 / backtest_engine._limit_pct /
        # short_term 的 is_20cm / oos_validator），否则涨跌停宽度会算错。
        self.SH_PREFIXES = ('600', '601', '603', '605', '688', '689')
        self.SZ_PREFIXES = ('000', '001', '002', '003', '300', '301', '302')

        # 数据源状态追踪
        self._latest_recovery_time = time.time()
        self._last_asharehub_call = 0.0
        self._asharehub_lock = threading.Lock()  # 节流 + 配额计数共用一把锁
        self._asharehub_budget = 100  # 日配额
        # 2026-09-23（交接单 A6）：预留量已收敛为**类属性** ASHAREHUB_RESERVE（见类头）。
        # 此前 `- 10` 硬编码在本文件 3 处 + daily_job.QUOTA_RESERVE + prefetch 2 处。
        # 2026-09-23（交接单 R1）：回测/离线路径的**配额冻结**开关。
        # 置 True 后 `_asharehub_budget_ok()` 直接返回 False —— 一次性覆盖全部
        # ASHareHub 系 key（含 akshare_north_flow 与未来新增），且不受
        # `_recover_sources()` 的 10 分钟自动恢复影响（该函数只翻 _source_available，
        # 而这里冻结的是"能否扣额"本身，二者解耦）。
        # 与旧的"把 _source_available 置 False"相比更彻底：不会写生产配额账本、
        # 不会把生产源标记为故障、不依赖 key 清单。
        self._quota_frozen = False
        # 2026-09-23（交接单 A2）：配额账本归属标识（谁在消耗）。
        # 默认 unknown；调用方用 set_quota_owner() 注入（如 'eod:short' /
        # 'backtest:short' / 'prefetch'），闸门命中时写进降级文案，使"额度被谁吃光"
        # 可在简报首屏直接归因（此前只能靠文件 mtime 反推）。
        self._quota_owner = os.environ.get('ASHAREHUB_QUOTA_OWNER', 'unknown')
        # 2026-09-23（交接单 A3/A4 配套）：当日闸门命中标记 + 告警去重。
        # 命中后 `_asharehub_budget_ok()` 走快路径直接返回 False（不节流、不读盘、
        # 不重复标记），避免"4 个 wrapper × 200 股"造成的 warning 刷屏与
        # 0.3s×N 的串行空转（A7-②）；标记按日重置，跨天由既有重置逻辑恢复。
        self._asharehub_gate_hit_date = ''
        self._quota_gate_warned = False
        # fin_cache 财务快照 TTL（天）：超过则视为过期，回源重查。
        # 理由（2026-09-17 T1）：此前 fin_cache 无 TTL，"最新季报"缓存一旦写入
        # 永不刷新 → 新季报发布后基本面/估值因子永久陈旧。季报披露期最长约 4 个月，
        # 取 90 天留足余量，确保跨披露期必回源。
        self._fin_cache_ttl_days = 90
        self._asharehub_budget_date = ""
        self._asharehub_budget_used = 0
        # 2026-09-17 T3：文件锁不可用（只读盘等）降级为内存计数时置 True，
        # 表示跨进程配额计数已不可靠（多进程会超发），供健康报告/调用方感知。
        self._asharehub_lock_degraded = False
        # 配额持久化：跨进程共享同一账本（cron/手动/回测各自进程不再各算各的）
        self._asharehub_quota_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'data', 'cache', 'asharehub_quota.json'
        )
        self._load_asharehub_quota()
        self._source_status = {
            'akshare_codes':     {'available': True,  'last_error': None, 'label': 'A股代码列表'},
            'tencent_quote':     {'available': True,  'last_error': None, 'label': '腾讯实时行情'},
            # 2026-12-08：全市场行情此前只有腾讯一个源（qt.gtimg.cn 全文仅 2 处），
            # 单批两次重试都失败时那一批直接丢，覆盖率跌破门槛就熔断成参考简报。
            # 新浪 hq.sinajs.cn 批量接口实测 800 只 0.46s 可用，登记为备用源。
            'sina_quote':        {'available': True,  'last_error': None, 'label': '新浪实时行情(备用)'},
            'mootdx_kline':      {'available': True,  'last_error': None, 'label': 'Mootdx K线'},
            'baostock_kline':    {'available': True,  'last_error': None, 'label': 'Baostock K线'},
            'akshare_fund_flow': {'available': True,  'last_error': None, 'label': '主力资金流(同花顺+大单)'},
            'akshare_north_flow':{'available': True,  'last_error': None, 'label': '北向资金(asharehub持仓)'},
            # 下方 3 个键于 2026-09-03 补齐：此前它们只登记在 _source_available（熔断）中，
            # 未登记在此处，导致 _update_source_status() 的 `if source_key in self._source_status`
            # 判断失败而静默丢弃 —— 这 3 个源的故障永远不会出现在健康报告中。
            'ths_fund_flow':     {'available': True,  'last_error': None, 'label': '资金流(同花顺)'},
            'big_deal':          {'available': True,  'last_error': None, 'label': '大单资金流(东财)'},
            'lockup':            {'available': True,  'last_error': None, 'label': '限售解禁日历'},
            'ths_hot':           {'available': True,  'last_error': None, 'label': '同花顺强势股'},
            'eastmoney_blocks':  {'available': True,  'last_error': None, 'label': '东财板块归属'},
            'dragon_tiger':      {'available': True,  'last_error': None, 'label': '龙虎榜'},
            'asharehub_moneyflow':{'available': True,  'last_error': None, 'label': '个股资金流(AShareHub)'},
            'asharehub_tech_factors':{'available': True, 'last_error': None, 'label': '技术因子(AShareHub)'},
            'asharehub_concepts':   {'available': True, 'last_error': None, 'label': '概念板块(AShareHub)'},
            'asharehub_financial':  {'available': True, 'last_error': None, 'label': '财务指标(AShareHub)'},
        }

    def _init_kline_cache(self):
        """初始化K线本地缓存表"""
        conn = None
        try:
            import sqlite3
            conn = sqlite3.connect(self._kline_cache_path)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS kline_cache (
                    code TEXT NOT NULL,
                    date TEXT NOT NULL,
                    open REAL, high REAL, low REAL, close REAL,
                    volume REAL, amount REAL,
                    PRIMARY KEY (code, date)
                )
            """)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS fin_cache (
                    code TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    eps REAL, roe REAL, profit REAL, income REAL,
                    bvps REAL, fetched_at TEXT,
                    PRIMARY KEY (code, report_date)
                )
            """)
            # 迁移（2026-09-17 T1）：存量库 fin_cache 可能无 fetched_at 列，
            # 补列以便 TTL 逻辑生效。SQLite 不支持 ALTER ... IF NOT EXISTS，
            # 用 try/except 吞掉"列已存在"的 OperationalError。
            try:
                conn.execute("ALTER TABLE fin_cache ADD COLUMN fetched_at TEXT")
            except Exception:
                pass
            # 迁移（2026-10-29 P-20261021-01）：存量行（迁移前写入）fetched_at 全
            # NULL 且 report_date 全 '0'——TTL 判定读 fetched_at，NULL 时按
            # "不过期处理"，导致这些脏行永久驻留、永不回源（实测 56 行全部如此，
            # 覆盖全 A 仅 1.1%）。修复：给存量脏行填一个过期时间戳（1970-01-01），
            # 让 _get_fin_from_cache 的 TTL 判定（>90 天）自然触发回源重查；
            # 下一次写入会带正确的 fetched_at + report_date。
            try:
                cur = conn.execute(
                    "UPDATE fin_cache SET fetched_at='1970-01-01 00:00:00' "
                    "WHERE fetched_at IS NULL OR fetched_at='' OR report_date='0' OR report_date=''"
                )
                if cur.rowcount > 0:
                    logger.info(
                        f"fin_cache 存量脏行已标记过期（fetched_at 补旧时间戳）: "
                        f"{cur.rowcount} 行，将触发 TTL 回源")
            except Exception as e:
                logger.warning(f"fin_cache 存量迁移失败（不影响功能）: {str(e)[:60]}")
            # 2026-09-18 审查修复（性能 P2）：kline_cache 主键为 (code,date)，
            # `WHERE date>=? AND date<=?` 无可用索引 → 对 300 万行**全表 SCAN**
            # （面板构建/回测预热/预取均受影响，EXPLAIN 已实测确认）。补 date 索引。
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_kline_date "
                             "ON kline_cache(date)")
            except Exception as e:
                logger.warning(f"kline date 索引创建失败（不影响功能，仅性能）: {str(e)[:60]}")
            conn.commit()
        except Exception as e:
            logger.warning(f"K线缓存初始化失败: {e}")
        finally:
            if conn:
                conn.close()

    # ── AShareHub 非交易日预取缓存 ──────────────────────────────
    # 背景：ASHareHub 日配额 100 次，非交易日（周末/节假日）cron 不跑，配额闲置。
    # technical_factors / concepts / financial_indicators 都是低频数据（不随交易日
    # 变化），周六用闲置配额批量预取到本地，交易日详评时先查缓存命中则不消耗配额。
    # 注意：moneyflow 是当日资金流，预取无用，不在预取范围内。

    def _init_asharehub_prefetch(self):
        """初始化预取缓存表：tech_factors / concepts / financial 三张表"""
        conn = None
        try:
            import sqlite3
            conn = sqlite3.connect(self._asharehub_prefetch_path)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tech_factors (
                    code TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS concepts (
                    code TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS financial (
                    code TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
            """)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        except Exception as e:
            logger.warning(f"AShareHub预取缓存初始化失败: {e}")
        finally:
            if conn:
                conn.close()

    def _init_eastmoney_prefetch(self):
        """初始化东财预取缓存 SQLite（板块归属/龙虎榜）"""
        import sqlite3
        conn = None
        try:
            conn = sqlite3.connect(self._eastmoney_prefetch_path)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS blocks (
                    code TEXT PRIMARY KEY, data TEXT, fetched_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS dragon_tiger (
                    code TEXT PRIMARY KEY, data TEXT, fetched_at TEXT
                )
            """)
            conn.commit()
        except Exception as e:
            logger.warning(f"东财预取缓存初始化失败: {e}")
        finally:
            if conn:
                conn.close()

    def _read_eastmoney_prefetch(self, table: str, code: str, max_age_days: int = 7) -> Optional[dict]:
        """读东财预取缓存。table: 'blocks' | 'dragon_tiger'。过期返回 None。"""
        try:
            # 性能（2026-09-06）：复用线程级只读连接
            conn = self._get_read_conn(self._eastmoney_prefetch_path)
            row = conn.execute(
                "SELECT data, fetched_at FROM {} WHERE code = ?".format(table),
                (str(code).zfill(6),)
            ).fetchone()
            if row:
                from datetime import datetime as _dt
                age = (_dt.now() - _dt.strptime(row[1][:19], '%Y-%m-%d %H:%M:%S')).days
                if age <= max_age_days:
                    return json.loads(row[0])
        except Exception as exc:
            # 2026-12-08 审查（MED 静默吞异常）：原为裸 pass。预取缓存读不出来时
            # 调用方只会看到 None（等价于「缓存没命中」），于是静默改走实时接口：
            # 缓存库损坏/表不存在会一直没有任何日志。降级但不是无声降级。
            logger.warning('东财预取缓存读取失败 table=%s code=%s: %s',
                           table, code, str(exc)[:100])
        return None

    def _write_eastmoney_prefetch(self, table: str, code: str, data: dict):
        """写入东财预取缓存（INSERT OR REPLACE）"""
        import sqlite3
        from datetime import datetime as _dt
        conn = None
        try:
            conn = sqlite3.connect(self._eastmoney_prefetch_path)
            conn.execute(
                "INSERT OR REPLACE INTO {} (code, data, fetched_at) VALUES (?, ?, ?)".format(table),
                # 2026-09-22 修复（缺陷排查 P2-8）：与 asharehub 预取同口径加
                # `sanitize_nan` + `allow_nan=False` 双保险 —— 原实现裸 dumps，
                # 一旦出现非有限值就以 `NaN` 字面量落盘（非严格 JSON），
                # 读回后沿 calc_hot_theme_score 的板块涨幅均值进入排序，
                # `sorted` 遇 NaN 顺序未定义。
                (str(code).zfill(6),
                 json.dumps(sanitize_nan(data), ensure_ascii=False, allow_nan=False),
                 _dt.now().strftime('%Y-%m-%d %H:%M:%S'))
            )
            conn.commit()
        except Exception as e:
            logger.warning(f"东财预取缓存写入失败: {e}")
        finally:
            if conn:
                conn.close()

    def _read_asharehub_prefetch(self, table: str, code: str, max_age_days: int = 14) -> Optional[dict]:
        """读预取缓存。table: 'tech_factors' | 'concepts' | 'financial'
        返回 dict 或 None（未命中/过期）。过期时间按表设置：
        technical/concepts 周末预取周一用，7天内都新鲜；financial 季度级，14天宽限。
        """
        conn = None
        try:
            import sqlite3, json
            from datetime import datetime
            # 性能（2026-09-06）：复用线程级只读连接
            conn = self._get_read_conn(self._asharehub_prefetch_path)
            row = conn.execute(
                f"SELECT data, fetched_at FROM {table} WHERE code=?",
                (code,)
            ).fetchone()
            if not row:
                return None
            fetched = datetime.strptime(row[1], '%Y-%m-%d %H:%M:%S')
            if (datetime.now() - fetched).days > max_age_days:
                return None  # 过期，忽略（下次调用走实时API）
            return json.loads(row[0])
        except Exception as e:
            logger.warning(f"AShareHub预取缓存读取失败 {table}/{code}: {str(e)[:60]}")
            return None

    @staticmethod
    def _is_shell_tech_record(data) -> bool:
        """判定技术因子"壳记录"：所有数值因子字段都无有效值（2026-09-16）

        上游 ASHareHub `technical-factors` 对部分股票返回只有 close_hfq 的
        空壳记录（macd_* / rsi_* / cci 全为空）。实测占预取缓存 126 条中的
        23 条（18.3%）。此类记录**不含任何可用信息**，写进缓存后会借 7 天
        TTL 长期驻留，是 2026-09-16 流水线崩溃的直接弹药来源。
        判定口径与 `TechnicalScorer.score_from_asharehub` 的消费字段一致。
        """
        if not isinstance(data, dict):
            return True

        def _finite(v):
            return (isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v))
        usable = ('macd_dif', 'macd_dea', 'macd', 'rsi_6', 'rsi_12', 'rsi_24', 'cci')
        return not any(_finite(data.get(k)) for k in usable)

    def _write_asharehub_prefetch(self, table: str, code: str, data: dict) -> bool:
        """写入预取缓存（预取脚本专用，INSERT OR REPLACE 覆盖）

        2026-09-16 P0-1 预防：`tech_factors` 写入前做 schema 校验，**拒收壳记录**
        （MACD/RSI/CCI 全空的记录）。返回 False 表示未写入，调用方应计入 miss。
        权衡：拒收意味着该股在下一个交易日会走实时请求（多做一次配额消耗，按
        实测壳记录占比 18.3%、单批 30 只估算约 +5~6 次/日），换来的是不让
        无信息记录占据缓存并借 TTL 长期驻留——记录本身不含数据，缓存与实时
        取值的效果相同，因此"不缓存"只损失少量配额、不损失信息。
        """
        if table == 'tech_factors' and self._is_shell_tech_record(data):
            logger.warning(
                f"预取拒收壳记录 tech_factors/{code}: MACD/RSI/CCI 全空 "
                f"（不写缓存，避免无信息记录借 TTL 驻留）")
            return False
        conn = None
        try:
            import sqlite3, json
            from datetime import datetime
            conn = sqlite3.connect(self._asharehub_prefetch_path)
            # P2-7：写入前清洗 NaN/Inf → None；allow_nan=False 兜底（遗漏即抛错不落盘）
            safe_data = sanitize_nan(data)
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (code, data, fetched_at) VALUES (?, ?, ?)",
                (code, json.dumps(safe_data, ensure_ascii=False, allow_nan=False),
                 datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            )
            conn.commit()
            return True
        except Exception as e:
            logger.warning(f"AShareHub预取缓存写入失败 {table}/{code}: {str(e)[:60]}")
            return False
        finally:
            if conn:
                conn.close()

    def _get_read_conn(self, path: str):
        """性能（2026-09-06 迭代）：按线程复用只读 sqlite 连接。

        背景：cProfile 实测 sqlite3.Connection.close 单次约 100ms（WAL 下
        close 会触发 checkpoint），详评 50 只票 × 2 次读（kline + fin）
        就是 ~10.7s，占端到端 168s 的 6.4%。改为线程级长连接后，
        同一线程内后续读取不再开关连接。

        线程安全：连接存于 threading.local，各线程独立（sqlite 默认
        check_same_thread=True，不可跨线程共享）。写路径仍用独立短连接，
        避免长事务与锁竞争。
        """
        conns = getattr(_thread_local, 'conns', None)
        if conns is None:
            conns = {}
            _thread_local.conns = conns
        conn = conns.get(path)
        if conn is None:
            import sqlite3
            conn = sqlite3.connect(path, timeout=30)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
            conns[path] = conn
        return conn

    def _get_kline_from_cache(self, code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        """从本地缓存读取K线"""
        try:
            conn = self._get_read_conn(self._kline_cache_path)
            df = pd.read_sql_query(
                "SELECT date,open,high,low,close,volume,amount FROM kline_cache "
                "WHERE code=? AND date>=? AND date<=? ORDER BY date",
                conn, params=(code, start_date, end_date)
            )
            if not df.empty:
                df['date'] = pd.to_datetime(df['date'])
                for c in ['open', 'high', 'low', 'close', 'volume', 'amount']:
                    df[c] = pd.to_numeric(df[c], errors='coerce')
                return df
            return None
        except Exception as e:
            logger.warning(f"K线缓存读取失败 {code}: {str(e)[:80]}")
            return None

    def _save_kline_to_cache(self, code: str, df: pd.DataFrame):
        """将K线写入本地缓存"""
        if df is None or df.empty:
            return
        conn = None
        try:
            import sqlite3
            conn = sqlite3.connect(self._kline_cache_path)
            rows = []
            # 2026-12-08 审查（MED 伪造 0）：原用 row.get('open', 0) 兜底。pandas 的
            # Series.get 在列不存在时返回默认值，等于把「这一列压根没取到」写成
            # 0 元 / 0 股落库，之后读缓存的人无从区分。缺列/空值一律落 NULL。
            for _, row in df.iterrows():
                def _num(field, _row=row):
                    value = _row.get(field)
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        return None
                    return value if math.isfinite(value) else None
                _date = row['date']
                rows.append((
                    code,
                    _date.strftime('%Y-%m-%d') if hasattr(_date, 'strftime') else str(_date),
                    _num('open'), _num('high'), _num('low'),
                    _num('close'), _num('volume'), _num('amount'),
                ))
            conn.executemany(
                "INSERT OR REPLACE INTO kline_cache (code,date,open,high,low,close,volume,amount) "
                "VALUES (?,?,?,?,?,?,?,?)", rows
            )
            conn.commit()
        except Exception as e:
            logger.warning(f"K线缓存写入失败 {code}: {e}")
        finally:
            if conn:
                conn.close()

    def _fetch_kline_mootdx(self, code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        """
        用 mootdx (通达信 TCP 协议) 拉取个股日K线
        来源：a-stock-data §1.1
        优势：TCP 二进制协议，永不封 IP，~0.01s/只（复用连接更接近0.01s）
        """
        import socket
        old_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(10.0)
        try:
            client = self._get_mootdx_client()
            code6 = str(code).zfill(6)
            klines = client.bars(symbol=code6, frequency=9, offset=600)
            if klines is not None and len(klines) > 0:
                import pandas as _pd
                df = _pd.DataFrame(klines)
                # mootdx datetime 格式 "2023-12-18 15:00"，取前10字符为日期
                df['date'] = _pd.to_datetime(df['datetime'].astype(str).str[:10], errors='coerce')
                df = df[df['date'].between(_pd.Timestamp(start_date), _pd.Timestamp(end_date))]
                df = df.sort_values('date').reset_index(drop=True)
                if not df.empty:
                    for c in ['open', 'high', 'low', 'close', 'volume', 'amount']:
                        df[c] = _pd.to_numeric(df[c], errors='coerce')
                    return df
            return None
        except Exception as e:
            logger.warning(f"mootdx K线失败 {code}: {str(e)[:50]}")
            return None
        finally:
            # 2026-09-18 审查修复（P2-8）：socket.setdefaulttimeout 是**进程级**全局设置，
            # 原实现设置后从不复原 → 污染同进程内所有后续网络调用（长进程 cron / 测试）。
            # 用 finally 保证任何路径（含异常/提前 return）都恢复原值。
            socket.setdefaulttimeout(old_timeout)

    def _fetch_kline_sina(self, code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        """
        用新浪财经 API 拉取个股日K线
        来源：Ashare 项目
        速度：~0.2s/只
        """
        try:
            import requests as req
            prefix = 'sh' if str(code).zfill(6).startswith(('6', '9')) else 'sz'
            symbol = f"{prefix}{str(code).zfill(6)}"
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
            params = {"symbol": symbol, "scale": "240", "ma": "5", "datalen": "200"}
            r = req.get(url, params=params,
                        headers={"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"},
                        timeout=10)
            if r.status_code == 200 and len(r.text) > 50:
                import json
                data = json.loads(r.text)
                if data:
                    rows = []
                    for d in data:
                        try:
                            rows.append({
                                'date': d.get('day', ''),
                                'open': float(d.get('open', 0)),
                                'high': float(d.get('high', 0)),
                                'low': float(d.get('low', 0)),
                                'close': float(d.get('close', 0)),
                                'volume': float(d.get('volume', 0)),
                            })
                        except (ValueError, TypeError):
                            continue
                    if rows:
                        df = pd.DataFrame(rows)
                        df['date'] = pd.to_datetime(df['date'])
                        df = df.sort_values('date').reset_index(drop=True)
                        return df
            return None
        except Exception as e:
            logger.warning(f"新浪K线失败 {code}: {str(e)[:50]}")
        return None

    def _fetch_kline_eastmoney_raw(self, code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        """Eastmoney daily unadjusted bars; amount in yuan, volume in source lots.

        The provider and units must remain attached to the complete snapshot;
        this function never fills a missing amount from price times volume.
        """
        code6 = str(code).zfill(6)
        if code6.startswith(self.SH_PREFIXES):
            market = '1'
        elif code6.startswith(self.SZ_PREFIXES):
            market = '0'
        else:
            return None
        params = {'secid': f'{market}.{code6}', 'fields1': 'f1,f2,f3,f4,f5,f6',
                  'fields2': 'f51,f52,f53,f54,f55,f56,f57', 'klt': '101', 'fqt': '0',
                  'beg': start_date.replace('-', ''), 'end': end_date.replace('-', '')}
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.get('https://push2his.eastmoney.com/api/qt/stock/kline/get',
                                       params=params, timeout=10)
                response.raise_for_status()
                data = response.json().get('data') or {}
            rows = []
            for line in data.get('klines') or []:
                fields = line.split(',')
                if len(fields) != 7:
                    raise ValueError('东方财富日线字段不符合预期')
                rows.append((fields[0], *[float(x) for x in fields[1:]]))
            if not rows:
                return None
            frame = pd.DataFrame(rows, columns=['date', 'open', 'close', 'high', 'low', 'volume', 'amount'])
            frame['date'] = pd.to_datetime(frame['date'], errors='raise')
            return frame.sort_values('date').reset_index(drop=True)
        except Exception as exc:
            logger.warning('东方财富原始日线失败 %s: %s', code6, str(exc)[:100])
            return None

    # ========== 1. A股代码列表（本地缓存加速） ==========

    def _get_all_codes(self) -> list:
        """A股代码列表 — 优先读本地JSON缓存，每天刷新一次"""
        if self._all_codes is not None:
            return self._all_codes

        # A scheduled V5 run needs an observed universe with source and
        # completion time.  The legacy JSON cache intentionally contains only
        # a date and codes, so it is suitable for a reference scan but cannot
        # support a formal point-in-time decision.  When the dedicated V5
        # snapshot is absent, skip that cache once and refresh the roster from
        # its source; if the refresh fails, the final stale-cache fallback
        # still lets the reference briefing run without pretending that the
        # roster is formally eligible.
        scheduled_v5_run = bool(os.environ.get('V5_SCHEDULER_RUN_ID'))

        # Prefer the separately observed, short-lived same-day universe when
        # available. Legacy cache remains a fallback and retains its stale flag.
        # 2026-12-07：下面的远程拉取成功后，只要这条当日快照缺失就顺手补写一份。
        # 否则 prewarm_v5_universe.py 一旦碰上 akshare 抖动（2026-12-07 14:46 与
        # 14:48 连续两次 exit 1），股票池就退化成 codes_cache——那份 JSON 只有
        # date 与 codes，没有 source/observed_at，universe_provenance_reason 会
        # 直接判「缺少可追溯的来源、快照或采集时间」，连影子行都不落库。
        # 补写用的 observed_at 是真实拉取完成时间，不是编出来的时点。
        _snapshot_missing = True
        try:
            from core.trading_calendar import beijing_now
            from core.v5_universe_cache import read_universe
            path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'cache', 'universe_v5.db')
            observed = read_universe(path, as_of=beijing_now())
            if observed:
                self._all_codes = observed['codes']
                self._universe_stale = False
                self._universe_provenance = observed
                _snapshot_missing = False
                self._update_source_status('akshare_codes', True)
                return self._all_codes
        except Exception as exc:
            logger.warning('V5 股票池快照不可用: %s', str(exc)[:100])

        # 从本地缓存读取
        if not scheduled_v5_run:
            cached = self._read_codes_cache()
            if cached:
                self._all_codes = cached
                # 当日缓存才走到这里（_read_codes_cache 默认按当天日期校验），
                # 就新鲜度而言不算过期数据，stale 保持 False。
                self._universe_stale = False
                # 当日缓存里带着采集时间就能还原成可追溯快照（2026-12-07 加）。
                # 超过 30 分钟或字段缺失一律返回 None，照旧熔断——不编造时点。
                # 2026-12-08 审查（MED 降级不可见）：原实现只静默跳过 provenance，
                # 不可追溯时下游 universe_provenance_reason 会熔断但日志里查不到
                # 原因。补一条告警，让「当日缓存但不可追溯」这件事可被定位。
                provenance = self._codes_cache_provenance()
                if provenance:
                    self._universe_provenance = provenance
                else:
                    logger.warning('股票池当日缓存缺少可追溯快照（observed_at 缺失或超 30 分钟），下游将按来源不可追溯熔断')
                self._update_source_status('akshare_codes', True)
                return cached

        # 远程拉取
        for attempt in range(3):
            try:
                import akshare as ak
                df = ak.stock_info_a_code_name()
                codes = []
                # 2026-12-08：把「被剔掉的是什么」记成拆解数字。
                # 起因是股票池在同一周内从 5222 掉到 5031（-3.7%），而快照里只
                # 有结果没有原因，运维只能靠猜。实测拆解：原始名册 5583 只 →
                # 前缀白名单外 360 只（其中 920 开头 358 只属北交所，本就不在
                # 沪深池；302132 / 689009 是漏配前缀，已在本日补齐）→ ST/退市
                # 192 只（ST 108 / *ST 84，其中 190 只 12-07 仍在正常交易，
                # 只是名称被交易所改标 ST）→ 最终 5031 只。
                excluded = {'prefix': 0, 'st': 0, 'empty_name': 0}
                for _, row in df.iterrows():
                    code = str(row['code']).zfill(6)
                    # akshare 2026-12 起把列名从 code_name 改成 name；两种都认。
                    # 名字为空一律剔除：宁可少一只，也不要把 ST/退市票当正常票放进股票池。
                    name = str(row.get('code_name') or row.get('name') or '')
                    if not name:
                        excluded['empty_name'] += 1
                        continue
                    if 'ST' in name or '退' in name:
                        excluded['st'] += 1
                        continue
                    if not (code.startswith(self.SH_PREFIXES) or code.startswith(self.SZ_PREFIXES)):
                        excluded['prefix'] += 1
                        continue
                    codes.append(code)
                logger.info(
                    '股票池名册过滤: 原始 %d 只 → 前缀白名单外 %d / ST或退市 %d / 空名 %d'
                    ' → 保留 %d 只（不含北交所）',
                    len(df), excluded['prefix'], excluded['st'], excluded['empty_name'], len(codes))
                self._all_codes = codes
                self._universe_stale = False
                self._write_codes_cache(codes)
                # 排程运行本来就要留档；当日快照缺失时也要补，理由见上方注释。
                if scheduled_v5_run or _snapshot_missing:
                    try:
                        from core.trading_calendar import beijing_now
                        from core.v5_universe_cache import append_universe
                        observed_at = beijing_now().replace(tzinfo=None)
                        universe_path = os.path.join(
                            os.path.dirname(os.path.dirname(__file__)),
                            'data', 'cache', 'universe_v5.db')
                        snapshot_id = append_universe(
                            universe_path, codes, observed_at=observed_at,
                            source='akshare_stock_info_a_code_name')
                        self._universe_provenance = {
                            'codes': codes, 'observed_at': observed_at,
                            'source': 'akshare_stock_info_a_code_name',
                            'snapshot_id': snapshot_id,
                        }
                    except Exception as exc:
                        # Quotes may still be useful as a reference snapshot,
                        # but formal eligibility must remain closed.
                        logger.warning('V5 股票池快照写入失败: %s', str(exc)[:100])
                self._update_source_status('akshare_codes', True)
                logger.info(f"A股代码列表: {len(codes)} 只")
                return codes
            except Exception as e:
                self._update_source_status('akshare_codes', False, str(e)[:60])
                if attempt < 2:
                    logger.warning(f"代码列表获取失败(将重试第{attempt+2}次): {e}")
                    time.sleep(2)
                else:
                    logger.warning(f"代码列表获取失败(已重试3次): {e}")

        # 最后尝试：读缓存（哪怕过期了也比没有好）
        cached = self._read_codes_cache(ignore_expiry=True)
        if cached:
            logger.warning("使用过期的代码列表缓存（远程获取失败）")
            self._all_codes = cached
            self._universe_stale = True
            return cached
        return []

    def _codes_cache_path(self) -> str:
        return os.path.join(
            os.path.dirname(os.path.dirname(__file__)), 'data', 'cache', 'codes_cache.json'
        )

    def _read_codes_cache(self, ignore_expiry: bool = False) -> Optional[list]:
        """读本地代码列表缓存（默认需当天有效）"""
        path = self._codes_cache_path()
        try:
            if not os.path.exists(path):
                return None
            with open(path, 'r', encoding='utf-8') as f:
                import json as _json
                data = _json.load(f)
            if not ignore_expiry:
                cached_date = data.get('date', '')
                if cached_date != datetime.now().strftime('%Y-%m-%d'):
                    return None  # 过期
            return data.get('codes', [])
        except Exception as e:
            logger.warning(f"代码缓存读取失败: {str(e)[:80]}")
            return None

    def _codes_cache_provenance(self) -> Optional[dict]:
        """把当日 codes_cache 还原成一份可追溯的股票池快照记录。

        2026-12-07 加：prewarm_v5_universe.py 依赖 akshare 名册，碰上抖动就连
        两次 exit 1（当天实测 14:46 与 14:48 各失败一次，109.6 秒 + 107.2 秒），
        股票池于是退化成 codes_cache。那份 JSON 原本只有 date 与 codes，没有
        来源与采集时间，universe_provenance_reason 判「缺少可追溯的来源、快照
        或采集时间」→ 连影子行都不落库。这里只有在缓存**确实是今天采的、且
        不超过 30 分钟**时才还原（与 read_universe 的 max_age_seconds 同值）；
        snapshot_id 用 codes_cache:<iso> 这种可回溯串，source 标成
        codes_cache，跟 universe_v5.db 里的真实快照区分开。
        """
        path = self._codes_cache_path()
        try:
            if not os.path.exists(path):
                return None
            with open(path, 'r', encoding='utf-8') as f:
                import json as _json
                data = _json.load(f)
            raw = data.get('observed_at') or ''
            source = data.get('source') or ''
            codes = data.get('codes') or []
            if not raw or not source:
                # 老格式缓存（只有 date/codes）还原不了时点，直接判不可追溯，
                # 不走异常路径，也不用 warning 污染日志。
                return None
            observed = datetime.fromisoformat(raw)
            now = datetime.now()
            if (observed.date() != now.date() or not source or not codes
                    or not 0 <= (now - observed).total_seconds() <= 1800):
                return None
            return {'codes': codes, 'observed_at': observed, 'source': source,
                    'snapshot_id': 'codes_cache:' + observed.isoformat(timespec='seconds')}
        except Exception as exc:
            logger.warning(f"代码缓存来源还原失败: {str(exc)[:80]}")
            return None

    def _write_codes_cache(self, codes: list):
        """写本地代码列表缓存（含来源与采集时间，供 _codes_cache_provenance 还原）"""
        path = self._codes_cache_path()
        try:
            import json as _json
            now = datetime.now()
            with open(path, 'w', encoding='utf-8') as f:
                _json.dump({
                    'date': now.strftime('%Y-%m-%d'),
                    'codes': codes,
                    'count': len(codes),
                    'observed_at': now.isoformat(timespec='seconds'),
                    'source': 'codes_cache',
                }, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"代码列表缓存写入失败: {e}")

    # ========== 2. 全市场实时行情（腾讯API） ==========

    def _recover_sources(self):
        """每 10 分钟自动恢复所有已熔断数据源，避免网络抖动永久禁用一个源。
        asharehub 系列源除外：它们由配额管理控制（耗尽→跨天重置），
        不能被这里的自动恢复抹掉"配额已用完"的报告标注。"""
        now = time.time()
        if now - self._latest_recovery_time < 600:
            return
        self._latest_recovery_time = now
        asharehub_keys = {'asharehub_moneyflow', 'asharehub_tech_factors',
                          'asharehub_concepts', 'asharehub_financial'}
        for key in self._source_available:
            if key in asharehub_keys:
                continue  # 配额源由 _asharehub_budget_ok 跨天管理
            if not self._source_available[key]:
                self._source_available[key] = True
                logger.info(f"数据源自动恢复: {key}")
        for name, status in self._source_status.items():
            if name in asharehub_keys:
                continue
            if not status['available']:
                status['available'] = True
                status['last_error'] = None
                # 2026-12-08 审查（MED 残留）：degraded 是 available=True 时的
                # 附加标记，恢复必须一并清掉，否则「降级」永远挂在健康表上。
                status['degraded'] = False
                logger.info(f"数据源自动恢复: {status.get('label', name)}")

    # ── ASHareHub 配额管理（跨进程共享 + 线程安全 + 原子账本） ──────────
    # 背景：ASHareHub 免费档日配额 100 次。此前配额计数是进程内存变量，
    # 每个进程（cron/手动/回测）独立从 0 计数，且详评阶段 3 线程并发
    # 下计数竞态 → 实际调用数远超配额 → 服务端 429 → 因子全中性 → 报告"跳过"。
    # 修复（V2，2026-08-07 审查后加强）：
    #   - 配额账本持久化 data/cache/asharehub_quota.json，跨进程共享
    #   - 每次消耗前加跨进程文件锁（msvcrt/fcntl），锁内重读文件再自增，
    #     杜绝"每个进程各自预留到 90 → 合计超 100"的丢失更新
    #   - 写盘用 temp + os.replace 原子替换，避免并发写截断损坏账本
    #   - 节流(0.3s)并入消耗路径，真正生效（此前是死代码从未被调用）

    def _load_asharehub_quota(self):
        """从磁盘加载当日配额账本（仅内存缓存）；跨天则重置"""
        today = datetime.now().strftime('%Y-%m-%d')
        try:
            if os.path.exists(self._asharehub_quota_path):
                with open(self._asharehub_quota_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if data.get('date') == today:
                    self._asharehub_budget_date = today
                    self._asharehub_budget_used = int(data.get('used', 0))
                    return
        except Exception as e:
            logger.warning(f"asharehub配额文件读取失败: {str(e)[:60]}")
        # 跨天或文件损坏：重置内存缓存（不覆写磁盘，等下次消耗时锁内重建）
        self._asharehub_budget_date = today
        self._asharehub_budget_used = 0

    def _read_quota_file(self, today: str = None) -> int:
        """锁内读取配额账本（文件锁已持有），返回今日已用次数（损坏/跨天归零）。

        2026-09-17 T4：today 可由调用方传入，确保与 _write_quota_atomic 使用同一
        日期口径（跨午夜场景读取与写盘不再各取各的"当前日期"）。
        """
        if today is None:
            today = datetime.now().strftime('%Y-%m-%d')
        try:
            if os.path.exists(self._asharehub_quota_path):
                with open(self._asharehub_quota_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if data.get('date') == today:
                    return int(data.get('used', 0))
        except Exception as e:
            # 2026-09-18 审查 P2-7：配额账本读失败若静默归 0 → 可能超发（触发服务端
            # 429 → 因子静默中性化）。这里必须"响一声"，便于事后归因。
            logger.warning(f"配额账本读取失败（按 0 计数，存在超发风险）: {str(e)[:80]}")
        return 0

    def _write_quota_atomic(self, used: int, today: str = None):
        """原子写配额账本：temp 文件 + os.replace（账本文件不持有句柄，可被替换）。

        2026-09-17 T4：today 由调用方在进入函数时计算并传入，锁内不再重新取当前
        时间 —— 否则 23:59 发起、00:01 写盘的请求会把账本日期写成次日，与读取时
        的日期口径不一致导致跨午夜配额错乱/重复计数。today 缺省时回退到当前日期
        （兼容其他调用点）。

        2026-09-23（交接单 A2）：**向后兼容地**追加两个元数据字段
          · `owner`    —— 谁在消耗（`set_quota_owner()` 注入，默认 unknown）
          · `last_ts`  —— 最后一次成功自增的本地时间（分钟级）
        读取方（`_read_quota_file` 返回 int、`prefetch_asharehub` / `daily_job`
        直接 json.load 后取 'used'）全部按 `dict.get(k, default)` 容错，
        追加字段不改变任何既有签名与语义。
        """
        if today is None:
            today = datetime.now().strftime('%Y-%m-%d')
        tmp_path = self._asharehub_quota_path + '.tmp'
        payload = {
            'date': today,
            'used': used,
            'owner': getattr(self, '_quota_owner', 'unknown'),
            'last_ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
        }
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(payload, f)
            os.replace(tmp_path, self._asharehub_quota_path)
        except Exception as e:
            logger.warning(f"asharehub配额文件写入失败: {str(e)[:60]}")

    def _consume_asharehub_quota(self) -> bool:
        """跨进程原子消耗一次配额（独立锁文件 + 锁内重读 + 原子写回）。

        返回 True=消耗成功；False=配额已满（90/100 预留余量）。
        调用方必须先持有 self._asharehub_lock（线程锁），保证进程内串行。

        设计：用独立的 .lock 文件做跨进程互斥（Windows msvcrt / POSIX fcntl），
        账本文件本身通过 temp+os.replace 原子替换。锁文件句柄常驻但不被替换，
        避免 Windows 上 os.replace 无法覆盖已打开文件的限制。
        """
        # 2026-09-17 T4：进入函数即固定 today，作为读取与写盘的统一年份口径，
        # 锁内不再各自 datetime.now()——杜绝 23:59 发起、00:01 写盘把账本日期写成
        # 次日导致的跨午夜配额错乱。
        today = datetime.now().strftime('%Y-%m-%d')
        path = self._asharehub_quota_path
        lock_path = path + '.lock'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                # 锁文件必须至少 1 字节才能加锁（Windows msvcrt 要求）
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b'{}')
                # 跨进程文件锁
                if os.name == 'nt':
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    used = self._read_quota_file(today)
                    if used >= self._asharehub_budget - self.ASHAREHUB_RESERVE:
                        # 配额已满：同步内存缓存 + 标记源状态（报告显示原因）
                        self._asharehub_budget_used = used
                        self._mark_asharehub_quota_exhausted()
                        return False
                    used += 1
                    self._write_quota_atomic(used, today)
                    self._asharehub_budget_used = used
                    self._asharehub_budget_date = today
                    return True
                finally:
                    if os.name == 'nt':
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except Exception as e:
            # 文件锁不可用（如只读盘）：降级为内存计数。
            # 注意：调用方 _asharehub_budget_ok 已持线程锁，这里不能再
            # with self._asharehub_lock（非重入锁会死锁），直接改内存即可。
            # 2026-09-17 T3：此前静默 warning，多进程会超发配额（各进程独立内存
            # 计数互不可见）。升级为 error 并标记 lock_degraded=True，便于调用方/
            # 健康报告感知"配额计数已不可靠"。
            logger.error(f"asharehub配额文件锁失败(降级内存计数,多进程可能超发): {str(e)[:60]}")
            self._asharehub_lock_degraded = True
            today = datetime.now().strftime('%Y-%m-%d')
            if self._asharehub_budget_date != today:
                self._asharehub_budget_date = today
                self._asharehub_budget_used = 0
            if self._asharehub_budget_used >= self._asharehub_budget - self.ASHAREHUB_RESERVE:
                # 降级模式配额耗尽也标记源状态，避免 4 个 wrapper 对 200 股各
                # 调一次 budget_ok 都走完整重试 → 800 条 warning + 240s 空转
                self._mark_asharehub_quota_exhausted()
                return False
            self._asharehub_budget_used += 1
            return True

    def quota_remaining(self, extra_floor: int = 0) -> int:
        """当日**可用于消耗**的剩余次数（只读，不消耗、不写盘）。

        2026-09-23（交接单 A5 决策）：供预取脚本按剩余额度动态推导批大小 ——
        而不是用固定的 `--limit 30` 去撞闸门。计算：
            remaining = budget − ASHAREHUB_RESERVE − used − extra_floor
        · `extra_floor` 用于给生产 eod 预留（交易日传 `ASHAREHUB_PROD_FLOOR`）；
        · 返回负数时按 0 处理。
        """
        try:
            used = self._read_quota_file()
        except Exception:
            used = 0
        return max(0, int(self._asharehub_budget) - self.ASHAREHUB_RESERVE
                   - int(used) - max(0, int(extra_floor)))

    def set_quota_owner(self, owner: str):
        """注入配额账本归属标识（2026-09-23 交接单 A2）。

        调用方在启动时声明自己是谁（如 'eod:short' / 'backtest:run#104' /
        'prefetch'），写入账本 `owner` 字段并在闸门命中文案中回显 —— 使
        "当日额度被谁吃光" 可在简报首屏直接归因（此前只能靠文件 mtime 反推）。
        仅影响文案与账本元数据，不改变配额计数语义。
        """
        if owner:
            self._quota_owner = str(owner)[:60]

    def _mark_asharehub_quota_exhausted(self):
        """配额耗尽：**按源价值分级**熔断 + _source_status 报告标注

        文案口径（2026-09-16 P2-3）：必须说明是**本地安全闸门**而非服务端配额。
        真实闸门 = budget - ASHAREHUB_RESERVE，默认 90/100；原文案写
        "日配额已用完(100次/天)"会让人误判为服务端 429 限流，从而去查上游状态。

        2026-09-23（交接单 A3）：原实现把 4 个源**一起**置 False —— 把"预算耗尽"
        这一个事件复用成"源故障"。但四源价值差异极大（concepts→hot_theme **0.55**；
        tech 0.02；moneyflow 0.01；financial 0）。现改为：
          - **保留 `asharehub_concepts` 可用**：它依赖 7 天 TTL 的预取缓存，
            缓存命中即可继续供 hot_theme（0.55），实时调用仍被预算闸门挡住
            （`_asharehub_budget_ok` 返回 False）→ 既保住主导因子，又不超配额；
          - 低价值源（moneyflow/tech/financial，合计权重 0.03）照旧熔断，
            维持原有"避免 4 wrapper × 200 股 warning 刷屏 + 空转"的防抖意图
            （闸门快路径已进一步消除空转，见 `_asharehub_gate_hit_date`）。
        """
        keys = ('asharehub_moneyflow', 'asharehub_tech_factors',
                'asharehub_financial')
        gate = self._asharehub_budget - self.ASHAREHUB_RESERVE
        # 防御：本方法可能被 `DataEngine.__new__` 构造的轻量对象调用
        # （既有测试 test_quota_message_timezone_20260916 即如此）→ 全部用
        # getattr 兜底，不得假设 __init__ 已执行。
        # 2026-09-23（独立验证者发现的不一致边角加固）：**两个日期必须同时落定为
        # 今天** —— 若只写 gate_hit_date 而 budget_date 仍是 ''，下一次
        # `_asharehub_budget_ok()` 会先命中"跨天重置"分支把 gate_hit_date 清掉并
        # 复活 4 个源 → 快路径失效（0.3s×N 空转回归）。当前该状态在生产不可达
        # （`_consume_asharehub_quota` 成功路径已置 budget_date），此处按无条件赋值
        # 加固，杜绝该状态下的"复活"。
        _today = datetime.now().strftime('%Y-%m-%d')
        self._asharehub_budget_date = _today
        self._asharehub_gate_hit_date = _today
        owner = getattr(self, '_quota_owner', 'unknown')
        msg = (f'AShareHub 已达本地安全闸门({gate}/{self._asharehub_budget}，'
               f'预留 {self.ASHAREHUB_RESERVE} 次)；本日额度由 {owner} 消耗'
               f'（账本 owner 字段可归因），低价值源降为中性；'
               f'概念板块(→hot_theme 0.55)仍走预取缓存')
        if not getattr(self, '_quota_gate_warned', False):
            self._quota_gate_warned = True
            logger.warning(msg)
        for k in keys:
            self._source_available[k] = False
            if hasattr(self, '_source_status'):
                self._update_source_status(k, False, msg)
        # concepts 保持可用（仅缓存可服务）：显式标注原因，便于健康报告区分
        # "预算受限" 与 "源故障"；文案保留闸门数字（便于按预算变化核对）
        if hasattr(self, '_source_status'):
            self._update_source_status(
                'asharehub_concepts', True,
                f'AShareHub 已达本地安全闸门({gate}/{self._asharehub_budget})，'
                f'预算受限：概念板块仅预取缓存可用（本日额度由 {owner} 耗尽）')

    def _asharehub_budget_ok(self) -> bool:
        """检查 ASHareHub 日配额是否还有余额，消耗一次。

        线程锁（进程内串行）+ 跨进程文件锁（原子账本）。
        配额耗尽时同步标记 _source_available + _source_status，报告可显示原因。

        2026-09-23 三处加固（交接单 R1 / A3 / A4 / A7-②）：
          · **R1 配额冻结**：`_quota_frozen=True`（回测/离线路径）→ 立即返回 False，
            不读盘、不写盘、不节流、不标记源状态。这覆盖全部 ASHareHub 系 key
            （含 akshare_north_flow 及未来新增），且不受 `_recover_sources` 影响 ——
            修掉了旧做法"只置 4 个 asharehub_* + akshare_north_flow 会被 10 分钟
            自动恢复翻回 True"的假保护。
          · **闸门快路径**：当日已命中闸门 → 直接 False，**跳过 0.3s 节流与读盘**。
            原实现每次调用都要先 sleep 0.3s（节流在锁内）→ 闸门命中后
            4 wrapper × 200 股 ≈ 240s 纯空转；现在只有真正会发起请求的调用才节流。
          · 跨天重置语义不变（由既有分支恢复源状态与计数）。
        """
        with self._asharehub_lock:
            if self._quota_frozen:
                return False
            today = datetime.now().strftime('%Y-%m-%d')
            if self._asharehub_budget_date != today:
                # 跨天重置：恢复 asharehub 源状态（配额恢复）
                self._asharehub_budget_date = today
                self._asharehub_budget_used = 0
                self._asharehub_gate_hit_date = ''
                self._quota_gate_warned = False
                for k in ('asharehub_moneyflow', 'asharehub_tech_factors',
                          'asharehub_concepts', 'asharehub_financial'):
                    self._source_available[k] = True
                    if hasattr(self, '_source_status'):
                        self._update_source_status(k, True)
            # 闸门快路径：本日已确认耗尽 → 立即失败（不节流/不读盘/不重复告警）
            if self._asharehub_gate_hit_date == today:
                return False
            # 节流：两次调用间隔不少于 0.3s（此前 _rate_limit_asharehub 是
            # 死代码从未被调用，节流从未生效；并入此处真正生效）
            elapsed = time.time() - self._last_asharehub_call
            if elapsed < 0.3:
                time.sleep(0.3 - elapsed)
            self._last_asharehub_call = time.time()
            return self._consume_asharehub_quota()

    # ========== 2b. 实时行情备用源（新浪批量） ==========

    def _fetch_sina_quotes(self, batch, received_at=None):
        """新浪批量行情，作为腾讯整批失败时的唯一备用路径。

        背景（2026-12-08）：全市场行情此前只有 qt.gtimg.cn 一个源，某一批两次重试
        都失败时那 400 只直接消失，覆盖率跌破 0.8 就会被 fresh_quotes 熔断，
        整次尾盘退化成参考简报。实测 hq.sinajs.cn 批量接口 800 只 / 0.46s 可用。

        字段位（逗号分隔，34 段，实测 2026-12-08）：
          f[0] 名称 / f[1] 今开 / f[2] 昨收 / f[3] 现价 / f[4] 最高 / f[5] 最低
          f[6] 买一价 / f[7] 卖一价 / f[8] 成交量(股) / f[9] 成交额(元)
          f[10] 买一量 / f[20] 卖一量 / f[30] 日期(YYYY-MM-DD) / f[31] 时间(HH:MM:SS)

        单位口径（实测 600000 与 000001 双样本）：新浪成交量是「股」，腾讯是「手」，
        比值恒为 0.01 → 这里必须 ÷100 才能与腾讯同口径，否则 risk_filter 的
        min_amount / 换手类判据全部放大 100 倍。成交额两源都是元，直接取用。

        明确不伪造的字段：volume_ratio / turnover / pe / pb / 市值 —— 新浪批量接口
        没有这些，一律 None（下游按「缺失 → 让渡或熔断」处理，不回填 0）。
        volume_ratio 缺失会让 selected_quote_trade_reason 判「盘口不可验证」，
        这是有意的降级：宁可出参考简报，也不拿编出来的量比去下单。
        """
        from core.trading_calendar import beijing_now
        if received_at is None:
            received_at = beijing_now().isoformat()
        symbols = ['sh' + c if c.startswith(self.SH_PREFIXES) else 'sz' + c for c in batch]
        rows = []
        try:
            resp = _session.get(
                'http://hq.sinajs.cn/list=' + ','.join(symbols),
                timeout=15,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
                    # 新浪行情接口要求带上 chenk 或 referer，否则 403。
                    'Referer': 'https://finance.sina.com.cn',
                },
            )
            resp.encoding = 'gbk'
        except Exception as exc:
            self._update_source_status('sina_quote', False, str(exc)[:100])
            logger.warning('新浪备用行情请求失败: %s', str(exc)[:60])
            return rows
        for line in resp.text.strip().split('\n'):
            if '"' not in line or '=' not in line:
                continue
            try:
                raw = line.split('"')[1].split(',')
            except IndexError:
                continue
            if len(raw) < 32:
                continue
            # 停牌票返回全 0 或空串，价格 <=0 直接丢（与腾讯分支同口径）。
            price = self._safe_float(raw[3])
            if price <= 0:
                continue
            code6 = line.split('=')[0].strip().replace('var hq_str_', '').strip()[2:]
            pre_close = self._safe_float(raw[2])
            quote_time = ''
            if raw[30] and raw[31]:
                quote_time = raw[30].replace('-', '') + raw[31].replace(':', '')
            rows.append({
                'code': code6,
                'name': raw[0],
                'price': price,
                'quote_time': quote_time,
                'quote_received_at': received_at,
                'bid1_price': self._safe_float_opt(raw[6]),
                'bid1_qty_raw': self._safe_float_opt(raw[10]),
                'ask1_price': self._safe_float_opt(raw[7]),
                'ask1_qty_raw': self._safe_float_opt(raw[20]),
                'pct_chg': round((price - pre_close) / pre_close * 100, 2) if pre_close > 0 else None,
                'pre_close': pre_close,
                'open': self._safe_float(raw[1]),
                'high': self._safe_float(raw[4]),
                'low': self._safe_float(raw[5]),
                # 新浪 f[8] 是股，腾讯口径是手 → ÷100 对齐（实测比值 0.0100000）
                'volume': self._safe_float(raw[8]) / 100.0,
                'amount': self._safe_float(raw[9]),
                'turnover': None,
                'volume_ratio': None,
                'pe': None,
                'pb': None,
                'total_market_cap': None,
                'circulating_market_cap': None,
            })
        self._update_source_status('sina_quote', bool(rows),
                                   None if rows else '返回空列表')
        return rows

    def get_all_quotes(self) -> pd.DataFrame:
        """全市场实时行情快照 — 腾讯API，每批200只，失败自动重试一次"""
        self._recover_sources()
        cache_key = f"quotes_{datetime.now().strftime('%Y-%m-%d_%H:%M')}"
        if cache_key in self.cache:
            # 2026-12-08 审查（MED 共享可变）：写入处（:1470 冷路径与模块级缓存
            # 命中路径）都返回副本，只有这里把缓存对象直接交出去 —— 调用方改一列
            # 就会污染同分钟的其他调用。统一返回副本。
            return self.cache[cache_key].copy()
        # 模块级二级缓存（跨 DataEngine 实例共享，见下方写入处说明）
        if cache_key in _QUOTES_CACHE:
            cached_df = _QUOTES_CACHE[cache_key]
            self.cache[cache_key] = cached_df
            return cached_df.copy()

        codes = self._get_all_codes()
        if not codes:
            return pd.DataFrame()

        results = []
        sina_batches = 0  # 走新浪备用源补回的批次计数（用于源状态与日志）
        from core.trading_calendar import beijing_now
        # 性能（2026-09-06）：批大小 200 → 400。实测腾讯单请求 400 只与 200 只
        # 耗时相同（~0.28s），批次间 0.1s 节流次数由 26 次降为 13 次，
        # 每次全市场拉取省约 4s（端到端实测 sleep 占 8.1s → ~4s）
        batch_size = 400
        total = len(codes)

        for i in range(0, total, batch_size):
            batch = codes[i:i+batch_size]
            t_codes = ['sh' + c if c.startswith(self.SH_PREFIXES) else 'sz' + c for c in batch]

            time.sleep(0.1)  # 腾讯不封IP，保留少量间隔
            tencent_ok = False
            for attempt in range(2):
                try:
                    r = _session.get(f"http://qt.gtimg.cn/q={','.join(t_codes)}", timeout=15)
                    r.encoding = 'gbk'
                    received_at = beijing_now().isoformat()
                    batch_results = []
                    for line in r.text.strip().split('\n'):
                        if '~' not in line:
                            continue
                        fields = line.split('"')[1].split('~')
                        if len(fields) < 40:
                            continue
                        code6 = line.split('=')[0].strip().replace('v_', '').replace('"', '')[2:]
                        price = self._safe_float(fields[3])
                        if price <= 0:
                            continue
                        pre_close = self._safe_float(fields[4])
                        batch_results.append({
                            'code': code6, 'name': fields[1], 'price': price,
                            # 腾讯行情字段 30 为源行情时间（北京时间）；保留原值，
                            # 下游必须验证，不能用接收时间冒充行情时间。
                            'quote_time': fields[30],
                            'quote_received_at': received_at,
                            # 保留源始盘口数量；单位尚未独立验证，禁止直接视为股数。
                            'bid1_price': self._safe_float_opt(fields[9]),
                            'bid1_qty_raw': self._safe_float_opt(fields[10]),
                            'ask1_price': self._safe_float_opt(fields[19]),
                            'ask1_qty_raw': self._safe_float_opt(fields[20]),
                            # 2026-09-22 修复（缺陷排查 P2-3 · 契约 B）：
                            # `pre_close` 缺失/为 0 时原实现回落到 0.0，把"涨幅未知"
                            # 伪装成"零涨幅"→ 涨停硬过滤（risk_filter 的
                            # `pct_chg >= 板宽×0.98`）与追高惩罚同时失效，该股可能在
                            # 涨停价被"买入"（回测收益虚高）。缺失一律 None，
                            # 下游已按"非有限 → 按缺失"加固。
                            'pct_chg': round((price - pre_close) / pre_close * 100, 2)
                            if pre_close > 0 else None,
                            'pre_close': pre_close,
                            'open': self._safe_float(fields[5]),
                            'high': self._safe_float(fields[33]),
                            'low': self._safe_float(fields[34]),
                            'volume': self._safe_float(fields[6]),
                            # 腾讯 fields[37] 成交额单位是万元，统一转为元
                            # （risk_filter min_amount 按元比较，此前单位错位导致
                            #   全市场股票都触发"成交额不足" penalty=0.5 → 分数被 ×0.75）
                            'amount': self._safe_float(fields[37]) * 10000,
                            # 2026-09-22 修复（P1-14 · 契约 B）：换手率缺失 → None，
                            # 不再伪装成 0.0（消费端已按"非有限→缺失"加固）。
                            'turnover': self._safe_float_opt(fields[38]),
                            # Missing volume ratio is unknown, not a measured 1.0.
                            'volume_ratio': self._positive_float_opt(fields[49]) if len(fields) > 49 else None,
                            # 2026-09-22 修复（P1-14 · 契约 B）：PE/PB 缺失 → None
                            # （与 total_market_cap 同口径）。负值属业务语义
                            # （PE<0 亏损股 / PB<0），不是缺失，原样保留。
                            # 副作用修复：snapshot_valuation_daily 的 `pe_raw is None`
                            # 缺失率告警此前永不触发（_safe_float 把缺失折成 0.0）。
                            'pe': self._safe_float_opt(fields[39]),
                            'pb': self._safe_float_opt(fields[46]) if len(fields) > 46 else None,
                            # 腾讯市值字段单位是亿元，统一转为元（与 factor_library 的
                            # calc_fundamental_score "mcap: 总市值（元）" 文档一致；此前
                            # 亿级数值永远过不了 >1000亿 阈值，大市值加分死代码）
                            'total_market_cap': self._safe_float(fields[45]) * 1e8 if len(fields) > 45 and self._safe_float(fields[45]) > 0 else None,
                            'circulating_market_cap': self._safe_float(fields[44]) * 1e8 if len(fields) > 44 and self._safe_float(fields[44]) > 0 else None,
                        })
                    results.extend(batch_results)
                    tencent_ok = True
                    break  # 仅完整解析成功后合并，避免失败重试产生重复股票
                except Exception as e:
                    if attempt == 0:
                        logger.warning(f"腾讯批次{i}失败(将重试): {str(e)[:60]}")
                        time.sleep(1.0)
                    else:
                        logger.warning(f"腾讯批次{i}重试仍失败: {str(e)[:60]}")

            # 2026-12-08：腾讯这一批两次都挂了 → 走新浪备用源补回这一批。
            # 只补失败批，不改变正常路径；补回来的行 volume_ratio/turnover/pe/pb
            # 均为 None，下游按「缺失 → 让渡或降级为参考简报」处理。
            if not tencent_ok:
                fallback_rows = self._fetch_sina_quotes(batch)
                if fallback_rows:
                    results.extend(fallback_rows)
                    sina_batches += 1
                    logger.warning(f"腾讯批次{i}改用新浪备用源补回 {len(fallback_rows)} 只")
                else:
                    logger.error(f"腾讯批次{i}与新浪备用源均失败，本批 {len(batch)} 只缺席")

            if (i // batch_size) % 5 == 0:
                logger.info(f"  行情进度: {min(100, (i+batch_size)*100//total)}% ({len(results)}只)")

        if not results:
            # 2026-12-08 审查（MED 元数据丢失）：空帧也要带 attrs，否则下游
            # universe_provenance_reason / 证据链拿到的是「没有任何来源说明的
            # 空表」，无法区分「全市场一只都没取到」与「根本没调用」。
            _empty = pd.DataFrame()
            _empty.attrs['expected_codes'] = total
            _empty.attrs['universe_stale'] = getattr(self, '_universe_stale', None)
            _prov = getattr(self, '_universe_provenance', None)
            if _prov:
                _empty.attrs['universe_snapshot_id'] = _prov['snapshot_id']
                _empty.attrs['universe_observed_at'] = _prov['observed_at'].isoformat()
                _empty.attrs['universe_source'] = _prov['source']
            return _empty
        df = pd.DataFrame(results)
        df.attrs['expected_codes'] = total
        df.attrs['universe_stale'] = getattr(self, '_universe_stale', None)
        provenance = getattr(self, '_universe_provenance', None)
        if provenance:
            df.attrs['universe_snapshot_id'] = provenance['snapshot_id']
            df.attrs['universe_observed_at'] = provenance['observed_at'].isoformat()
            df.attrs['universe_source'] = provenance['source']
            # Keep the complete requested roster separate from the rows that
            # the quote provider actually returned.  This lets downstream
            # evidence persist a partial response and calculate coverage
            # instead of mislabelling the response rows as the full universe.
            df.attrs['universe_codes'] = tuple(provenance['codes'])
        df.attrs['universe_description'] = '沪深候选范围；不含北交所，ST/退市按当前名称过滤'
        self.cache[cache_key] = df
        # 性能（2026-09-06）：模块级共享。短线与长线策略各自持有独立
        # DataEngine 实例，实例内 TTL 缓存不共享 → 同一分钟内全市场 5213 只
        # 被拉取两次（各约 7s）。改为模块级二级缓存（同样按分钟失效，
        # 数据陈旧 ≤1 分钟，与单实例行为一致）
        _QUOTES_CACHE[cache_key] = df
        # 2026-12-08 审查（HIGH 溯源失真）：把「这一帧到底由谁供数」挂在 attrs 上，
        # 让 collect_intraday_quotes 之类落库方能如实记录来源，而不是一律写
        # tencent_quote（新浪那几批没有量比/换手/PE/PB，事后无从解释）。
        df.attrs['provider_mix'] = ('sina_quote' if sina_batches and sina_batches * batch_size >= len(results)
                                    else ('mixed' if sina_batches else 'tencent_quote'))
        if sina_batches:
            # 2026-12-08 审查（HIGH 误报主源正常）：原实现在这里无条件登记
            # tencent_quote 成功，即使整批都由新浪备用源补回，健康表上看不出
            # 「今天是备用源在供数、量比/换手/估值全缺」。改为降级登记。
            self._update_source_status(
                'tencent_quote', True,
                '降级: %d 批由新浪备用源补回' % sina_batches)
        else:
            self._update_source_status('tencent_quote', True)
        if sina_batches:
            # 有批次走了备用源：行情仍然可用，但要让人知道「这一天不是单源」。
            logger.warning(f"全市场行情: {len(df)} 只股票（其中 {sina_batches} 批来自新浪备用源，缺量比/换手/估值字段）")
        else:
            logger.info(f"全市场行情: {len(df)} 只股票")
        return df.copy()

    # ========== 3. 个股K线（mootdx → Sina → baostock 三源回退） ==========

    @staticmethod
    def _required_kline_date(end_date):
        """Latest completed market day required for an unadjusted daily series."""
        from core.trading_calendar import beijing_now, last_trading_day_readonly, is_trading_day_readonly
        now = beijing_now()
        requested = min(pd.Timestamp(end_date).date(), now.date())
        # A same-day daily bar is incomplete before the close.  Intraday data
        # must come from a separately timestamped quote, not a completed bar.
        if requested == now.date() and now.hour < 15:
            requested -= timedelta(days=1)
        if is_trading_day_readonly(requested) is None:
            return None
        return last_trading_day_readonly(requested)

    def get_kline(self, code: str, start_date: str = None,
                  end_date: str = None, adjust: str = 'none',
                  require_provenance: bool = False,
                  cache_only: bool = False) -> pd.DataFrame:
        """
        个股历史K线（含本地缓存）

        数据源优先级（参考 a-stock-data V3.2）：
          1. mootdx (TCP 通达信) — 永不封IP，~0.01s/只
          2. 新浪HTTP — ~0.2s/只，40x快于baostock
          3. baostock — ~8s/只，降级备用

        adjust 参数（2026-08-13 加，复权口径统一）：
          - 'none'（默认）：不复权原始价。策略评分路径用——缓存存原始价，
            详评 200 只快速拉取，短线 T+1 收益从实盘买入价算，不跨除权日没问题。
          - 'qfq'：前复权。仅供 tracker.update_outcomes 回填用——绕开 raw 缓存，
            直接 baostock adjustflag='2' 拉前复权价，不读不写缓存（避免污染
            raw 缓存口径）。除权日价差不失真。
          - 'hfq'：后复权。备用（baostock adjustflag='1'，同旧降级路径）。

        返回字段: date,open,high,low,close,volume,amount
        含 pct_chg 和技术指标

        缓存残缺检测（2026-08-12 修，§34）：缓存命中后比较返回行数 vs 期望行数，
        残缺超过阈值 → 缓存不可信，fall through 去 mootdx 补抓。
        背景：之前缓存的 K 线可能只存了零散几天（mootdx offset/cron 间隔/停牌等），
        导致 tracker.update_outcomes 拿到 K 线缺月 → T+N 找到的"下一交易日"实际
        是几周后的某天，污染 outcome 统计。
        """
        if start_date is None:
            start_date = (datetime.now() - timedelta(days=200)).strftime('%Y-%m-%d')
        if end_date is None:
            end_date = datetime.now().strftime('%Y-%m-%d')

        # 复权路径：qfq/hfq 绕开 raw 缓存，直接 baostock（mootdx/新浪无复权参数）
        if cache_only and not require_provenance:
            raise ValueError('cache_only 仅用于带来源的正式日线')
        if adjust in ('qfq', 'hfq'):
            if require_provenance:
                raise ValueError('正式路径仅接受可核验的不复权行情')
            return self._fetch_kline_baostock(code, start_date, end_date,
                                              adjustflag='2' if adjust == 'qfq' else '1',
                                              use_cache=False)

        required = self._required_kline_date(end_date)
        if required is None:
            logger.warning('交易日历不可用，无法验证 %s 日线新鲜度', code)
            return pd.DataFrame()

        # The cache and the upstream APIs can contain an unfinished daily bar.
        # Never let it enter indicators or get written back as a completed bar.
        end_date = min(pd.Timestamp(end_date).date(), required).isoformat()

        def fresh(frame):
            if frame is None or frame.empty or 'date' not in frame:
                return False
            dates = pd.to_datetime(frame['date'], errors='coerce').dropna()
            return not dates.empty and required in set(dates.dt.date)

        def verified(frame):
            if not fresh(frame):
                return False
            if not require_provenance:
                return True
            columns = ['open', 'high', 'low', 'close', 'volume']
            if not set(columns) <= set(frame.columns):
                return False
            values = frame[columns].apply(pd.to_numeric, errors='coerce')
            if values.isna().any().any() or not np.isfinite(values.to_numpy()).all():
                return False
            return bool((values[['open', 'high', 'low', 'close']] > 0).all().all() and
                        (values['volume'] >= 0).all() and
                        (values['high'] >= values[['open', 'close', 'low']].max(axis=1)).all() and
                        (values['low'] <= values[['open', 'close', 'high']].min(axis=1)).all() and
                        not pd.to_datetime(frame['date']).duplicated().any())

        def annotate(frame, source):
            from core.trading_calendar import beijing_now
            from core.v5_kline_cache import append_snapshot
            observed = beijing_now()
            snapshot_id = append_snapshot(self._v5_kline_cache_path, code, frame,
                                          source=source, retrieved_at=observed,
                                          required_date=required)
            from core.v5_kline_cache import SOURCE_UNITS
            volume_unit, amount_unit = SOURCE_UNITS.get(
                source, ('source_native_unknown', 'source_native_unknown'))
            # 2026-12-08 审查（MED 缺键）：data_quality_monitor 要求
            # v5_provenance['return_reference'] == 'provider_preclose' 才算可验证，
            # 这里原来根本没写这个键 → 冷路径拿到的 K 线永远「不可验证」。
            # 与 core/v5_kline_cache.py:174 同一判据：preclose 齐全才是供应商原始值。
            _has_preclose = ('preclose' in frame.columns and
                             pd.to_numeric(frame['preclose'], errors='coerce').notna().all())
            frame.attrs['v5_provenance'] = {'source': source,
                'retrieved_at': observed.isoformat(), 'adjustment': 'none',
                'required_date': required.isoformat(), 'snapshot_id': snapshot_id,
                'volume_unit': volume_unit, 'amount_unit': amount_unit,
                'return_reference': ('provider_preclose' if _has_preclose
                                     else 'unverified_previous_row_close')}
            return frame

        def bounded(frame):
            if frame is None or frame.empty or 'date' not in frame:
                return frame
            dates = pd.to_datetime(frame['date'], errors='coerce')
            return frame.loc[(dates >= pd.Timestamp(start_date)) &
                             (dates <= pd.Timestamp(end_date))].copy()

        if require_provenance:
            from core.trading_calendar import beijing_now
            from core.v5_kline_cache import read_snapshot
            for cache_source in ('baostock', 'eastmoney'):
                try:
                    v5_cached = read_snapshot(
                        self._v5_kline_cache_path, code, as_of=beijing_now(),
                        required_date=required, start_date=start_date,
                        source=cache_source)
                    if verified(v5_cached) and len(v5_cached) >= 20:
                        return self._calc_kline_indicators(v5_cached)
                except (OSError, ValueError, sqlite3.Error) as e:
                    logger.warning('V5 日线快照读取失败 %s/%s: %s', code,
                                   cache_source, e)
            if cache_only:
                return pd.DataFrame()

        # 1. 先读缓存
        # 注意：检测"整体连续性"需往前多拉一段（缺口可能落在窗口起点附近/之外）。
        # 查询范围 = [start_date - 60 天, end_date]，检测完整缓存断档，再裁切回原窗口。
        _probe_start = (pd.Timestamp(start_date) - pd.Timedelta(days=60)).strftime('%Y-%m-%d')
        # 历史缓存没有来源/复权标记，不能提升为可验证数据。
        cached = None if require_provenance else self._get_kline_from_cache(code, _probe_start, end_date)
        if cached is not None and not cached.empty and not fresh(cached):
            logger.warning('K线缓存过期 %s，要求覆盖 %s', code, required)
            cached = None
        if cached is not None and not cached.empty:
            # 缓存残缺检测：完整缓存内相邻交易日间隔 > 8 个工作日 → 视为残缺
            # （缺口），fall through 到 mootdx 补抓。这比行数比例更准：
            #  - 短窗口（几天）行数少是正常，但相邻间隔能暴露"中间缺了一整段"
            #  - 停牌会形成长间隔，但 outcome 计算本来就需要完整交易日序列，
            #    残缺的缓存不该被直接使用（置 None 由 tracker 处理）
            # 修复（2026-09-06）：原用自然日间隔 >7 天，A股国庆/春节长假（8-11
            # 自然日）必然误报"残缺"导致全市场重抓。改为按工作日间隔计算
            # （np.busday_count 排除周末，需 datetime64[D] 输入），阈值 10 个
            # 工作日：A股休市最长约 9 个工作日（国庆中秋极端调休），不引入
            # 节假日历的前提下取 10 不会误报；而"缓存零散缺段"的真实缺口
            # 通常达数周~数月，仍能稳定检出。
            # 注意：裁切回原窗口前先检测。若检测通过，仅返回原窗口数据。
            dates_sorted = cached['date'].sort_values().reset_index(drop=True)
            if len(dates_sorted) >= 2:
                _dv = dates_sorted.values.astype('datetime64[D]')
                bday_gaps = np.busday_count(_dv[:-1], _dv[1:])
                max_gap = int(bday_gaps.max()) if bday_gaps.size else 0
                if max_gap > 10:
                    logger.warning(
                        f"K线缓存残缺 {code}: 缓存 {len(cached)} 行（探测范围 {_probe_start}~{end_date}），"
                        f"最大相邻间隔 {max_gap} 个工作日，fall through 重抓 mootdx"
                    )
                    # 不 return，继续走 mootdx → 缓存会被 mootdx 实际结果覆写
                else:
                    # 检测通过 → 裁切回原窗口返回
                    window = cached[(cached['date'] >= pd.Timestamp(start_date)) &
                                    (cached['date'] <= pd.Timestamp(end_date))]
                    if not window.empty:
                        return self._ensure_kline_indicators(window)
                    # 窗口内无数据（缓存有更早/更晚的数据但窗口空）→ fall through
                    logger.warning(
                        f"K线缓存 {code} 窗口 [{start_date}~{end_date}] 无数据，fall through 重抓 mootdx"
                    )
            else:
                # 单行缓存无法判断间隔 → 裁切回窗口，若空则 fall through
                window = cached[(cached['date'] >= pd.Timestamp(start_date)) &
                                (cached['date'] <= pd.Timestamp(end_date))]
                if not window.empty:
                    return self._ensure_kline_indicators(window)

        # 2. mootdx (TCP 通达信，最快，永不封IP)
        if require_provenance:
            df = bounded(self._fetch_kline_eastmoney_raw(code, start_date, end_date))
            if verified(df):
                return annotate(self._calc_kline_indicators(df), 'eastmoney')
        df = bounded(self._fetch_kline_mootdx(code, start_date, end_date))
        if verified(df):
            if not require_provenance:
                self._save_kline_to_cache(code, df)
            self._update_source_status('mootdx_kline', True)
            # 计算技术指标
            df = self._calc_kline_indicators(df)
            return annotate(df, 'mootdx') if require_provenance else df

        # 3. 新浪K线（HTTP，快）
        df = bounded(self._fetch_kline_sina(code, start_date, end_date))
        if verified(df):
            if not require_provenance:
                self._save_kline_to_cache(code, df)
            df = self._calc_kline_indicators(df)
            return annotate(df, 'sina') if require_provenance else df

        # 4. 降级：baostock（慢，~8s）
        df = bounded(self._fetch_kline_baostock(code, start_date, end_date,
                                                adjustflag='3', use_cache=False))
        if verified(df):
            if not require_provenance:
                self._save_kline_to_cache(code, df)
            return annotate(df, 'baostock') if require_provenance else df
        logger.warning('K线无新鲜数据 %s，要求覆盖 %s', code, required)
        return pd.DataFrame()

    def _fetch_kline_baostock(self, code: str, start_date: str, end_date: str,
                              adjustflag: str = '1', use_cache: bool = False) -> pd.DataFrame:
        """baostock 日K线拉取（2026-08-13 抽出复权专用路径）

        adjustflag: '1'=后复权 '2'=前复权 '3'=不复权
        use_cache: True=写回 raw 缓存（仅限 adjustflag='3' 不复权）；
                   False（默认）=不读不写缓存（qfq/hfq 专用，避免污染 raw 缓存口径；
                   ⚠️ 缓存表无复权列，任何复权价写缓存都会污染口径）
        """
        if use_cache and adjustflag != '3':
            raise ValueError('复权行情不能写入未标记复权类型的原始行情缓存')
        code6 = str(code).zfill(6)
        bs_code = f"sh.{code6}" if code6.startswith(self.SH_PREFIXES) else f"sz.{code6}"

        logged_in = False
        try:
            import baostock as bs
            from core.baostock_rows import read_complete_rows
            login = bs.login()
            if login.error_code != '0':
                raise RuntimeError(f'BaoStock 登录失败：{login.error_msg}')
            logged_in = True
            # 2026-12-08 审查（HIGH 除权参考价）：四个日线源里只有 baostock 原生提供
            # preclose，此前查询列把它漏掉了 → 冷路径永远写
            # return_reference=unverified_previous_row_close，而
            # data_quality_monitor.recommendation_kline_reason 要求
            # provider_preclose 才算可验证 → 尾盘 require_provenance 的推荐
            # 100% 被判「不可验证」。补上这一列是唯一能自证的口径。
            rs = bs.query_history_k_data_plus(
                bs_code, 'date,open,high,low,close,volume,amount,preclose',
                start_date=start_date, end_date=end_date,
                frequency='d', adjustflag=adjustflag)
            data = read_complete_rows(rs)

            if data:
                df = pd.DataFrame(data, columns=['date', 'open', 'high', 'low',
                                                  'close', 'volume', 'amount',
                                                  'preclose'])
                df['date'] = pd.to_datetime(df['date'])
                for c in ['open', 'high', 'low', 'close', 'volume', 'amount',
                          'preclose']:
                    df[c] = pd.to_numeric(df[c], errors='coerce')
                # 空串/0 是供应商「当日未定除权参考价」的表达，不是 0 元参考价；
                # 保留 NaN 让 annotate 诚实降级为 unverified，绝不填充。
                df.loc[df['preclose'] <= 0, 'preclose'] = np.nan
                df = df.sort_values('date').reset_index(drop=True)
                if use_cache:
                    self._save_kline_to_cache(code, df)
                self._update_source_status('baostock_kline', True)
                return self._calc_kline_indicators(df)
        except Exception as e:
            logger.warning(f"baostock K线失败 {code}: {str(e)[:60]}")
            self._update_source_status('baostock_kline', False, str(e))
        finally:
            if logged_in:
                try:
                    bs.logout()
                except Exception:
                    logger.warning('baostock logout 失败')
        return pd.DataFrame()

    def _calc_kline_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """为K线DataFrame计算常用技术指标"""
        if df.empty:
            return df
        close = pd.to_numeric(df['close'], errors='coerce')
        reference = (pd.to_numeric(df['preclose'], errors='coerce')
                     if 'preclose' in df else pd.Series(np.nan, index=df.index))
        verified_reference = (reference.notna().all() and np.isfinite(reference).all()
                              and (reference > 0).all())
        if verified_reference:
            daily_return = close / reference - 1
            # A synthetic continuous index preserves provider-declared daily
            # returns across ex-right/ex-dividend reference-price changes while
            # retaining raw OHLC for execution and reporting.
            factor_close = (1 + daily_return).cumprod() * 100
            df['pct_chg'] = daily_return * 100
            df['factor_close'] = factor_close
        else:
            df['pct_chg'] = close.pct_change() * 100
            df['factor_close'] = close
        # 计算常用技术指标
        df['ma5'] = df['factor_close'].rolling(5).mean()
        df['ma10'] = df['factor_close'].rolling(10).mean()
        df['ma20'] = df['factor_close'].rolling(20).mean()
        # 量比（相对5日均量）
        df['avg_volume_5'] = df['volume'].rolling(5).mean()
        df['volume_ratio'] = df['volume'].fillna(1) / df['avg_volume_5'].replace(0, np.nan)
        # 2026-12-08 审查（MED 伪造 1.0）：缺失量比填 1 等于宣称「量能正常」，与
        # 同文件 get_all_quotes 明示的「缺失→None 不回填」契约相反，也让 rank 里
        # 缺数据的票拿到中位名次。保留 NaN，由 scoring_model 判中性并让渡权重。
        # （rolling(5) 的前 4 根同样是 NaN，不再被填成 1.0。）
        return df

    def _ensure_kline_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """确保 K 线已补算技术指标；幂等（指标列已存在则跳过），不改变
        _calc_kline_indicators 的计算逻辑。

        用途：统一 get_kline 的所有返回路径（含缓存命中路径），避免同一 DataFrame
        在冷热缓存下出现列集不一致（缺陷3 修复：缓存命中路径原先直接返回 window，
        缺 pct_chg/ma5/ma10/ma20/avg_volume_5/volume_ratio）。缓存表本身只存 8 个
        原始列，故命中路径必须在此补算。
        """
        if df is None or df.empty:
            return df
        _indicator_cols = {'pct_chg', 'factor_close', 'ma5', 'ma10', 'ma20',
                           'avg_volume_5', 'volume_ratio'}
        if _indicator_cols.issubset(set(df.columns)):
            # 2026-12-08 审查（MED）：原判据只看「列在不在」。上游若把指标列建成
            # 全 NaN（例如复权价 factor_close 算不出来、或缓存写入了占位列），
            # 这里会直接放行，下游 ma20 / volume_ratio 一路拿 NaN 当有效因子值。
            # 补一条：列在但关键列全空 → 视为没算过，强制重算。
            if df['ma5'].notna().any() and df['volume_ratio'].notna().any():
                return df
        return self._calc_kline_indicators(df)

    # ========== 4. 基本面财务快照（mootdx） ==========

    def get_financial_snapshot(self, code: str) -> Dict:
        """
        获取个股最新季报财务快照（mootdx finance 37字段）

        来源：a-stock-data §6.1 mootdx finance
        返回: {eps, roe, profit, income, bvps, ...} 关键字段
              空字典表示数据不可用
        """
        code6 = str(code).zfill(6)
        # 先读缓存
        cached = self._get_fin_from_cache(code6)
        if cached:
            return cached

        try:
            client = self._get_mootdx_client()

            fin = client.finance(symbol=code6)
            if fin is not None and not fin.empty:
                data = fin.iloc[-1].to_dict() if len(fin) > 0 else {}
                # mootdx 列名为中文拼音：jinglirun=净利润, zhuyingshouru=主营收入,
                # zongguben=总股本, jingzichan=净资产, meigujingzichan=每股净资产
                # 2026-12-08 审查（MED · NaN 穿透 / 契约 B）：原五行 float(x or 0)
                # 拦不住 NaN —— nan 是 truthy，nan or 0 仍是 nan，脏值会一路流进
                # ROE/EPS 因子与 is_finite 判定，把「取不到」伪装成有效读数。
                # 改走 _safe_float_opt：缺失/非有限 → None（落库为 NULL），
                # 负值（净利润亏损、净资产为负）属业务语义，原样保留。
                profit_val = self._safe_float_opt(data.get('jinglirun'))
                income_val = self._safe_float_opt(data.get('zhuyingshouru'))
                bvps_val = self._safe_float_opt(data.get('meigujingzichan'))
                total_shares = self._positive_float_opt(data.get('zongguben'))
                net_assets = self._positive_float_opt(data.get('jingzichan'))
                # 计算 EPS 和 ROE：分母缺失时不编造 0，直接留 None
                eps_val = (profit_val / total_shares
                           if profit_val is not None and total_shares else None)
                roe_val = (profit_val / net_assets * 100
                           if profit_val is not None and net_assets else None)
                # 2026-12-08 审查（HIGH 3 · report_date 恒为 '0'）：
                # 原写法 str(fin.iloc[-1].name)[:7] 取的是**行索引名**。实测
                # mootdx finance 返回 shape (1, 37)、index 为 RangeIndex，
                # 于是 .name == 0 → report_date 永远 '0'；而 (code, report_date)
                # 是 fin_cache 主键，结果一票只占一行、ORDER BY report_date DESC
                # 失效、季报更替完全看不出。真实报告期在 updated_date 列
                # （int YYYYMMDD，实测 600519 = 20261031）。
                report_date = self._parse_mootdx_report_date(data.get('updated_date'))
                result = {
                    'eps': (round(eps_val, 4) if eps_val is not None else None),
                    'roe': (round(roe_val, 2) if roe_val is not None else None),
                    'profit': profit_val,
                    'income': income_val,
                    'bvps': bvps_val,
                    'total_shares': total_shares,
                    'report_date': report_date,
                }
                # 写入缓存（含 fetched_at，供 TTL 判定）
                if not report_date:
                    # 报告期未知就不落库：report_date 是主键的一部分，写 '' 会让
                    # 该票各期财务挤在同一行，并与 _init_db 里「report_date='' 视为
                    # 脏行刷成 1970 时间戳」的迁移互相打架。只返回内存结果，
                    # 下次调用重新回源（换来的是可追溯的报告期，不是静默错位）。
                    logger.warning(
                        "财务快照缺报告期，跳过落库 %s: updated_date=%r",
                        code, data.get('updated_date'))
                    return result
                conn = None
                try:
                    import sqlite3
                    _now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    conn = sqlite3.connect(self._kline_cache_path)
                    conn.execute(
                        "INSERT OR REPLACE INTO fin_cache "
                        "(code,report_date,eps,roe,profit,income,bvps,fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (code6, result['report_date'], result['eps'], result['roe'],
                         result['profit'], result['income'], result['bvps'], _now)
                    )
                    conn.commit()
                except Exception as e:
                    logger.warning(f"fin_cache写入失败 {code}: {str(e)[:80]}")
                finally:
                    if conn:
                        conn.close()
                return result
        except Exception as e:
            logger.warning(f"财务快照失败 {code}: {str(e)[:50]}")
        return {}

    def _get_fin_from_cache(self, code: str) -> Optional[Dict]:
        """从SQLite缓存读取财务数据（带 TTL）。

        2026-09-17 T1：读取时比对 fetched_at，超过 _fin_cache_ttl_days 视为过期
        → 返回 None 触发回源重查（新季报发布后基本面/估值因子不再永久陈旧）。
        仅作用于"最新快照"缓存；fundamentals_history（point-in-time）不受影响。
        """
        try:
            # 性能（2026-09-06）：复用线程级只读连接（见 _get_read_conn）
            conn = self._get_read_conn(self._kline_cache_path)
            cursor = conn.execute(
                "SELECT eps,roe,profit,income,bvps,report_date,fetched_at FROM fin_cache "
                "WHERE code=? ORDER BY report_date DESC LIMIT 1", (code,)
            )
            row = cursor.fetchone()
            # 2026-12-08 审查（MED）：原判据只看 row[0]（eps）。写库端修好 NaN 穿透后
            # eps 可能诚实地为 NULL（如净利润缺失），若仍以 eps 非空当作「缓存有效」，
            # 这些票每次调用都会回源重查，白白烧配额。改为「任一财务字段有值即可用」。
            if row and any(v is not None for v in row[:5]):
                fetched_at = row[6]
                if fetched_at:
                    try:
                        age = (datetime.now() - datetime.strptime(fetched_at, '%Y-%m-%d %H:%M:%S')).days
                    except Exception:
                        # 2026-09-18 审查补充：解析失败按不过期处理（避免误回源），
                        # 但必须告警——静默容忍会让写库端的格式 bug 永远不被发现
                        logger.warning(
                            f"fin_cache.fetched_at 格式异常(按不过期处理): {code} "
                            f"raw={str(fetched_at)[:30]}")
                        age = 0  # 解析失败按不过期处理，避免误回源
                    if age > self._fin_cache_ttl_days:
                        logger.info(
                            f"fin_cache 过期({age}天>{self._fin_cache_ttl_days}天) → 回源重查 {code}")
                        return None
                # 与写入端同口径（契约 B）：缺失留 None，不折叠成 0。
                # 否则 fin_cache 里 NULL 的 roe 会在下游变成「ROE=0 的股票」，
                # calc_fundamental_score 对 roe=0 与 roe=None 虽都走回退分支，
                # 但 scoring_model:320 的 is_finite 判据会把 0 当有效覆盖，
                # 于是「无数据」被算成「有数据」。
                return {
                    'eps': self._safe_float_opt(row[0]),
                    'roe': self._safe_float_opt(row[1]),
                    'profit': self._safe_float_opt(row[2]),
                    'income': self._safe_float_opt(row[3]),
                    'bvps': self._safe_float_opt(row[4]),
                    'report_date': str(row[5] or ''),
                }
        except Exception as e:
            logger.warning(f"fin_cache读取失败 {code}: {str(e)[:80]}")
            return None
        return None
    # ========== 5. 技术指标快捷版 ==========

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_technical_summary(self, code: str) -> dict:
        """获取个股技术面摘要（基于日线缓存，非全市场横向 RPS）。

        2026-12-08 审查（MED 死代码 / 伪造中性值）：全仓已无调用点（原调用方随
        短线策略改用 factor_library 后删除），保留是给脚本手工排查用。两处必须
        说清楚的事实：① 这里的 rps_20 是「20 日涨幅百分数」，不是横截面 RPS 分位，
        名字有误导；② 无 K 线时原来返回 rps_20=50 / macd_score=50，等于把「没数据」
        冒充成「中性」。改为 None，让调用方看得见缺失。
        """
        kline = self.get_kline(code, start_date=(datetime.now()-timedelta(days=200)).strftime('%Y-%m-%d'))
        if kline.empty or len(kline) < 20:
            return {'rps_20': None, 'macd_score': None, 'ma_bias': None,
                    'price_above_ma5': None, 'price_above_ma20': None,
                    'ma_status': 'unknown'}

        close = kline['close']

        # MACD
        exp1 = close.ewm(span=12, adjust=False).mean()
        exp2 = close.ewm(span=26, adjust=False).mean()
        dif = exp1 - exp2
        dea = dif.ewm(span=9, adjust=False).mean()

        last_dif = dif.iloc[-1]
        last_dea = dea.iloc[-1]
        prev_dif = dif.iloc[-2] if len(dif) > 1 else last_dif

        if prev_dif < last_dea and last_dif > last_dea:
            macd_score = 80
        elif last_dif > last_dea:
            macd_score = 65
        else:
            macd_score = 35

        # 20日涨幅（模拟RPS，实际RPS需要全市场比较）
        rps_20 = (close.iloc[-1] / close.iloc[-20] - 1) * 100

        # 均线状态
        ma5 = close.iloc[-1] / kline['ma5'].iloc[-1] - 1 if not kline['ma5'].isna().iloc[-1] else 0
        ma20 = close.iloc[-1] / kline['ma20'].iloc[-1] - 1 if not kline['ma20'].isna().iloc[-1] else 0

        return {
            'rps_20': rps_20,
            'macd_score': macd_score,
            'ma_bias': round(ma20 * 100, 2),
            'price_above_ma5': ma5 > -0.01,
            'price_above_ma20': ma20 > -0.01,
            'ma_status': ('多头' if ma5 > -0.01 and ma20 > -0.01
                          else ('空头' if ma5 <= -0.01 and ma20 <= -0.01 else '纠缠')),
        }
    # 数据源级别的熔断标志，各 endpoint 独立，互不影响
    _source_available = {
        'big_deal': True,         # stock_fund_flow_big_deal — 东财大单
        'ths_fund_flow': True,    # stock_fund_flow_individual — 同花顺全市场资金流（通）
        # 键名 2026-09-03 统一为 akshare_north_flow，与 _source_status 对齐
        # （此前此处为 'north_flow'，两个字典键名不一致，恢复/报告无法对应同一数据源）
        'akshare_north_flow': True, # northbound_holdings — 北向（asharehub/通）
        'lockup': True,
        'asharehub_moneyflow': True, # AShareHub个股资金流（独立熔断）
        'asharehub_tech_factors': True, # AShareHub技术因子（独立熔断）
        'asharehub_concepts': True,    # AShareHub概念板块（独立熔断）
        'asharehub_financial': True,   # AShareHub财务指标（独立熔断）
    }

    def get_main_fund_accumulated(self, code: str, days: int = 10,
                                  skip_asharehub: bool = False) -> Optional[float]:
        """
        主力资金近N日累计 — 多源回退链：
        1. AShareHub moneyflow（优先，独立熔断，skip_asharehub=True 时跳过）
        2. 大单交易汇总（今日大单净流向，最快，缓存685只）
        3. 同花顺全市场资金流排行（全量5189只，独立熔断）

        skip_asharehub=True 用于配额保护：策略层只给 top N 候选股调 AShareHub，
        其余直接走 big_deal + 同花顺回退，不消耗日配额。
        """
        # 源1: AShareHub moneyflow（优先，独立熔断，可跳过）
        if not skip_asharehub:
            result = self._get_capital_flow_asharehub(code)
            if result is not None:
                return result

        # 源2: 大单交易汇总（内存缓存，毫秒级）
        result = self._get_capital_flow_big_deal(code)
        if result is not None:
            return result

        # 源3: 同花顺全市场资金流（一次性拉取5189只，独立熔断）
        if self._source_available.get('ths_fund_flow', True):
            result = self._get_ths_fund_flow(code)
            if result is not None:
                return result

        return None

    def _register_asharehub_failure(self, key: str, err: str):
        """稳定性（2026-09-06 迭代）：熔断分级。

        原实现：任何一次异常（网络抖动、脏响应 float('--')、JSON 解析失败）
        都立即把整个 asharehub 子源熔断，且 _recover_sources 不恢复 asharehub 键
        → 一个坏票让该源当天剩余全部候选股失效、因子全中性。
        现分级：
          - 致命错误（认证失败/配额 429/_key 无效）→ 立即熔断；
          - 瞬态/脏数据错误 → 连续 >= threshold 次才熔断；成功一次即清零计数。
        """
        fatal_pat = ('401', '403', 'invalid token', 'unauthorized', '429')
        err_low = str(err).lower()
        if any(p in err_low for p in fatal_pat):
            self._source_available[key] = False
            self._update_source_status(key, False, f'致命错误熔断: {str(err)[:60]}')
            return
        cnt = self._asharehub_fail_counts.get(key, 0) + 1
        self._asharehub_fail_counts[key] = cnt
        if cnt >= self._asharehub_fail_threshold:
            logger.warning(f"asharehub源 {key} 连续失败 {cnt} 次 → 熔断")
            self._source_available[key] = False
            self._update_source_status(key, False, f'连续失败{cnt}次熔断: {str(err)[:50]}')

    def _register_asharehub_success(self, key: str):
        self._asharehub_fail_counts[key] = 0

    def _get_asharehub_client(self):
        """获取 AShareHub 客户端——线程级实例（2026-09-07 回访修复）。

        修复：双检锁（2026-09-06）只保证"只创建一个实例"，但 3 线程池内
        并发调用 client.moneyflow/technical_factors 等 HTTP 方法时并未
        串行化，共享 session 会被多线程交错使用。改为 threading.local
        每线程一个实例（HTTP 客户端轻量，3 线程 = 3 个会话；配额账本
        独立于客户端实例，不受影响）。
        """
        client = getattr(_thread_local, 'asharehub_client', None)
        if client is None:
            with self._client_init_lock:
                client = getattr(_thread_local, 'asharehub_client', None)
                if client is None:
                    from asharehub import AShareHub
                    client = AShareHub(
                        api_key=os.environ.get('ASHAREHUB_API_KEY', ''),
                        version='v2'
                    )
                    _thread_local.asharehub_client = client
        return client

    def _get_mootdx_client(self):
        """获取 mootdx 客户端——线程级实例（2026-09-07 回访修复）。

        同 _get_asharehub_client：mootdx TCP 客户端非线程安全（代码注释
        自认），双检锁只防重创建、不防并发使用。改为每线程独立 TCP 连接。
        """
        client = getattr(_thread_local, 'mootdx_client', None)
        if client is None:
            with self._client_init_lock:
                client = getattr(_thread_local, 'mootdx_client', None)
                if client is None:
                    from mootdx.quotes import Quotes
                    client = Quotes.factory(market='std')
                    _thread_local.mootdx_client = client
        return client

    def _get_capital_flow_asharehub(self, code: str) -> Optional[float]:
        """AShareHub 个股资金流（按订单规模），独立熔断

        返回个股当日主力净流入（元），与 big_deal / ths_fund_flow 互不影响。
        """
        if not self._source_available.get('asharehub_moneyflow', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.moneyflow(symbol=symbol, limit=1)
            if df is not None and not df.empty:
                # net_mf_amount 单位为万元，转为元
                net_amount_yuan = float(df.iloc[0]['net_mf_amount']) * 10000
                if abs(net_amount_yuan) > 0:
                    self._register_asharehub_success('asharehub_moneyflow')
                    return net_amount_yuan
            return None
        except Exception as e:
            logger.warning(f"asharehub资金流失败 {code}: {str(e)[:60]}")
            # 熔断分级（2026-09-06 迭代）：单次瞬时/脏数据错误不再整源熔断
            self._register_asharehub_failure('asharehub_moneyflow', str(e))
        return None

    def get_technical_factors_asharehub(self, code: str) -> Optional[dict]:
        """AShareHub 预计算技术因子，独立熔断

        返回最新一日的 MACD/RSI 等因子，用于双源技术评分校验。
        与 K 线自算技术分互不影响。
        """
        # 非交易日预取缓存优先（technical 低频，7 天新鲜）
        if not self._prefetch_mode:
            cached = self._read_asharehub_prefetch('tech_factors', str(code).zfill(6), max_age_days=7)
            if cached is not None:
                return cached
        if not self._source_available.get('asharehub_tech_factors', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.technical_factors(symbol=symbol, limit=1)
            if df is not None and not df.empty:
                # 2026-10-29 同款 bug 修复（与 get_financial_indicators 一致）：
                # SDK `limit` 参数实测不生效（technical_factors 返回 1642 行全量），
                # 且返回**倒序**（trade_date 最新在前：20261029→…）。原 `row = df.iloc[-1]`
                # 取到的是**最旧一期**（600176 实测 macd_dif=0.322 vs 最新 -3.035）
                # ——get_technical_factors_asharehub 同样长期返回旧技术因子。
                # 修复：有 trade_date 列则按日期排序取最新一期；无该列
                # （测试 fixture 兼容）回退 iloc[-1] 原语义。
                if 'trade_date' in df.columns:
                    df = df.sort_values('trade_date')
                    row = df.iloc[-1]
                else:
                    row = df.iloc[-1]

                # 2026-09-22 修复（缺陷排查 P1-36 · 契约 B/E）：原实现对每个字段用
                # `float(row.get(k, 0))` / `float(row.get(k, 50))` 兜底 ——
                # 当上游**整列缺失**（schema 漂移）时，`Series.get` 返回默认值，
                # 于是 0/50 都变成"有限值"→ `_is_shell_tech_record` 判定为"非壳" →
                # 记录被写入缓存并借 7 天 TTL 长期驻留；消费端读到的 0/50 恰是
                # "空头 -10 / RSI 中性"，得 ~40 分而非中性 50（2026-09-16 P0-1
                # 事故的同构复现）。现改为：列缺失 → None，值非有限 → None，
                # 使壳记录防线对"列漂移"同样有效（并在预取侧触发占比告警）。
                def _tv(_k):
                    if _k not in row.index:
                        return None
                    return row.get(_k)     # sanitize_nan 会把 NaN/±Inf 归一为 None

                # 2026-09-16 P1-3：出口统一走 sanitize_nan，把 NaN/±Inf 归一为 None，
                # 使 live 路径与「写缓存(sanitize_nan) → 读缓存(json.loads)」的形态
                # 完全等价。此前 live 返回 NaN、缓存返回 None，同一份数据两条路径
                # 消费行为不一致（NaN 在比较中恒 False，静默落入 else 分支）。
                return sanitize_nan({
                    'macd_dif': _tv('macd_dif'),
                    'macd_dea': _tv('macd_dea'),
                    'macd': _tv('macd'),
                    'rsi_6': _tv('rsi_6'),
                    'rsi_12': _tv('rsi_12'),
                    'rsi_24': _tv('rsi_24'),
                    'close_hfq': _tv('close_hfq'),
                    'cci': _tv('cci'),
                })
            return None
        except Exception as e:
            logger.warning(f"asharehub技术因子失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_tech_factors', str(e))
        return None

    def get_concept_members(self, code: str) -> Optional[list]:
        """AShareHub 个股所属概念板块列表，独立熔断

        返回概念标识列表（BK 概念指数代码，如 BK1722.DC），用于 hot_theme 评分
        的概念数量计数（calc_hot_theme_score 只 len() 不关心可读名）。
        失败时不影响同花顺强势股 / 东财板块归属。
        """
        # 非交易日预取缓存优先（concepts 低频，7 天新鲜）
        # 注意：预取缓存存的是 {'names': [...]} 包装结构，读回时解包还原成 list
        if not self._prefetch_mode:
            cached = self._read_asharehub_prefetch('concepts', str(code).zfill(6), max_age_days=7)
            if cached is not None:
                names = cached.get('names') if isinstance(cached, dict) else cached
                # 2026-09-22 修复（缺陷排查 P2-9）：命中缓存但内容为空列表时，
                # 原实现 `return names if names else None` **在缓存分支内直接返回**
                # → 7 天 TTL 内恒 None，不会 fall through 到实时 API（静默失效模式）。
                # 现改为仅在非空时返回，否则继续走实时分支。
                if names:
                    return names
        if not self._source_available.get('asharehub_concepts', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            # 2026-08-17 修复：con_symbol 才是"查该股票所属概念"的参数。
            # 原用 symbol=股票代码 是查"股票代码作为概念指数"的成分股 → 恒空 DataFrame，
            # 导致 concept_names 恒 None → hot_theme 恒 65（50基准+15板块顶格，缺概念加分）。
            # 返回列: trade_date/symbol/con_symbol/name — symbol 列才是概念指数代码(BK)，
            # name 列是股票自身名称（同名重复），所以按 symbol 去重取概念数。
            df = client.concept_members(con_symbol=symbol, limit=200)
            if df is not None and not df.empty:
                # 返回含历史多日快照（实测单只 4681 行），取最新 trade_date 当日去重
                if 'trade_date' in df.columns:
                    latest = df['trade_date'].dropna().max()
                    if pd.isna(latest):
                        logger.warning(f"asharehub概念板块 {code}: trade_date 全为空，跳过去重取全部 symbol")
                        latest = None
                    else:
                        df = df[df['trade_date'] == latest]
                # 概念代码列：symbol（BKxxx.DC），回退 con_name/name 兼容（name 是股票名，仅兜底）
                if 'symbol' in df.columns:
                    names = df['symbol'].dropna().unique().tolist()
                else:
                    name_col = 'con_name' if 'con_name' in df.columns else 'name'
                    names = df[name_col].dropna().unique().tolist()
                return names if names else None
            return None
        except Exception as e:
            logger.warning(f"asharehub概念板块失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_concepts', str(e))
        return None

    def get_financial_indicators(self, code: str) -> Optional[dict]:
        """AShareHub 核心财务指标，独立熔断

        返回最新一期的 EPS/ROE/ROA/毛利率等，用于长线策略基本面评分。
        失败时回退到 baostock / mootdx 财务数据。
        """
        # 非交易日预取缓存优先（财务季度级低频，14 天新鲜）
        if not self._prefetch_mode:
            cached = self._read_asharehub_prefetch('financial', str(code).zfill(6), max_age_days=14)
            if cached is not None:
                return cached
        if not self._source_available.get('asharehub_financial', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.financial_indicators(symbol=symbol, limit=1)
            if df is not None and not df.empty:
                # 2026-10-29 实测修复：SDK `limit` 参数实测不生效（limit=1/6 均返回
                # 全量历史，600176 实测 58 行，最新在前）。原 `row = df.iloc[-1]`
                # 取到的是**最旧一期**（600176 实测=2012-06-30，eps=0.1164/roe=2.94）
                # ——即 get_financial_indicators 长期返回 10+ 年前的财务数据。
                # 修复：有 end_date 列则按报告期排序取最新一期；无该列
                # （测试 fixture 兼容）回退 iloc[-1] 原语义。
                if 'end_date' in df.columns:
                    df = df.sort_values('end_date')
                    row = df.iloc[-1]
                else:
                    row = df.iloc[-1]

                # 2026-09-22 修复（第二轮回归 P2-5 · 契约 B/E）：原实现
                # `float(row.get(k, 0))` 把"字段缺失/非有限"折叠成 0 ——
                # 实证：EPS/ROE 全空的响应会产出 11 个 0.0（eps=0、roe=0），
                # 0 是**合法业务值**（亏损/微利），无法与"无数据"区分。
                # 消费端 `long_term` 用 `roe is None` 判缺失 → 永不触发；
                # `factor_library` 的 roe>=5 加分、pe<0 罚分全部落空。
                # 处理：列缺失或非有限 → None（ sanitize_nan 同口径），
                # 与同文件 technical_factors 的 _tv 修复一致。
                def _fv(_k):
                    if _k not in row.index:
                        return None
                    v = row.get(_k)
                    try:
                        f = float(v)
                    except (TypeError, ValueError):
                        return None
                    return f if math.isfinite(f) else None

                out = {
                    'eps': _fv('eps'),
                    'roe': _fv('roe'),
                    'roe_waa': _fv('roe_waa'),
                    'roa': _fv('roa'),
                    # 2026-10-29 单位脏修复：gross_margin 实测返回绝对额
                    # （600176=787068249 元级），grossprofit_margin 才是比率
                    # （29.55）。提案 P-20261021-01 确认消费端零引用 gross_margin
                    # （全库 grep 仅生产端+测试 fixture），故双键并存：
                    # gross_margin 保留兼容旧消费者（值已修复为比率），
                    # grossprofit_margin 为标准键供新代码使用。
                    'gross_margin': _fv('grossprofit_margin'),
                    'grossprofit_margin': _fv('grossprofit_margin'),
                    'netprofit_margin': _fv('netprofit_margin'),
                    'debt_to_assets': _fv('debt_to_assets'),
                    'bps': _fv('bps'),
                    'ocfps': _fv('ocfps'),
                    'basic_eps_yoy': _fv('basic_eps_yoy'),
                    'netprofit_yoy': _fv('netprofit_yoy'),
                }
                # 全为 None = 上游返回空壳（无有效财务字段）→ 按失败处理，
                # 不产出"看似有数据实为全缺"的 dict（同 tech_factors 壳记录防线）。
                if all(v is None for v in out.values()):
                    logger.warning(f"asharehub财务指标 {code}: 全字段为空（壳响应）→ 按失败处理")
                    return None
                return out
            return None
        except Exception as e:
            logger.warning(f"asharehub财务指标失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_financial', str(e))
        return None

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_financial_indicators_history(self, code: str, periods: int = 6) -> Optional[list]:
        """ASHareHub 财务指标多期历史序列（2026-10-29 新增，P-20261021-01）。

        提案实测发现 SDK `limit` 参数不生效（返回全量历史，最新在前），
        本方法直接取全量并按 end_date 升序返回最近 periods 期列表，
        供 F-Score 改善项 / 成长稳定性 std / SUE / Accruals 趋势等
        需跨期对比的因子使用。

        返回：[{...单期dict（与 get_financial_indicators 同字段）+ 'end_date'}, ...]
        按报告期升序（最旧在前），periods 截取最近 N 期。失败返回 None。
        """
        # 非交易日预取缓存优先（财务季度级低频）
        if not self._prefetch_mode:
            cached = self._read_asharehub_prefetch('financial', str(code).zfill(6), max_age_days=14)
            if cached is not None:
                # 缓存只有单期（get_financial_indicators 写入），回退单期列表
                if isinstance(cached, dict):
                    # 2026-10-29 maker-checker 审查（REJECT 轮1）：缓存分支返回的
                    # 单期 dict 缺 'end_date' 键，而 API 分支（下方）对每行补了
                    # d['end_date'] —— 消费端读 d['end_date'] 时缓存路径 KeyError、
                    # API 路径正常，两条路径形状不一致。修复：缓存分支同样补
                    # 'end_date'（缓存里没有该字段时填 ''），与 API 分支对齐。
                    if 'end_date' not in cached:
                        cached = dict(cached)
                        cached['end_date'] = ''
                    return [cached]
                return cached
        if not self._source_available.get('asharehub_financial', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.financial_indicators(symbol=symbol, limit=1)
            if df is not None and not df.empty:
                if 'end_date' not in df.columns:
                    logger.warning(f"asharehub财务历史 {code}: 响应无 end_date 列 → 无法分期，按单期处理")
                    row = df.iloc[-1]
                    # 2026-10-29 maker-checker 审查（REJECT 轮2）：本兜底分支返回的
                    # 单期 dict 同样缺 'end_date' 键——方法内三条路径形状不一致
                    # （cache 分支已补 / API 正常路径补 / 本兜底路径缺）。消费端读
                    # d['end_date'] 时本路径 KeyError。修复：与其余分支对齐补 ''。
                    d = self._fin_row_to_dict(row)
                    d['end_date'] = ''
                    return [d]
                df = df.sort_values('end_date')
                recent = df.tail(periods)
                rows = []
                for _, r in recent.iterrows():
                    d = self._fin_row_to_dict(r)
                    d['end_date'] = str(r.get('end_date', ''))
                    rows.append(d)
                return rows
            return None
        except Exception as e:
            logger.warning(f"asharehub财务历史失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_financial', str(e))
        return None

    @staticmethod
    def _fin_row_to_dict(row) -> dict:
        """把 financial_indicators 的一行转成统一 dict（2026-10-29 抽取，供单期/多期共用）。

        与 get_financial_indicators 的 _fv 同口径：列缺失/非有限 → None。
        """
        def _fv(_k):
            if _k not in row.index:
                return None
            v = row.get(_k)
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None
        return {
            'eps': _fv('eps'),
            'roe': _fv('roe'),
            'roe_waa': _fv('roe_waa'),
            'roa': _fv('roa'),
            'gross_margin': _fv('grossprofit_margin'),
            'grossprofit_margin': _fv('grossprofit_margin'),
            'netprofit_margin': _fv('netprofit_margin'),
            'debt_to_assets': _fv('debt_to_assets'),
            'bps': _fv('bps'),
            'ocfps': _fv('ocfps'),
            'basic_eps_yoy': _fv('basic_eps_yoy'),
            'netprofit_yoy': _fv('netprofit_yoy'),
        }

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_disclosure_date(self, code: str, start_date: str = None,
                            end_date: str = None) -> Optional[list]:
        """ASHareHub 财报披露日期（2026-10-29 新增，P-20261021-01）。

        返回计划/实际披露日期列表（Q3 财报窗口事件驱动用）。
        Args:
            code: 6 位代码
            start_date/end_date: YYYYMMDD 过滤窗口（可选）
        返回：list[dict]（symbol/ann_date/end_date/pre_date/actual_date/modify_date）
              或 None（失败）。SDK 返回 DataFrame，转成记录列表。
        """
        if not self._source_available.get('asharehub_financial', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.disclosure_date(symbol=symbol,
                                        start_date=start_date, end_date=end_date)
            if df is not None and not df.empty:
                return df.to_dict('records')
            return None
        except Exception as e:
            logger.warning(f"asharehub披露日期失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_financial', str(e))
        return None

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_forecast(self, code: str, period: str = None) -> Optional[list]:
        """ASHareHub 业绩预告（2026-10-29 新增，P-20261021-01）。

        返回 profit warning / guidance 列表（SUE 升级路径 2 事件驱动用）。
        Args:
            code: 6 位代码
            period: 报告期 YYYYMMDD（可选）
        返回：list[dict]（symbol/ann_date/end_date/type/p_change_min/p_change_max/
               net_profit_min/net_profit_max/summary）或 None（失败）。
        """
        if not self._source_available.get('asharehub_financial', True):
            return None
        if not self._asharehub_budget_ok():
            return None
        try:
            client = self._get_asharehub_client()
            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            df = client.forecast(symbol=symbol, period=period)
            if df is not None and not df.empty:
                return df.to_dict('records')
            return None
        except Exception as e:
            logger.warning(f"asharehub业绩预告失败 {code}: {str(e)[:60]}")
            self._register_asharehub_failure('asharehub_financial', str(e))
        return None

    def _get_ths_fund_flow(self, code: str) -> Optional[float]:
        """
        同花顺全市场资金流排行，一次性拉取并缓存。
        从 '主力净流入' 列提取个股当日主力资金净额。
        """
        if not self._source_available.get('ths_fund_flow', True):
            return None
        try:
            if not hasattr(self, '_ths_fund_flow_cache') or self._ths_fund_flow_cache is None:
                self._ths_fund_flow_cache = {}
                import akshare as ak
                df = ak.stock_fund_flow_individual()
                if df is not None and not df.empty:
                    for _, row in df.iterrows():
                        code_str = str(row.iloc[1]).zfill(6)
                        raw = str(row.iloc[6])
                        try:
                            if '亿' in raw:
                                val = float(raw.replace('亿', '')) * 1e8
                            elif '万' in raw:
                                val = float(raw.replace('万', '')) * 1e4
                            else:
                                val = float(raw)
                        except (ValueError, TypeError):
                            # 2026-09-22 修复（第二轮回归 P2-2）：原 `val = 0` 把
                            # "解析失败"与"真零净流入"折叠 —— 下游 `abs(val) > 0`
                            # 又把 0 当缺失丢弃。现解析失败存 None（缺失），
                            # 真实 0.0 正常入缓存并返回（数据就是 0）。
                            val = None
                        if val is not None and math.isfinite(val):
                            self._ths_fund_flow_cache[code_str] = val
                    self._update_source_status('akshare_fund_flow', True)
                    logger.info(f"同花顺全市场资金流已加载: {len(self._ths_fund_flow_cache)} 只")
                else:
                    # 2026-09-22 修复（缺陷排查 P2-7）：空表时原实现把缓存留在 {}
                    # —— `is not None` 的下次调用会跳过重试，但缓存里永远没有数据
                    # → 之后所有 capital_flow 静默回落 None（权重让渡），
                    # 而健康报告仍显示 ths_fund_flow 可用（异常分支才会熔断）。
                    # 现与异常分支同口径：置 None + 标记不可用，由熔断机制接管。
                    # （注意：本进程内不会自动恢复，恢复靠每日新实例 /
                    #  _reset_source_status —— 与异常分支口径一致，非本分支特有。）
                    logger.warning("同花顺资金流返回空表 → 本次置空并标记源不可用"
                                   "（下一次调用会重试）")
                    self._ths_fund_flow_cache = None
                    self._update_source_status(
                        'ths_fund_flow', False, 'empty dataframe from akshare')
                    return None

            code_str = str(code).zfill(6)
            # 2026-09-22 修复（第二轮回归 P2-2）：原 `if abs(val) > 0: return val`
            # 会把**真实的零净流入**当缺失丢弃。现缓存里只存有限值
            # （解析失败根本不入缓存），取到即返回（含 0.0）。
            val = self._ths_fund_flow_cache.get(code_str)
            if val is not None:
                return val
            return None
        except Exception as e:
            logger.warning(f"同花顺资金流失败 {code}: {str(e)[:60]}")
            self._source_available['ths_fund_flow'] = False
            self._update_source_status('ths_fund_flow', False, str(e)[:60])
            self._ths_fund_flow_cache = None
        return None

    def _get_capital_flow_big_deal(self, code: str) -> Optional[float]:
        """从全市场大单交易汇总中推算个股今日主力净流入（买入-卖出差额）

        独立熔断：不和 get_north_flow_accumulated 共享标志位。
        因为 big_deal 数据本身是通的，不能被个股北向的失败连带熔断。
        """
        if not self._source_available.get('big_deal', True):
            return None
        try:
            # 缓存：整个 session 只拉一次全量大单数据
            if not hasattr(self, '_big_deal_cache') or self._big_deal_cache is None:
                self._big_deal_cache = {}
                import akshare as ak
                import pandas as pd
                df = ak.stock_fund_flow_big_deal()
                df.columns = ['成交时间', '股票代码', '股票简称', '成交价格',
                               '成交量', '成交金额', '大单性质', '涨跌幅', '涨跌额']
                df['股票代码'] = df['股票代码'].astype(str).str.zfill(6)  # 统一为6位字符串
                buy_mask = df['大单性质'].str.contains('买|主', na=False)
                sell_mask = df['大单性质'].str.contains('卖', na=False)
                buy_sum = df[buy_mask].groupby('股票代码')['成交金额'].sum()
                sell_sum = df[sell_mask].groupby('股票代码')['成交金额'].sum()
                net = buy_sum.subtract(sell_sum, fill_value=0)
                # 修复（2026-09-05 审查 D8）：akshare stock_fund_flow_big_deal 的成交额
                # 单位是"万元"（成交量单位是"股"，见 akshare 官方文档），此前未换算，
                # 导致回退链量纲混杂：ASHareHub 源返回元（net_mf_amount×1e4）、
                # THS 源返回元（亿/万后缀换算），唯独本源返回万元 —— 同一只票在
                # 不同回退路径下 main_fund_accumulated 相差 1e4 倍，直接摧毁
                # calc_main_fund_score 绝对阈值与横截面百分位排序。×1e4 统一为元。
                net = net * 1e4
                self._big_deal_cache = net
                # 保留原始 df 用于尾盘成交结构分析
                # 排序：保证 get_tail_end_stats 中 iloc[-1] 一定是当日最后一笔成交
                # （akshare 返回顺序不保证，且 na_position='first' 让无效时间行沉不下去）
                self._big_deal_raw = df.sort_values('成交时间', na_position='first').copy()
                # 预建 分组索引（仅存行标签，避免逐股 O(N) 全表扫描）
                self._big_deal_code_groups = self._big_deal_raw.groupby(
                    '股票代码', sort=False).groups
                self._update_source_status('akshare_fund_flow', True)
                logger.info(f"全市场大单数据已加载: {len(net)} 只股票，每只约{len(df)//len(net)}笔大单")

            code_str = str(code).zfill(6)
            if code_str in self._big_deal_cache.index:
                net_val = float(self._big_deal_cache.loc[code_str])
                if abs(net_val) > 0:
                    return net_val
            return None
        except Exception as e:
            logger.warning(f"大单资金流失败 {code}: {str(e)[:80]}")
            self._source_available['big_deal'] = False
            self._update_source_status('big_deal', False, str(e)[:80])
            self._big_deal_cache = None
        return None

    def preload_big_deal(self) -> bool:
        """预热全市场大单资金流缓存（stock_fund_flow_big_deal）。

        详评循环前调用一次（~18s），之后 200 只候选股的 capital_flow 全部
        命中内存缓存（毫秒级），避免"第一批股票拿不到 fallback 数据被中性化"。

        返回 True=加载成功/已缓存；False=失败（调用方继续流程，个股走同花顺降级）。
        """
        try:
            # 触发一次查询即会加载全量大单数据到 _big_deal_cache
            if self._big_deal_cache is None:
                self._get_capital_flow_big_deal('000001')
            return self._big_deal_cache is not None
        except Exception as e:
            logger.warning(f"big_deal 预加载失败: {str(e)[:80]}")
            return False

    def get_tail_end_stats(self, code: str) -> Dict:
        """
        尾盘成交结构统计 — 从已缓存的大单数据中提取尾盘信号

        三个子维度：
          1. 尾盘30分钟成交占比（> 25% 说明尾盘资金集中介入）
          2. 尾盘资金逆转（全天净流出但尾盘30min净流入 = 强信号）
          3. VWAP位置强度（收盘价在当日成交均价之上）

        返回：{'available': True/False, 'tail_volume_ratio': float, ...}
        """
        if not hasattr(self, '_big_deal_raw') or self._big_deal_raw is None:
            return {'available': False}

        code_str = str(code).zfill(6)
        # 修复（2026-09-05 审查）：逐股索引预建后 O(1) 定位，替代 170 次 ×O(N) 全表布尔扫描
        idx = getattr(self, '_big_deal_code_groups', {}).get(code_str)
        if idx is None or len(idx) == 0:
            return {'available': False}
        stock_deals = self._big_deal_raw.loc[idx]
        if stock_deals.empty:
            return {'available': False}

        # 全天的成交额和净流向
        total_volume = stock_deals['成交金额'].sum()
        buy_mask = stock_deals['大单性质'].str.contains('买|主', na=False)
        total_buy = stock_deals[buy_mask]['成交金额'].sum()
        total_sell = stock_deals[~buy_mask]['成交金额'].sum()
        total_net = total_buy - total_sell

        # 尾盘30分钟（14:30-15:00）
        # 成交时间格式类似 '2025-01-15 14:35:00'
        time_str = stock_deals['成交时间'].astype(str)
        tail_mask = time_str.str.contains(r'14:3[0-9]|14:4[0-9]|14:5[0-9]', na=False)
        tail_deals = stock_deals[tail_mask]
        tail_volume = tail_deals['成交金额'].sum()
        # 修复（2026-09-05 审查）：原先 tail_deals[buy_mask & tail_mask] 触发
        # "Boolean Series key will be reindexed" —— 掩码索引与已过滤 DataFrame 不对齐，
        # 依赖 pandas 隐式重索引（重复索引时会直接报错）。改为在 tail_deals 上
        # 直接求性质掩码，语义完全等价（买=含'买|主'，卖=其余），零重索引。
        tail_prop = tail_deals['大单性质'].str.contains('买|主', na=False)
        tail_buy = tail_deals[tail_prop]['成交金额'].sum()
        tail_sell = tail_deals[~tail_prop]['成交金额'].sum()
        tail_net = tail_buy - tail_sell

        # 1. 尾盘成交占比
        tail_volume_ratio = tail_volume / total_volume if total_volume > 0 else 0

        # 2. 尾盘资金逆转
        # 修复（2026-09-05 审查）：bool() 强转 —— numpy bool 标量无法被 json.dump 序列化
        tail_reversal = bool(tail_net > 0 and total_net < 0)

        # 3. 收盘位置（用大单的成交均价近似VWAP）
        #    price_position > 0.67 表示收盘在均价上方（强势收尾）
        # 修复（2026-09-05 审查 D7）：原 vwap = Σ成交金额/Σ成交量。
        # akshare stock_fund_flow_big_deal 官方文档：成交量单位是"股"、成交额单位
        # 是"万元"（同花顺实页样例验证 51.57元×14662股=75.61万元 吻合），
        # 万元/股 = 真实均价/1e4 → price_position ≈ +9999 恒成立，
        # "强势收尾"子信号对所有有大单数据的票永远误触发（白拿 +6 分）。
        # 改为量加权均价 Σ(价格×量)/Σ量 —— 单位无关，成交价格列恒为元。
        vol_sum = stock_deals['成交量'].sum()
        if vol_sum > 0:
            vwap = float((stock_deals['成交价格'] * stock_deals['成交量']).sum() / vol_sum)
        else:
            vwap = 0.0
        last_price = stock_deals['成交价格'].iloc[-1] if not stock_deals.empty else 0
        price_position = (last_price - vwap) / vwap if vwap > 0 else 0

        # 修复（2026-09-05 审查）：pandas sum()/numpy 标量统一转 Python 原生类型，
        # 保证返回值可直接 JSON 序列化（np.int64 会让 json.dumps 直接 TypeError）
        # 修复（2026-09-05 审查 D8）：成交金额列为万元口径，统一换算为元，
        # 与 main_fund_accumulated（ASHareHub/THS 源）保持一致；tail_reversal
        # 与 tail_volume_ratio 基于符号/比值，不受常数缩放影响。
        return {
            'available': True,
            'tail_volume_ratio': round(float(tail_volume_ratio), 4),
            'total_net': round(float(total_net) * 1e4, 2),
            'tail_net': round(float(tail_net) * 1e4, 2),
            'tail_reversal': tail_reversal,
            'vwap': round(float(vwap), 2),
            'last_price': float(last_price),
            'price_position': round(float(price_position), 4),
        }

    def get_north_flow_accumulated(self, code: str, days: int = 10) -> Optional[float]:
        """
        北向资金近N日累计（asharehub northbound_holdings，已通）
        计算逻辑：最新持股量 - N日前持股量 = 区间净增持股数（正=加仓）

        熔断：
          - 独立于 big_deal / ths_fund_flow，互不影响
        """
        if not self._source_available.get('akshare_north_flow', True):
            return None
        if not self._asharehub_budget_ok():
            return None

        try:
            from asharehub import AShareHub
            if self._asharehub_client is None:
                import os as _os
                self._asharehub_client = self._get_asharehub_client()

            code6 = str(code).zfill(6)
            symbol = f"{code6}.SH" if code6.startswith(('6', '9')) else f"{code6}.SZ"
            client = self._get_asharehub_client()

            # 拉取足够的历史数据（按季度频率，拉120条足够）
            cache_key = f"nb_{code6}"
            if cache_key in self._northbound_cache:
                records = self._northbound_cache[cache_key]
            else:
                df = client.northbound_holdings(symbol=symbol, limit=120)
                if df is not None and not df.empty:
                    records = {}
                    for _, row in df.iterrows():
                        records[str(row['trade_date'])] = float(row['vol'])
                    self._northbound_cache[cache_key] = records
                    self._update_source_status('akshare_north_flow', True)
                else:
                    return None

            if not records:
                return None

            # 找最新和 N 天前的 vol
            sorted_dates = sorted(records.keys(), reverse=True)
            if len(sorted_dates) < 2:
                return None

            latest_date = sorted_dates[0]
            latest_vol = records[latest_date]

            # 找 N 天前的数据（按日历推算 N 天前的最接近记录）
            from datetime import datetime, timedelta
            target_date = (datetime.strptime(latest_date, '%Y%m%d') - timedelta(days=days)).strftime('%Y%m%d')
            prev_vol = None
            for d in sorted_dates:
                if d <= target_date:
                    prev_vol = records[d]
                    break

            if prev_vol is None or prev_vol == 0:
                return None

            vol_change = latest_vol - prev_vol
            # 正=加仓，负=减仓。用 vol 变化率归一化到 0-100 分值
            return vol_change

        except Exception as e:
            logger.warning(f"asharehub北向失败 {code}: {str(e)[:60]}")
            self._source_available['akshare_north_flow'] = False
            self._update_source_status('akshare_north_flow', False, str(e)[:60])
        return None

    def get_north_flow_summary(self) -> Optional[Dict]:
        """
        全市场北向资金当日汇总（沪股通+深股通净买入）
        来源：东方财富 securities API（含token，日级别净流入，最新到昨日）
        2024-08起港交所停止披露实时买卖额，但东财整理的日级别净流入仍可用
        返回：{'hgt': -33.43, 'sgt': -26.51, 'total': -59.95, 'time': '2026-07-10', 'available': True}
              单位：亿元，available=True/False 标注数据可用性
        失败降级：API 超时或返回异常时，尝试 akshare 备用探测（同域名 datacenter-web，
                  不消耗 AShareHub 配额），仍失败则返回 available=False 标记
        """
        # 主数据源：东财 securities API
        try:
            import requests as req
            url = ("https://datacenter-web.eastmoney.com/securities/api/data/v1/get"
                   "?reportName=RPT_MUTUAL_NETINFLOW_DETAILS"
                   "&columns=DIRECTION_TYPE,TRADE_DATE,NET_INFLOW_SH,NET_INFLOW_SZ,NET_INFLOW_BOTH,TIME_TYPE"
                   + "&token=" + EASTMONEY_WEB_TOKEN
                   + "&client=WEB"
                   "&filter=(DIRECTION_TYPE=%222%22)(TIME_TYPE=%221%22)"
                   "&sortColumns=TRADE_DATE&sortTypes=-1&pageSize=1")
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0',
                'Referer': 'https://data.eastmoney.com/',
            }
            r = req.get(url, headers=headers, timeout=10)
            d = r.json()
            result = d.get('result')
            if not result or not result.get('data'):
                raise ValueError("东财 securities API 返回空数据")
            row = result['data'][0]
            hgt = row.get('NET_INFLOW_SH')
            sgt = row.get('NET_INFLOW_SZ')
            if hgt is None or sgt is None:
                raise ValueError("字段值为空")
            return {
                'hgt': round(hgt / 100, 2),
                'sgt': round(sgt / 100, 2),
                'total': round((hgt + sgt) / 100, 2),
                'time': str(row.get('TRADE_DATE', ''))[:10],
                'available': True,
            }
        except Exception as e:
            logger.warning(f"东财 securities API 失败: {str(e)[:60]}")
            # P3: 备用探测 — 用 akshare 测试东财 datacenter 整体是否在线
            # akshare 北向字段值为 0（政策停），但接口通说明东财 datacenter 没挂
            # 用于区分"token 失效"还是"东财 datacenter 整体宕机"
            try:
                import akshare as ak
                ak.stock_hsgt_fund_flow_summary_em()
                logger.warning("东财 datacenter 在线（akshare 可调），疑似 securities token 失效")
                datacenter_online = True
            except Exception:
                logger.warning("东财 datacenter 整体不可达（akshare 也失败）")
                datacenter_online = False
            # 2026-12-08 审查（MED 伪造 0）：原来把失败写成 total=0.0，下游
            # strategies/short_term.py 的市场评估会把「取不到」当成「北向零流入」
            # 参与打分（north_score 落在 60 分档），reports 也会渲染成「净流出
            # 0.00 亿」。合计值不可知就是不可知 —— 三个数值一律 None，由调用方
            # 判 available 决定走中性还是让渡权重，绝不冒充业务读数。
            return {
                'hgt': None, 'sgt': None, 'total': None,
                'time': '', 'available': False,
                'error': 'securities_token_expired' if datacenter_online else 'datacenter_offline',
            }

    def get_data_source_summary(self) -> Dict:
        """返回数据源状态摘要，供报告标注"""
        return {k: dict(v) for k, v in self._source_status.items()}

    # ========== 7. 新闻舆情 ==========

    def get_stock_news(self, code: str, page_size: int = 10) -> List[Dict]:
        """
        获取个股相关新闻（akshare stock_news_em）
        来源：a-stock-data §5.1, 通过akshare
        """
        try:
            import akshare as ak
            df = ak.stock_news_em(symbol=str(code).zfill(6))
            results = []
            for i in range(min(len(df), page_size)):
                row = df.iloc[i]
                results.append({
                    "title": str(row.iloc[1])[:100] if len(row) > 1 else "",
                    "content": str(row.iloc[2])[:200] if len(row) > 2 else "",
                    "time": str(row.iloc[3]) if len(row) > 3 else "",
                    "source": str(row.iloc[4]) if len(row) > 4 else "",
                    "url": str(row.iloc[5]) if len(row) > 5 else "",
                })
            return results
        except Exception as e:
            logger.warning(f"个股新闻获取失败 {code}: {str(e)[:60]}")
        return []

    def get_market_news(self, page_size: int = 20) -> List[Dict]:
        """获取全市场财经新闻（东财 7x24 全球资讯）"""
        try:
            import uuid
            url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
            params = {
                "client": "web", "biz": "web_724",
                "fastColumn": "102", "sortEnd": "",
                "pageSize": str(page_size),
                "req_trace": str(uuid.uuid4()),
            }
            r = _session.get(url, params=params,
                             headers={"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0",
                                      "Referer": "https://kuaixun.eastmoney.com/"},
                             timeout=10)
            d = r.json()
            items = d.get("data", {}).get("fastNewsList", [])
            return [{"title": item.get("title", ""),
                     "summary": item.get("summary", "")[:200],
                     "time": item.get("showTime", "")} for item in items]
        except Exception as e:
            logger.warning(f"市场新闻获取失败: {str(e)[:60]}")
        return []

    # ========== 8. 同花顺强势股 + 题材归因（a-stock-data §3.1） ==========

    def get_limit_up_emotion(self, trade_date: str = None) -> Optional[dict]:
        """打板情绪三指标（2026-09-07 P1 论证后实施）——基于 akshare 东财涨停三池。

        免费数据源（东财 push2ex，市场级数据，每次 3 次调用、0 个股配额）：
          - 封板率   = 涨停数 / (涨停数 + 炸板数)
          - 连板晋级率 = 今日连板(≥2板)数 / 昨日涨停数
          - 昨日涨停溢价 = 昨日涨停股今日平均涨跌幅(%)

        返回 {'available': True, 'seal_rate': 0-100, 'promotion_rate': 0-100,
              'prev_premium': ±%}；任一数据缺失/异常返回 None（调用方回退旧口径）。
        结果按 trade_date 缓存（市场级数据当日不变）。
        """
        import akshare as ak
        from core.trading_calendar import beijing_now
        if trade_date is None:
            trade_date = beijing_now().strftime('%Y-%m-%d')
        ymd = trade_date.replace('-', '')
        cache_key = f"zt_emotion_{ymd}"
        cached = getattr(self, '_zt_emotion_cache', {})
        if cache_key in cached:
            return cached[cache_key]

        result = None
        try:
            zt = ak.stock_zt_pool_em(date=ymd)
            zb = ak.stock_zt_pool_zbgc_em(date=ymd)
            prev = ak.stock_zt_pool_previous_em(date=ymd)
            n_zt, n_zb, n_prev = len(zt), len(zb), len(prev)
            if n_zt + n_zb == 0 or n_prev == 0:
                logger.warning(f"涨停三池数据为空 {trade_date}: zt={n_zt} zb={n_zb} prev={n_prev}")
                result = None
            else:
                seal_rate = n_zt / (n_zt + n_zb) * 100.0
                promo_num = 0
                if n_zt and '连板数' in zt.columns:
                    promo_num = int((pd.to_numeric(zt['连板数'], errors='coerce') >= 2).sum())
                promotion_rate = promo_num / n_prev * 100.0
                prev_premium = None
                if '涨跌幅' in prev.columns:
                    prem = pd.to_numeric(prev['涨跌幅'], errors='coerce').dropna()
                    if len(prem):
                        prev_premium = float(prem.mean())
                if prev_premium is None:
                    result = None
                else:
                    result = {'available': True,
                              'seal_rate': round(seal_rate, 1),
                              'promotion_rate': round(promotion_rate, 1),
                              'prev_premium': round(prev_premium, 2),
                              'n_zt': n_zt, 'n_zb': n_zb, 'n_prev': n_prev}
        except Exception as e:
            logger.warning(f"涨停三池获取失败 {trade_date}: {type(e).__name__} {str(e)[:50]}")
            result = None

        cached[cache_key] = result
        # 2026-09-07 回访修复：有界化，只保留最近 5 个交易日，防长进程膨胀
        self._zt_emotion_cache = dict(sorted(cached.items())[-5:])
        return result

    def get_ths_hot_stocks(self, date: str = None) -> pd.DataFrame:
        """同花顺当日强势股 + 题材归因 reason tags"""
        if date is None:
            date = datetime.now().strftime('%Y-%m-%d')
        try:
            url = (f"http://zx.10jqka.com.cn/event/api/getharden/"
                   f"date/{date}/orderby/date/orderway/desc/charset/GBK/")
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
                "Referer": "http://zx.10jqka.com.cn/",
            }
            r = _session.get(url, headers=headers, timeout=10)
            data = r.json()
            if data.get("errocode", 0) != 0:
                self._update_source_status('ths_hot', False, data.get('errormsg', ''))
                return pd.DataFrame()
            rows = data.get("data") or []
            if not rows:
                self._update_source_status('ths_hot', False, 'empty')
                return pd.DataFrame()

            # schema 漂移检测（2026-09-16 P2-1）
            # 背景：上游 2026-09 起只返回 id/name/code/reason/date/market 六个字段，
            # 旧 schema 的行情字段（close/zhangfu/huanshou/chengjiaoe/ddejingliang…）
            # 全部消失。此前消费端 `row.get('涨幅%', 0)` 键不存在即静默回落 0，
            # 简报"题材热度 TOP10"整列渲染成 `+0.0% ➖`，无异常、无告警、源状态仍报"可用"。
            # 现分级处置：
            #   - reason（题材归因，唯一被消费的功能性字段）缺失 → 真不可用，熔断；
            #   - 仅行情字段缺失 → 数据仍可用，但必须"响一声"（WARNING + 状态备注），
            #     让漂移可被事后追溯，而不是静默产出伪 0 值。
            _expected_market_fields = (
                "close", "zhangdie", "zhangfu", "huanshou",
                "chengjiaoe", "chengjiaoliang", "ddejingliang")
            if not any("reason" in r for r in rows[:20]):
                self._update_source_status(
                    'ths_hot', False, 'schema_changed: 缺少题材归因(reason)字段')
                logger.warning("同花顺强势股接口 schema 变更：reason 字段缺失，题材热度不可用")
                return pd.DataFrame()
            _present = {k for k in _expected_market_fields
                        if any(k in r for r in rows[:50])}
            if len(_present) < len(_expected_market_fields) * 0.5:
                _missing = sorted(set(_expected_market_fields) - _present)
                logger.warning(
                    f"同花顺强势股接口字段漂移：期望 {len(_expected_market_fields)} 个"
                    f"行情字段，实际仅 {len(_present)} 个 → 缺失 {_missing}。"
                    f"题材热度将不再展示涨跌幅（不伪造 0.0%）。")
                # 2026-12-08 审查（MED 看不见的退化）：_update_source_status 只把
                # 文案含「闸门/预算受限」的当成 degraded，schema_changed 记成
                # available=True 且 degraded=False —— 健康表上看不出这个源已经
                # 掉了一半字段。这里显式把 schema_changed 也纳入降级。
                self._update_source_status(
                    'ths_hot', True, f'降级: schema_changed 缺失 {_missing}')
            else:
                self._update_source_status('ths_hot', True)
            df = pd.DataFrame(rows)
            rename_map = {
                "name": "名称", "code": "代码", "reason": "题材归因",
                "close": "收盘价", "zhangdie": "涨跌额", "zhangfu": "涨幅%",
                "huanshou": "换手率%", "chengjiaoe": "成交额",
                "chengjiaoliang": "成交量", "ddejingliang": "大单净量",
                "market": "市场",
            }
            df = df.rename(columns=rename_map)
            return df
        except Exception as e:
            self._update_source_status('ths_hot', False, str(e)[:60])
            logger.warning(f"同花顺热点获取失败: {str(e)[:60]}")
        return pd.DataFrame()

    def extract_hot_themes(self, ths_df: pd.DataFrame) -> List[Dict]:
        """从同花顺强势股数据中提取当日热门题材及关联股票"""
        if ths_df.empty or '题材归因' not in ths_df.columns:
            return []
        from collections import Counter, defaultdict

        def _opt_pct(v):
            """涨幅可缺失（2026-09-16 P2-1：上游已不再提供该字段）。
            缺失必须是 None —— 绝不能回落 0，否则展示层会把它渲染成
            `+0.0%`，把"没有数据"伪装成"涨幅为零"。"""
            if isinstance(v, bool) or v is None:
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if f == f else None   # NaN → None

        theme_stocks = defaultdict(list)
        for _, row in ths_df.iterrows():
            reason = str(row.get('题材归因', ''))
            if reason and reason != 'nan':
                tags = [t.strip() for t in reason.split('+') if t.strip()]
                for tag in tags:
                    theme_stocks[tag].append({
                        'code': str(row.get('代码', '')).zfill(6),
                        'name': row.get('名称', ''),
                        'pct_chg': _opt_pct(row.get('涨幅%')),
                    })
        result = []
        for theme, stocks in sorted(theme_stocks.items(), key=lambda x: len(x[1]), reverse=True):
            # 有涨幅的按涨幅降序排在前，无涨幅的保持上游原始顺序（稳定排序）
            def _rank_key(s):
                # 2026-09-19 深查 P2-3：原用 isinstance(v, float) 判数值，
                # 而 NaN 本身就是 float（契约 #1）→ NaN 会被当作"有涨幅"参与排序，
                # 排序结果未定义。改用 math.isfinite（展示层排序，不影响评分）。
                v = s.get('pct_chg')
                return (1, v) if (isinstance(v, (int, float)) and math.isfinite(v)) else (0, 0.0)
            top_stocks = sorted(stocks, key=_rank_key, reverse=True)[:3]
            result.append({
                'theme': theme,
                'count': len(stocks),
                'top_stocks': top_stocks,
            })
        return result

    # ========== 9. 东财板块归属（a-stock-data §3.3） ==========

    def get_stock_blocks(self, code: str, force_live: bool = False) -> Dict:
        """个股所属板块/概念归属（东财 slist，已走 em_get 限流）

        force_live=True: 跳过预取缓存直接拉实时（板块涨幅 change_pct 是日频数据，
        预取缓存是周末的 stale 涨幅，评分路径必须当日实时）。
        """
        # 东财预取缓存优先（板块归属短期稳定，非交易日预取→交易日读缓存避开限流+WAF）
        # 注意：预取缓存存的是预取当日（通常周六）的 change_pct，展示可用，评分需 force_live
        if not force_live and not self._prefetch_mode:
            cached = self._read_eastmoney_prefetch('blocks', str(code).zfill(6), max_age_days=7)
            if cached is not None:
                return cached
        market_code = 1 if str(code).zfill(6).startswith('6') else 0
        params = {
            "fltt": "2", "invt": "2",
            "secid": f"{market_code}.{str(code).zfill(6)}",
            "spt": "3", "pi": "0", "pz": "200", "po": "1",
            "fields": "f12,f14,f3,f128",
        }
        headers = {"Referer": "https://quote.eastmoney.com/"}
        try:
            r = em_get("https://push2.eastmoney.com/api/qt/slist/get",
                       params=params, headers=headers, timeout=15)
            d = r.json()
            diff = (d.get("data") or {}).get("diff") or {}
            items = diff.values() if isinstance(diff, dict) else diff
            boards = []
            for it in items:
                boards.append({
                    "name": it.get("f14", ""),
                    "code": it.get("f12", ""),
                    "change_pct": it.get("f3", ""),
                    "lead_stock": it.get("f128", ""),
                })
            self._update_source_status('eastmoney_blocks', True)
            return {
                "total": len(boards),
                "boards": boards,
                "concept_tags": [b["name"] for b in boards],
            }
        except Exception as e:
            self._update_source_status('eastmoney_blocks', False, str(e)[:60])
            logger.warning(f"东财板块归属失败 {code}: {str(e)[:60]}")
        return {"total": 0, "boards": [], "concept_tags": []}

    # ========== 9.5. 限售股解禁日历（2026-06-16 新增） ==========

    def _ensure_lockup_cache(self, days_ahead: int = 90) -> None:
        """按需拉取当前日期后 N 天解禁日历，加载到模块级 dict 缓存。

        AkShare stock_restricted_release_detail_em(start, end) 一次拿若干天的全市场解禁列表 ~3-4s。
        200 只候选票直接 O(1) 查询，无需重拉。 缓存失效：当日 16:00 后、跨日重置。
        """
        from datetime import date, timedelta
        if not self._source_available.get('lockup', True):
            self._lockup_cache = {}
            self._lockup_cache_date = None
            return
        today = date.today()
        # 已经缓存，且是今天的 -> 复用
        if (self._lockup_cache_date == today
                and self._lockup_cache_horizon >= days_ahead
                and self._lockup_cache):
            return
        try:
            import akshare as ak
            # 包含昨日 + 未来 days_ahead 天，兼容复盘和当日评分
            start = (today - timedelta(days=1)).strftime("%Y%m%d")
            end = (today + timedelta(days=days_ahead)).strftime("%Y%m%d")
            df = ak.stock_restricted_release_detail_em(start_date=start, end_date=end)
            cache = {}
            if df is not None and not df.empty:
                col_code = "股票代码" if "股票代码" in df.columns else df.columns[1]
                col_date = "解禁时间" if "解禁时间" in df.columns else df.columns[3]
                col_ratio = "占解禁前流通市值比例"
                col_amt = "实际解禁市值"
                col_type = "限售股类型"
                for _, row in df.iterrows():
                    code = str(row[col_code]).zfill(6)
                    if code not in cache:
                        cache[code] = {
                            "next_unlock_date": str(row[col_date])[:10],
                            "max_ratio": 0.0,
                            "total_amount": 0.0,
                            "type": str(row[col_type]) if col_type in df.columns else "",
                        }
                    # 2026-12-08 审查（HIGH 单位错）：akshare 的「占解禁前流通市值比例」
                    # 是百分数（8.5 表示 8.5%），而消费端 core/risk_filter.py:78 按小数
                    # 比较 ratio >= 0.5。不回除 100 的话，任何 0.5% 以上的解禁都会被判成
                    # 「重大解禁压力」直接淘汰 —— 阈值实际降低了一百倍。
                    ratio = float(row[col_ratio]) / 100.0 if col_ratio in df.columns else 0.0
                    amount = float(row[col_amt]) if col_amt in df.columns else 0.0
                    if ratio > cache[code]["max_ratio"]:
                        cache[code]["max_ratio"] = ratio
                        cache[code]["next_unlock_date"] = str(row[col_date])[:10]
                    # 2026-12-08 审查（MED NaN 污染）：amount 可能为 NaN，
                    # 累加一次就把 total_amount 永久变成 NaN。
                    if math.isfinite(amount):
                        cache[code]["total_amount"] += amount
            self._lockup_cache = cache
            self._lockup_cache_date = today
            self._lockup_cache_horizon = days_ahead
            logger.info(f"[lockup] 已缓存 {len(cache)} 只票未来 {days_ahead} 天解禁日历")
            self._update_source_status('lockup', True)
        except Exception as e:
            logger.warning(f"解禁日历缓存失败: {str(e)[:80]}")
            self._source_available['lockup'] = False
            self._update_source_status('lockup', False, str(e)[:80])
            self._lockup_cache = {}
            self._lockup_cache_date = None

    def get_lockup_expiry(self, code: str) -> Optional[Dict]:
        """返回该票未来 90 天内的解禁压力概况。

        Returns
        -------
        Optional[Dict]
            {
                "next_unlock_date": "2026-07-15",
                "max_ratio": 0.085,        # 未来解禁数量/解禁前流通市值最大比例
                "total_amount": 1.2e8,     # 累计解禁市值
                "type": "首发原股东限售股份"
            }
            或 None（无解禁事件或缓存不可用）
        """
        # 2026-12-08 审查（MED 故障冒充无事件）：源不可用时返回 None，而
        # core/risk_filter.py 把 None 解读成「无解禁事件」→ 静默放行。
        # 改为返回带 unavailable 标记的字典，让风控侧能区分三态。
        if not self._source_available.get('lockup', True):
            return {"next_unlock_date": None, "max_ratio": None,
                    "total_amount": None, "type": "",
                    "unavailable": True,
                    "reason": "解禁日历源不可用（接口异常或熔断）"}
        self._ensure_lockup_cache()
        code = str(code).zfill(6)
        return self._lockup_cache.get(code)

    # ========== 10. 龙虎榜（a-stock-data §3.5） ==========

    def get_dragon_tiger(self, code: str, trade_date: str = None, look_back: int = 30) -> Dict:
        """龙虎榜：上榜记录 + 买卖席位 + 机构动向"""
        # 东财预取缓存优先（龙虎榜 T+1 数据，周末拉到的就是周五最新榜，周一可用）
        if not self._prefetch_mode and trade_date is None:
            cached = self._read_eastmoney_prefetch('dragon_tiger', str(code).zfill(6), max_age_days=7)
            if cached is not None:
                return cached
        if trade_date is None:
            trade_date = datetime.now().strftime('%Y-%m-%d')
        start = (datetime.now() - timedelta(days=look_back)).strftime('%Y-%m-%d')
        datacenter_url = "https://datacenter-web.eastmoney.com/api/data/v1/get"

        records = []
        # 修复（2026-09-06 审查）：seats/institution 初始化上移——原先在 try 块
        # 之后才赋值，em_get 返回 None 的提前 return 会触发 NameError
        seats = {"buy": [], "sell": []}
        institution = {"buy_amt": 0, "sell_amt": 0, "net_amt": 0}
        try:
            params = {
                "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                "columns": "ALL",
                "filter": f"(TRADE_DATE>='{start}')(TRADE_DATE<='{trade_date}')(SECURITY_CODE=\"{code}\")",
                "pageNumber": "1", "pageSize": "50",
                "sortColumns": "TRADE_DATE", "sortTypes": "-1",
                "source": "WEB", "client": "WEB",
            }
            r = em_get(datacenter_url, params=params, timeout=15)
            if r is None:
                logger.warning(f"龙虎榜记录失败 {code}: em_get 返回 None")
                return {"records": [], "seats": seats, "institution": institution}
            data = (r.json().get("result") or {}).get("data", [])
            for row in data:
                records.append({
                    "date": str(row.get("TRADE_DATE", ""))[:10],
                    "reason": row.get("EXPLANATION", ""),
                    "net_buy_wan": round((row.get("BILLBOARD_NET_AMT") or 0) / 10000, 1),
                    "turnover": round(float(row.get("TURNOVERRATE") or 0), 2),
                })
        except Exception as e:
            logger.warning(f"龙虎榜记录失败 {code}: {str(e)[:60]}")

        if records:
            latest = records[0]["date"]
            for side, (report, col) in enumerate([
                ("RPT_BILLBOARD_DAILYDETAILSBUY", "BUY"),
                ("RPT_BILLBOARD_DAILYDETAILSSELL", "SELL")
            ]):
                key = "buy" if side == 0 else "sell"
                try:
                    params = {
                        "reportName": report, "columns": "ALL",
                        "filter": f"(TRADE_DATE='{latest}')(SECURITY_CODE=\"{code}\")",
                        "pageNumber": "1", "pageSize": "10",
                        "sortColumns": col, "sortTypes": "-1",
                        "source": "WEB", "client": "WEB",
                    }
                    r = em_get(datacenter_url, params=params, timeout=15)
                    if r is None:
                        logger.warning(f"龙虎榜{key}席位失败 {code}: em_get 返回 None")
                        continue
                    sdata = (r.json().get("result") or {}).get("data", [])
                    for row in sdata[:5]:
                        seats[key].append({
                            "name": row.get("OPERATEDEPT_NAME", ""),
                            "buy_amt": round((row.get("BUY") or 0) / 10000, 1),
                            "sell_amt": round((row.get("SELL") or 0) / 10000, 1),
                            "net": round((row.get("NET") or 0) / 10000, 1),
                        })
                        if str(row.get("OPERATEDEPT_CODE", "")) == "0":
                            amt = (row.get("BUY") or 0) if side == 0 else (row.get("SELL") or 0)
                            if side == 0:
                                institution["buy_amt"] += amt
                            else:
                                institution["sell_amt"] += amt
                except Exception as e:
                    logger.warning(f"龙虎榜{key}席位失败 {code}: {str(e)[:60]}")

            institution["buy_amt"] = round(institution["buy_amt"] / 10000, 1)
            institution["sell_amt"] = round(institution["sell_amt"] / 10000, 1)
            institution["net_amt"] = round(institution["buy_amt"] - institution["sell_amt"], 1)
            self._update_source_status('dragon_tiger', True)
        else:
            # 2026-12-08 审查（MED 误报故障）：个股没有龙虎榜记录是常态，
            # 原实现把它登记成源失败，一次正常查询就把整条龙虎榜源标黑。
            self._update_source_status('dragon_tiger', True)
            logger.debug(f"龙虎榜无上榜记录: {code}")

        return {"records": records, "seats": seats, "institution": institution}

    def _update_source_status(self, source_key: str, success: bool, error: str = None):
        """更新数据源状态。

        2026-09-23（交接单 A3 配套）：额外维护 `degraded` 标记 —— 用于区分
        「源故障（available=False）」与「预算受限但仍可走缓存（available=True +
        degraded=True）」。简报据此单独渲染一行，避免"concepts 保活"被误读为
        "该源完全正常"而漏报 hot_theme(0.55) 的数据新鲜度风险。
        """
        if source_key in self._source_status:
            self._source_status[source_key]['available'] = success
            if error:
                self._source_status[source_key]['last_error'] = str(error)[:100]
                self._source_status[source_key]['degraded'] = \
                    (('闸门' in str(error)) or ('预算受限' in str(error))
                     or ('降级' in str(error)))
            else:
                self._source_status[source_key]['last_error'] = None
                self._source_status[source_key]['degraded'] = False

    @staticmethod
    def _safe_float(val) -> float:
        # 2026-09-23（审查报告 R1）：委托 core.numeric（契约 A/B 唯一实现）。
        # 语义保持：falsy（''/0/None）→ 0.0、NaN → 0.0（修复于 2026-09-06）、
        # 其余经 opt_float 有限性判定。**新代码请用 _safe_float_opt（缺失→None）**，
        # 遵守契约 B（字段缺失写 None 不写 0）。
        return numeric.float_or(val, 0.0)

    @staticmethod
    def _safe_float_opt(val):
        """与 `_safe_float` 同源，但**缺失/非有限返回 None 而非 0.0**。

        2026-09-22 修复（缺陷排查 P1-14 · 硬契约 B）：`_safe_float` 把"字段缺失"
        与"字段为 0"折叠成同一个 0.0，导致
          ① 缺失 PE/PB 被下游当作业务值 0（`pb<=0 → -10` 破净惩罚、
             `pe=0` 落空不罚），把"无数据"伪装成"破净/零估值"；
          ② `scripts/snapshot_valuation_daily.py` 以 `pe_raw is None` 判字段缺失，
             该分支永不触发 → PE 缺失率告警永久失效（size/PE 历史样本静默降级）。
        注意：负值（PE<0 亏损股、PB<0）属**业务语义**，不是缺失，原样保留。
        """
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        return f

    @staticmethod
    def _positive_float_opt(val):
        value = DataEngine._safe_float_opt(val)
        return value if value is not None and value > 0 else None

    @staticmethod
    def _parse_mootdx_report_date(raw):
        """mootdx finance 的 updated_date（int YYYYMMDD）→ YYYY-MM-DD。

        2026-12-08 审查（HIGH 3）：mootdx finance 的 DataFrame 只有 RangeIndex，
        原先用 fin.iloc[-1].name 当作报告期，实测恒为 0，导致
        fin_cache.report_date 全表为 '0'（主键 (code, report_date) 退化成
        一票一行）。真实报告期只能从 updated_date 取（实测 600519 → 20261031）。

        无法解析（None/0/NaN/长度不足/月日越界）时返回 None——
        「报告期不可知」不能写成 '0' 或空串，否则会污染主键与 TTL 迁移逻辑。
        """
        if raw is None or isinstance(raw, bool):
            return None
        try:
            if isinstance(raw, float) and not math.isfinite(raw):
                return None
            text = raw.strip() if isinstance(raw, str) else str(int(raw))
        except (TypeError, ValueError):
            return None
        if len(text) != 8 or not text.isdigit():
            return None
        year, month, day = text[:4], text[4:6], text[6:8]
        if not ('1990' <= year <= '2100') or not ('01' <= month <= '12') \
                or not ('01' <= day <= '31'):
            return None
        return year + '-' + month + '-' + day
