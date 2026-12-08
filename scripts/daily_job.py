# -*- coding: utf-8 -*-
"""每日统一调度入口（2026-09-06 性能与稳定性迭代新增）

设计目标：一条定时任务覆盖所有场景，交易日判断全部内聚在脚本内，
cron/自动化任务只需"每天固定时间叫醒"，无需自己区分交易日/非交易日。

逻辑：
  1. 交易日 14:45–14:56 场景 → 尾盘短线选股（eod_stock_picker.py --mode short）：
                              评分排名 + 逐只建议仓位 + 卖出纪律（不设止盈 / 4.0×ATR 自适应
                              止损 / T+5 时间止损），今天尾盘手动买入；市场宽度闸门关闸则只落库不下发
  2. 非交易日任意时段    → ASHareHub 闲置配额预取（prefetch_asharehub.py）
  3. 日历不可用          → 停止自动分流，记录日历缺失。
  4. 交易日 15:05 之后   → 盘后回填与备料（日线补齐 / 估值快照 / 漂移样本 / v5 预热），不出买入指令
  5. 交易日 19:00 之后   → 夜间预热（--time-mode nightly）：补当天 V5 日线快照 + 估值快照。
                          baostock 当日日线 19:00 才发布，15:30 那次只能退到上一交易日；
                          缺当天桶会让次日 14:46 的 get_kline(cache_only) 全市场读空并熔断。

用法：
  python scripts/daily_job.py [--time-mode auto|eod|afterclose|nightly|prefetch|maintenance]
    --time-mode auto     默认，交易日走短线，非交易日走预取
    --time-mode eod      手动要一份短线参考简报（auto 已经不再调用它）
    --time-mode afterclose 盘后回填与备料（15:05 之后），不出买入指令
    --time-mode prefetch 强制走预取（脚本内置交易日守卫，交易日会自动跳过）
    --time-mode maintenance  15:00 后运行盘后维护
    --host-briefing      仅输出结构化的本次简报，省略人读正文

退出码：0=成功，1=失败（调度器可感知）。

2026-09-16 P2-2 新增（当日事故驱动）：
  - **运行日志落盘**：每次执行把子进程 stdout/stderr 实时写入
    `data/logs/daily_job_YYYYMMDD.log`（含命令、耗时、退出码），保留 30 天。
    此前只有 stdout，一次崩溃的定位成本 = 重跑整条流水线（含配额，当日为此
    多烧 2 次全量运行的 AShareHub 配额）。
  - **配额预检**：eod 路径启动前读 AShareHub 配额账本（只读、不消耗），
    余量不足时明确告警——避免"重试把整日配额烧光后静默产出降级结果"。
  - **失败不自动重试**（有意为之，非缺陷）：同一配额日内自动重试会挤占
    eod 自身的配额，2026-09-16 的降级事故正是这么发生的。失败即退出码 1，
    交由人工判断。
  - **幂等**：由 `eod_stock_picker.run_short_term/long_term` 的批次级防重
    实现（`PredictionTracker.has_predictions(date, mode)`，唯一索引
    `(date, code, mode)`），当日已落库则跳过重复写入，本脚本不重复实现。

注：微信推送不在本脚本内嵌——推送通道属于宿主环境（WorkBuddy ClawBot），
    由自动化任务的提示词负责调用，保持本仓库与具体 harness 解耦
    （2026-09-07 曾短暂内嵌后按用户要求撤除）。
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import date, datetime
from contextlib import contextmanager

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('daily_job')


@contextmanager
def job_lock(path):
    """Nonblocking OS lock; the persistent lock file must never be unlinked."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, 'a+b')
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b'0')
                fh.flush()
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                pass
        yield acquired
    finally:
        if acquired:
            if os.name == 'nt':
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isdir(os.path.join(PROJECT_ROOT, 'core')):
    PROJECT_ROOT = r'C:\Users\Administrator\Documents\stock-picker-v2'
sys.path.insert(0, PROJECT_ROOT)

PY311 = r'C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe'
PY = PY311 if os.path.exists(PY311) else sys.executable

# 运行日志（2026-09-16 P2-2）
LOG_DIR = os.path.join(PROJECT_ROOT, 'data', 'logs')
# 运行期状态目录。测试会把它重定向到临时目录，避免假的日期标记落进真仓库
# （2026-12-07 就发生过：节假日用例用 2026-12-06 15:20 跑了 main()，留下
# data/run_state/_holiday_job_2026-12-06.marker）。
RUN_STATE_DIR = os.path.join(PROJECT_ROOT, 'data', 'run_state')
LOG_KEEP_DAYS = 30
# AShareHub 日配额与本地安全闸门（与 data_engine._asharehub_budget 保持一致：
# 闸门 = budget - 10，预留 10 次给手动验证）
ASHAREHUB_BUDGET = 100
# 2026-09-23（交接单 A6）：预留量与 DataEngine.ASHAREHUB_RESERVE 必须一致。
# 此处保留独立常量（daily_job 不 import data_engine，避免拉起其依赖），
# 但由 tests/test_quota_reserve_consistency_20260923.py 守卫二者相等。
QUOTA_RESERVE = 10
QUOTA_FILE = os.path.join(PROJECT_ROOT, 'data', 'cache', 'asharehub_quota.json')

# 2026-09-22 新增（缺陷排查 P2-21）：子进程看门狗上限（秒）。
# 参考耗时：eod_stock_picker ~250s、周日全市场 K 线预取可达数十分钟
# → 默认 3600s 只用于兜底"网络挂死导致永久阻塞"，正常任务不会触碰。
# 置 0 或负数可禁用（不推荐）。可用环境变量 DAILY_JOB_CHILD_TIMEOUT 覆盖。
try:
    _CHILD_TIMEOUT_S = int(os.environ.get('DAILY_JOB_CHILD_TIMEOUT', '3600'))
except ValueError:
    _CHILD_TIMEOUT_S = 3600


def _beijing_now() -> datetime:
    try:
        from core.trading_calendar import beijing_now
        return beijing_now()
    except Exception:
        return datetime.now()


def _log_path() -> str:
    os.makedirs(LOG_DIR, exist_ok=True)
    return os.path.join(LOG_DIR, f"daily_job_{_beijing_now():%Y%m%d}.log")


def _prune_logs() -> None:
    """清理超过保留期的运行日志（best-effort，失败不影响主流程）"""
    try:
        cutoff = time.time() - LOG_KEEP_DAYS * 86400
        for fn in os.listdir(LOG_DIR):
            if not (fn.startswith('daily_job_') and fn.endswith('.log')):
                continue
            p = os.path.join(LOG_DIR, fn)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
                logger.info(f"清理过期运行日志: {fn}")
    except Exception as e:
        logger.warning(f"清理运行日志失败（忽略）: {e}")


def _read_quota():
    """只读 AShareHub 配额账本（不消耗配额）。返回 (used, budget) 或 None

    2026-09-23（交接单 A2）：账本新增 `owner` / `last_ts` 元数据字段后，
    本函数额外通过 `_read_quota_owner()` 暴露归属（旧账本无该字段 → unknown）。
    """
    try:
        with open(QUOTA_FILE, encoding='utf-8') as f:
            d = json.load(f)
    except Exception as e:
        logger.warning(f"配额账本读取失败（按未知处理）: {str(e)[:60]}")
        return None
    if d.get('date') != _beijing_now().strftime('%Y-%m-%d'):
        return 0, ASHAREHUB_BUDGET      # 跨日账本：视为今日尚未消耗
    try:
        return int(d.get('used', 0)), ASHAREHUB_BUDGET
    except (TypeError, ValueError):
        return None


def _read_quota_owner() -> str:
    """读取配额账本归属（2026-09-23 交接单 A2）；旧账本/读失败 → 'unknown'。"""
    try:
        with open(QUOTA_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return str(d.get('owner') or 'unknown')
    except Exception:
        return 'unknown'


def _precheck_quota() -> None:
    """eod 启动前的配额预检（2026-09-16 P1-1 / P2-2；2026-09-23 交接单 A5 升级）

    刻意只告警不阻断：若在此中止 eod，当日不会生成任何新简报，自动化提示词
    "找不到当日简报就取最近一份"会退化为推送**昨日**简报——比"有明确降级
    标注的低可信结果"更危险。降级可见性由简报首屏的「⚠️ 数据源降级警示」
    保证（market_briefing），本预检负责把它提前写进运行日志、便于事后取证。

    2026-09-23（交接单 A5 + A2）升级内容：
      · 闸门命中时**显式标注本次结果不可用于决策**（不只是"可信度下降"），
        并量化受影响权重（hot_theme 0.55 + technical 0.02 + capital_flow 0.01
        ≈ 0.58），使日志本身就带严重度；
      · 输出**配额归属**（账本 owner 字段）：直接回答"额度被谁吃光"，
        不再需要靠文件 mtime 反推（A2 的落地价值）；
      · 单次 eod 设计预算 55（moneyflow10+tech10+concepts20+financial15）与
        预取预算 90 之和 145 > 日配额 100 —— 二者**不可同日共存**，闸门命中时
        明确提示检查"是否有回测/验证/预取与生产抢额度"。
    """
    q = _read_quota()
    if q is None:
        return
    used, budget = q
    gate = budget - QUOTA_RESERVE
    owner = _read_quota_owner()
    if used >= gate:
        logger.error(
            f"⚠️ AShareHub 配额已用 {used}/{budget}（本地闸门 {gate}，预留 "
            f"{QUOTA_RESERVE} 次；账本归属 owner={owner}）→ 本次 eod 的 AShareHub "
            f"源将降级为中性（受影响因子权重合计约 58%，其中 hot_theme 0.55）"
            f"→ **本次推荐结果不可用于决策**，简报首屏会标注降级。"
            f"请检查是否有回测/验证/预取与生产抢额度"
            f"（eod 需 55、预取已改为**按当日剩余额度动态收缩**并给 eod 预留 "
            f"{QUOTA_RESERVE + 55} 次，日配额 {budget}）。")
    elif used >= gate * 0.6:
        logger.warning(
            f"AShareHub 配额已用 {used}/{budget}（闸门 {gate}，owner={owner}），"
            f"余量偏低，本次 eod 后续可能降级")


def _write_console(line):
    """Keep console encoding or pipe failures from terminating the child."""
    try:
        sys.stdout.write(line)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        try:
            sys.stdout.write(line.encode(encoding, errors='backslashreplace').decode(encoding))
        except (OSError, UnicodeError, ValueError):
            pass
    except (OSError, ValueError):
        pass


def _run(script: str, extra_args: list = None, timeout_s=None, *,
         output_sink=None, extra_env=None) -> int:
    """执行子脚本：实时透传输出到控制台，同时落盘运行日志

    失败语义（重要）：**任何情况下都不会把已启动的子进程再跑一遍**。
    落盘只是为了可追溯，不能因为日志写入异常而重复消耗 AShareHub 配额
    （重复执行正是 2026-09-16 降级事故的成因）。
    """
    cmd = [PY, os.path.join(PROJECT_ROOT, 'scripts', script)] + (extra_args or [])
    logger.info(f"执行: {' '.join(cmd)}")
    t0 = time.time()
    try:
        log_path = _log_path()
    except Exception as e:
        logger.warning('运行日志路径不可用（本次仅输出到控制台）: %s', e)
        log_path = None
    # 子进程统一 utf-8 输出，避免 Windows 控制台代码页（cp936）与日志文件编码错配
    child_env = dict(os.environ)
    child_env.setdefault('PYTHONIOENCODING', 'utf-8')
    # 2026-12-08：证据链变量只给这一个子进程，**不改父进程的 os.environ**。
    # 早前版本直接 os.environ.update(injected)，在测试进程里是全局污染：
    # 后续用例看到 V5_SCHEDULER_RUN_ID 就会跳过本地代码缓存分支、看到
    # V5_EVIDENCE_STRICT=0 就按宽松模式返回（skip_reason 消失），
    # 表现为与改动无关的用例成片失败。
    if extra_env:
        child_env.update(extra_env)

    fh = None
    try:
        if log_path is not None:
            fh = open(log_path, 'a', encoding='utf-8')
    except Exception as e:
        logger.warning(f"运行日志不可写（本次仅输出到控制台）: {e}")

    rc = None
    proc = None
    started = False
    try:
        if fh:
            try:
                fh.write(f"\n{'=' * 72}\n"
                         f"[{_beijing_now():%Y-%m-%d %H:%M:%S}] 执行: {' '.join(cmd)}\n"
                         f"{'=' * 72}\n")
                fh.flush()
            except Exception as e:
                logger.warning('运行日志写入失败（仅输出到控制台）: %s', e)
                try:
                    fh.close()
                except Exception:
                    pass
                fh = None
        proc = subprocess.Popen(
            cmd, cwd=PROJECT_ROOT, env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace', bufsize=1)
        started = True
        # 2026-09-22 修复（缺陷排查 P2-21）：**子进程看门狗超时**。
        # 原实现无任何超时：子进程若在网络挂死（非交易时段实时行情接口无响应
        # 等）会让 `for line in proc.stdout` 永久阻塞 → 调度器层面"看起来在跑"，
        # 实际当天无推送；且异常分支只记日志、不 kill 子进程，孤儿进程会与
        # 下一次 cron 并发写库/烧配额。
        # 用 watchdog 定时线程实现 kill（流式读取无法用 subprocess 的 timeout）。
        _watchdog = None
        effective_timeout = _CHILD_TIMEOUT_S if timeout_s is None else timeout_s
        if effective_timeout and effective_timeout > 0:
            import threading as _th

            def _kill_on_timeout():
                logger.error(f"{script} 超过看门狗上限 {effective_timeout}s → 强制终止"
                             f"（按设计不重跑）")
                try:
                    proc.kill()
                except Exception:
                    pass

            _watchdog = _th.Timer(effective_timeout, _kill_on_timeout)
            _watchdog.daemon = True
            _watchdog.start()
        try:
            handle_output = _write_console if output_sink is None else output_sink
            for line in proc.stdout:
                handle_output(line)
                if fh:
                    try:
                        fh.write(line)
                    except Exception as e:
                        logger.warning('运行日志写入失败（仅输出到控制台）: %s', e)
                        try:
                            fh.close()
                        except Exception:
                            pass
                        fh = None
            proc.wait()
        finally:
            if _watchdog is not None:
                _watchdog.cancel()
            if proc.stdout:
                proc.stdout.close()
        rc = proc.returncode
    except Exception as e:
        if started:
            # 进程已启动 → 绝不重跑，仅记录并沿用其退出码
            logger.error(f"日志写入异常（进程已启动，不重跑）: {e}")
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            rc = proc.returncode if proc is not None and proc.returncode is not None else 1
        else:
            logger.error(f"子进程未能启动，拒绝无超时回退: {e}")
            rc = 1
    finally:
        dur = time.time() - t0
        if fh:
            try:
                fh.write(f"[{_beijing_now():%Y-%m-%d %H:%M:%S}] {script} "
                         f"退出码: {rc} | 耗时 {dur:.1f}s\n")
            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass

    logger.info(f"{script} 退出码: {rc} | 耗时 {dur:.1f}s | 日志: {log_path}")
    if rc != 0:
        # 明确不自动重试：同一配额日内重试会挤占 eod 自身配额（2026-09-16 事故）
        logger.error(f"{script} 执行失败（退出码 {rc}）。按设计**不自动重试**，"
                     f"请查看 {log_path} 定位原因后再人工决定是否重跑。")
    return rc


# ---- 2026-12-07：尾盘决策前的当日股票池快照 ----
# eod_stock_picker 交付前会跑一次 DataQualityMonitor.universe_provenance_reason：
# 行情 DataFrame 必须带 universe_snapshot_id / universe_observed_at /
# universe_source / universe_codes，而这些属性只在 core.data_engine 读到
# universe_v5.db 里「当日且 30 分钟内」的快照时才会挂上
# （core/v5_universe_cache.py::read_universe，max_age_seconds=1800）。
# 没有这条快照，模型与数据都对也照样被熔断成「仅供参考」的参考简报。
# 2026-11-10 之后再没有一次正式推荐，根因就在这里：快照只在手工跑
# prewarm_v5_universe.py 时产生，当时没有任何一条定时任务负责它（2026-12-07 已加）。
# 实测采集一次 85~143 秒（akshare 分页 18 段；2026-12-07 两次分别 109.6 / 107.2 秒）。
# 这一段若落在 14:46–14:57 的窗口里，会直接吃掉一半余量，所以另配了一条 14:28 的
# 预采定时任务（当日快照 30 分钟内有效），这里只是兜底。
UNIVERSE_PREWARM_TIMEOUT_S = 300


def _universe_db_path() -> str:
    return os.path.join(PROJECT_ROOT, 'data', 'cache', 'universe_v5.db')


def _universe_snapshot_reason(now=None) -> str:
    """当日股票池快照不可用时返回原因，可用返回空串。只读，不写库。"""
    now = now or _beijing_now()
    try:
        from core.v5_universe_cache import read_universe
        if read_universe(_universe_db_path(), as_of=now):
            return ''
    except (OSError, ValueError) as exc:
        return '股票池快照读取失败：%s' % exc
    return '当日股票池快照缺失或已超过 30 分钟'


def _ensure_universe_snapshot(now=None) -> bool:
    """保证 universe_v5.db 里有当日新鲜快照；采集不起来就返回 False。

    不阻断尾盘任务：快照拿不到时子进程会自己把正式推荐熔断成参考简报，
    照实降级比整条链路不跑更可追溯（与 _precheck_quota 同一个取向）。
    """
    now = now or _beijing_now()
    reason = _universe_snapshot_reason(now)
    if not reason:
        return True
    logger.info('当日股票池快照不可用（%s），先采集一次', reason)
    # 采集走 akshare，不消耗 AShareHub 配额，所以允许再试一次（共两次）。
    # eod 自身的失败不重试（那是配额事故的成因），这一条不属于那个范畴：
    # 拿不到快照等于当天必然没有正式推荐，多试一次的代价远小于空跑的代价。
    for attempt in (1, 2):
        # 第二次放开 09:00~14:57 的窗口限制：第一次可能 14:56 起跑、跑完已过
        # 14:57，严格窗口检查会把它直接判失败，于是连「快照留痕」都没有。
        # 放开之后快照能落库（observed 仍是真实完成时间），当日照样走参考
        # 简报，但至少这条数据线不断。
        extra = [] if attempt == 1 else ['--allow-any-time']
        rc = _run('prewarm_v5_universe.py', extra, timeout_s=UNIVERSE_PREWARM_TIMEOUT_S)
        if rc == 0 and not _universe_snapshot_reason(_beijing_now()):
            return True
        logger.error('股票池快照采集第 %d 次失败（退出码 %s）', attempt, rc)
    logger.error('股票池快照仍不可用，本次正式推荐会被熔断成参考简报')
    return False


def _prepare_audit_chain_env(now=None) -> dict:
    """给 eod 子进程补上「证据链」环境变量，返回注入的键值（便于日志与测试）。

    背景（2026-12-08 查明）：影子数据线自 2026-12-04 起全线停摆。
    原因是 scripts/eod_stock_picker.py 的证据写入函数第一句就是
    `run_id = os.environ.get('V5_SCHEDULER_RUN_ID')`，为空直接 return ——
    而这个变量在整个仓库里只有一个写入点：scripts/run_v5_production.py:115。
    那条审计入口依赖 Windows 计划任务 StockPickerV5Production（schtasks 实测不存在）
    + 登录会话守护进程 run_v5_scheduler_daemon.py（心跳停在 2026-12-05T19:03:59，
    PID 15516 已不存在）。于是 14:46 这条 DSH 定时链路虽然每天在跑，却
    从不写 intraday_quotes_v5 / tail_shadow_v5 / model_shadow_v5，
    predictions.db 里的 prediction_provenance_v5 / recommendation_artifacts_v5 /
    recommendation_outbox_v5 三张表全为 0 行 —— 每笔推荐都无法回溯到
    「当时那一帧行情快照 + 当时的特征 spec」。

    为什么不直接改成调 run_v5_production.py：那条入口有 job_lock +
    receipts 去重（同日 successful_receipt → duplicate_suppressed，直接 exit 0），
    且它要求 host 简报 payload 的 status ∈ (formal, reference)，失败即熔断。
    把它塞进 14:46 这条链路，等于让「证据缺失」重新变成「今天没有简报」。

    返回值交给 _run(..., extra_env=...)，只对 eod 这一个子进程生效；
    **不改父进程的 os.environ**（早前版本那样做会在测试进程里全局污染，
    让后续用例误判「排程运行」与「宽松模式」，成片失败）。
    同时置 V5_EVIDENCE_STRICT=0（宽松模式）：证据写失败或快照不具备正式
    决策资格时只记录、不把推荐替换成 skip_reason。严格模式留给
    run_v5_production.py（不设这个变量即严格，与既有测试契约一致）。
    """
    if not _maintenance_flag('eod_audit_chain', True):
        logger.info('证据链注入已关闭（maintenance.eod_audit_chain=false）')
        return {}
    if os.environ.get('V5_SCHEDULER_RUN_ID'):
        # 已经由更上层的审计入口注入，绝不覆盖（run_id 是回溯主键）。
        logger.info('证据链已由上层运行标识提供: %s', os.environ['V5_SCHEDULER_RUN_ID'])
        return {}
    import uuid
    run_id = str(uuid.uuid4())
    cache_dir = os.path.join(PROJECT_ROOT, 'data', 'cache')
    injected = {
        'V5_SCHEDULER_RUN_ID': run_id,
        'V5_SCHEDULED_DATE': (now or _beijing_now()).date().isoformat(),
        'V5_SCHEDULER_TRIGGER': 'daily_job',
        'V5_TAIL_SHADOW_DB': os.environ.get('V5_TAIL_SHADOW_DB')
                             or os.path.join(cache_dir, 'tail_shadow_v5.db'),
        'V5_MODEL_SHADOW_DB': os.environ.get('V5_MODEL_SHADOW_DB')
                              or os.path.join(cache_dir, 'model_shadow_v5.db'),
        # 2026-12-08：只在上游没给时补默认值。此前无条件写 '0'，把上游明确要求的
        # 严格模式覆盖成了宽松模式，与 docstring「不设这个变量即严格」自相矛盾。
        'V5_EVIDENCE_STRICT': os.environ.get('V5_EVIDENCE_STRICT') or '0',
    }
    challenger = os.path.join(PROJECT_ROOT, 'references',
                              'v5_elastic_net_proxy_artifact_20261204.json')
    if os.path.exists(challenger):
        injected['V5_MODEL_CHALLENGER_ARTIFACT'] = challenger
    strict = (injected.get('V5_EVIDENCE_STRICT') or '0') != '0'
    logger.info('证据链已启用（%s模式）: run_id=%s', '严格' if strict else '宽松', run_id)
    return injected


def _run_eod(*, host_briefing=False) -> int:
    """交易日短线简报，正式推荐时效由子进程校验。"""
    from core.trading_calendar import is_trading_day_readonly
    now = _beijing_now()
    if is_trading_day_readonly(now.date()) is not True:
        logger.error('交易日历未知或非交易日，拒绝尾盘任务')
        return 1
    _ensure_universe_snapshot(now)
    _precheck_quota()
    audit_env = _prepare_audit_chain_env(now)
    # Let the child finish its reference briefing if it starts late or crosses
    # the formal window. The normal watchdog still bounds a hung child.
    from reports.short_delivery import (CHILD_RESULT_PREFIX, HOST_BRIEFING_PREFIX,
                                        read_current_briefing, save_expired_reference)
    records = []

    def collect(line):
        if line.startswith(CHILD_RESULT_PREFIX):
            records.append(line[len(CHILD_RESULT_PREFIX):])

    rc = _run('eod_stock_picker.py', ['--mode', 'short'], output_sink=collect,
              extra_env=audit_env)
    if rc != 0:
        return rc
    reports_dir = os.path.join(PROJECT_ROOT, 'data', 'reports')
    finished = _beijing_now()
    try:
        result = read_current_briefing(records, reports_dir, started_at=now, finished_at=finished)
        if result['status'] == 'formal':
            finished = _beijing_now()
            if finished.date() != now.date():
                raise ValueError('简报校验时已跨过北京时间运行日期')
            result['checked_at_beijing'] = finished.isoformat()
            if finished >= datetime.fromisoformat(result['valid_until_beijing']):
                result['status'] = 'formal_expired'
        if result['status'] == 'formal_expired':
            result = save_expired_reference(result, reports_dir, finished)
    except (OSError, ValueError, TypeError) as exc:
        logger.error('本次简报交付验证未通过：%s', exc)
        return 1
    if not host_briefing and result['briefing_text'] is not None:
        _write_console(result['briefing_text'])
    print(HOST_BRIEFING_PREFIX + json.dumps(result, ensure_ascii=True), flush=True)
    receipt = {key: value for key, value in result.items() if key != 'briefing_text'}
    receipt.update(started_at_beijing=now.isoformat(), parent_pid=os.getppid())
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, f'daily_job_{now:%Y%m%d}.log'), 'a', encoding='utf-8') as log:
            log.write('V5_LOCAL_HANDOFF ' + json.dumps(receipt, ensure_ascii=True) + '\n')
    except OSError as exc:
        logger.warning('本机简报核验记录写入失败：%s', exc)
    return 0


# ---- 2026-12-05：盘后回填与备料（2026-12-06 起只备料，不再产出清单）----
AFTERCLOSE_START_HHMM = 1505      # 北京时间 15:05 之后才允许盘后备料


def _afterclose_due(now=None) -> bool:
    """盘后备料是否到点：北京时间 15:05 之后（当日日线已落库）。"""
    now = now or _beijing_now()
    return now.hour * 100 + now.minute >= AFTERCLOSE_START_HHMM


def _run_after_close_picks(*, host_briefing=False) -> int:
    """盘后回填与备料：补全市场日线 + 四条数据线，不出任何清单。

    这里**不产出任何清单**。尾盘那一步（14:45–14:56）才产出清单，见 _run_eod()。
    盘后这一步只负责「明天尾盘决策要用的数据」与「需要日频累积的数据」：
      1. 完整日线（20 日均额分位与量比都要用它）；
      2. 备份 predictions.db（实盘唯一真源）；
      3. 估值快照 valuation_snapshot（size / PE / PB 的 point-in-time 线）；
      4. 漂移监控日度样本 drift_daily_sample；
      5. 候选池 5 分钟线（minute_history_v5.db，可执行性研究的底料）；
      6. v5 日线快照（阶段 0.1；当天桶由 19:05 的 nightly 补，这里只补历史深度）。

    失败语义：
      · 日线补不齐 / 覆盖率过低 → 打印原因并返回 1（明天只能拿残截面选股）；
      · 其余四步失败 → 只 warning，返回 0（数据积累不拖垮备料）。
    """
    print('=' * 72, flush=True)
    print(f'[{_beijing_now():%Y-%m-%d %H:%M:%S}] 盘后回填与备料', flush=True)
    print('=' * 72, flush=True)

    # 先补日线：kline_cache 的全市场刷新只在周日做一次，周一到周四盘后必然落后；
    # 明天 14:50 的决策只吃这个库的完整日线，补不齐就等于拿上周的截面选股。
    kline_rc, kline_last = _refresh_kline_cache()
    kline_expected = _expected_kline_date()
    # 2026-12-08：库为空/读不到时 kline_last 是空串，此前 `kline_last and ...` 直接短路，
    # 覆盖率那一道也因为 day 未知返回 None 而短路 —— 两道闸门同时失效、一路 return 0，
    # 日志只说「已补到」。其余数据线照旧执行（备份/估值/分钟线本身仍有价值），
    # 但这一次备料必须判成未完成，否则明天 14:46 会拿空库选股而没人知道。
    kline_unverified = not kline_last
    if kline_unverified:
        logger.error(f'日线库读不到最新日期（补齐退出码 {kline_rc}）：'
                     f'{kline_expected} 是否补齐无法验证')
        print(f'[盘后备料] 警告：日线库为空或不可读，无法验证 {kline_expected} 是否补齐；'
              f'其余数据线照常执行，本次备料判为未完成。', flush=True)
    elif kline_last < kline_expected:
        logger.error(f'日线未补齐：最新 {kline_last} 落后于应覆盖 {kline_expected}'
                     f'（补齐退出码 {kline_rc}）→ 备料失败')
        print(f'[盘后备料] 日线未补齐（最新 {kline_last} < 应覆盖 {kline_expected}）。',
              flush=True)
        return 1
    # 日期达标不等于截面完整（2026-12-06）。补齐脚本已经按覆盖率决定要不要重拉，
    # 这里再量一次：已经补过的一天才走得到这里，覆盖率若还低就说明补写没成功。
    # 高门槛拦下（宁缺不错），中间区只警告——正常日 99.3%~99.6%，低于 80% 的截面
    # 连池子都凑不出来，明天的尾盘单票只会选在残缺口径上。
    _cov = _kline_coverage(kline_expected)
    if _cov is not None and _cov < KLINE_MIN_COVERAGE:
        logger.error(f'日线覆盖率过低：{kline_expected} 只有 {_cov:.2%} 的股票有日线'
                     f'（下限 {KLINE_MIN_COVERAGE:.0%}）→ 备料失败')
        print(f'[盘后备料] 日线覆盖率过低（{_cov:.2%} < {KLINE_MIN_COVERAGE:.0%}）。',
              flush=True)
        return 1
    if _cov is not None and _cov < 0.98:
        print(f'[盘后备料] 警告：{kline_expected} 的日线覆盖率 {_cov:.2%} 低于正常水平'
              f'（约 99.3%~99.6%），明天的候选可能基于残缺口径，请人工确认。', flush=True)

    # 2026-12-07 修复：交易日这些数据线此前一条都不写。
    # self-made 日志实测：auto 模式在 :839-849 的交易日分支里 return 掉，
    # 于是 :882 的 snapshot_valuation_daily.py 只会在节假日跑到；而 afterclose
    # 分支（:832）又直接 return 到这里，同样不写。结果 valuation_snapshot /
    # drift_daily_sample 双双停在 2026-11-10，size 因子失去 point-in-time 累积。
    # 现在把这两条数据线并入盘后备料：日期与覆盖率都已达标，属于「明天要用 / 要攒」的数据。
    _refresh_db_backup()
    _refresh_valuation_snapshot()
    _refresh_drift_samples()
    _refresh_minute_history()

    # 最后补 v5 日线快照（阶段 0.1）：日期与覆盖率都已达标，这里是数据积累，
    # 失败只 warning —— 快照落后一天不该把备料判成失败。
    _refresh_v5_prewarm()
    return 1 if kline_unverified else 0


# ---- T10（2026-09-17）：周日全市场 K 线预取调度 ----
def _is_sunday(date_str: str) -> bool:
    """判断给定日期是否为周日（weekday()==6）。非法日期回退 False。"""
    try:
        return datetime.strptime(date_str, '%Y-%m-%d').weekday() == 6
    except Exception:
        return False


def _maintenance_flag(key: str, default: bool = True) -> bool:
    """读取 config.yml 的 maintenance.<key> 开关（默认按 default）。

    读取/解析失败时返回 default（保守：数据积累类任务宁开不关）。
    """
    try:
        import yaml
        cfg_path = os.path.join(PROJECT_ROOT, 'config.yml')
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding='utf-8') as f:
                cfg = yaml.safe_load(f) or {}
            return bool(cfg.get('maintenance', {}).get(key, default))
    except Exception:
        pass
    return default


def _weekly_kline_prefetch_enabled() -> bool:
    """读取 config.yml 的 maintenance.weekly_kline_prefetch（默认开）。

    读取/解析失败时保守返回 True（周日仍执行预取，防 kline_cache 塌缩优先于关闭开关）。
    """
    return _maintenance_flag('weekly_kline_prefetch', True)


# ---- 2026-12-05：盘后决策前的日线补齐 ----
# kline_cache 的全市场刷新只在周日由 prefetch_kline_fullmarket.py 做一次，
# 周一到周四盘后必然落后一个交易日以上；而 14:50 的尾盘单票只吃这个库的完整日线。
# 不补就等于拿上周的日线选出今天那只票——日期看起来对，内容全是旧的。
KLINE_UPDATE_TIMEOUT_S = 1200     # 全市场 5224 只、每条 8 根日K，实测 12 并发 93s、0 失败
# 2026-12-06 删掉 TRACK_PICKS_TIMEOUT_S：track_picks.py 已随盘后清单一起下线。
# 应覆盖交易日的全市场日线覆盖率下限（2026-12-06）。正常日 99.3%~99.6%；
# 低于这条线说明补齐没成功、截面是残的，宁可当天判备料失败。
KLINE_MIN_COVERAGE = 0.80

# v5 日线预热（阶段 0.1）的超时：2026-12-06 冷启动跑完后，每次「已就绪」复查
# 约 96 秒（要读 5222 只快照），增量批次约 400 秒；与守护进程的
# KLINE_PREWARM_TIMEOUT_SECONDS 保持一致。
KLINE_PREWARM_TIMEOUT_S = 900
# 候选池 5 分钟线：约 210 只、16 并发实测 5 分钟左右，留 3 倍余量。
MINUTE_COLLECT_TIMEOUT_S = 900

# 当日日线等多久、每轮重补隔多久。新浪的日K是收盘后异步落盘的：补齐脚本按
# 「最近交易日」判 already_current，15:30 跑的时候库里最新往往还停在前一天，
# 而清单要的是今天的收盘截面。等到落库为止（每轮重跑一次补齐脚本，单轮全市场
# 12 并发约 100 秒），等不到就照实拦下（宁缺不错）。
KLINE_SYNC_WAIT_S = 900
KLINE_SYNC_POLL_S = 60.0


def _kline_db_path() -> str:
    return os.path.join(PROJECT_ROOT, 'data', 'cache', 'kline_cache.db')


def _kline_last_date() -> str:
    """kline_cache 里最新的一根日线日期（ISO 字符串，读不到返回空串）。

    只读打开（mode=ro），不触发 WAL checkpoint，也不与写入方抢锁。
    """
    db = _kline_db_path()
    if not os.path.exists(db):
        return ''
    import sqlite3
    uri = 'file:%s?mode=ro' % db.replace(os.sep, '/').replace('\\', '/')
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        row = conn.execute('SELECT MAX(date) FROM kline_cache').fetchone()
        return str(row[0]) if row and row[0] else ''
    except Exception as exc:  # noqa: BLE001 - 读不到就让调用方按“未知”处理
        logger.warning(f'kline_cache 最新日期读取失败：{exc}')
        return ''
    finally:
        if conn is not None:
            conn.close()


def _expected_kline_date() -> str:
    """盘后决策这天，kline_cache 至少应该覆盖到的交易日（周末回退到上周五）。"""
    today = _beijing_now().date()
    try:
        from core.trading_calendar import last_trading_day
        expected = last_trading_day(today)
    except Exception:  # noqa: BLE001 - 日历不可用时退回自然日，宁可严格也不放宽
        expected = None
    return expected.isoformat() if expected else today.isoformat()


def _sync_kline_until(expected: str, *, timeout_s: int = KLINE_SYNC_WAIT_S,
                      interval_s: float = KLINE_SYNC_POLL_S, fetch=None) -> tuple:
    """反复补日线直到 kline_cache 覆盖到 expected 或超时，返回 (退出码, 最新日期, 是否达到)。

    为什么是「重补」而不是「干等」：库里那一天不会自己出现——15:30 之后没有别的
    写方，光轮询 SELECT MAX(date) 只会空转到超时。所以每轮都再跑一次补齐脚本
    （单轮全市场 12 并发约 100 秒；回执说覆盖不足，就说明新浪今天那根还没发布）。

    为什么需要等：`update_kline_daily.py` 的 already_current 判据是「库里最新一天
    不早于最近交易日」，而 15:30 那一刻最近交易日就是今天、今天那根却还没发布：
    回执要么报 already_current、要么报覆盖不足，日期都不推进，闸门就一直拦。
    """
    deadline = time.monotonic() + max(0, timeout_s)
    rc = 0
    rounds = 0
    last = _kline_last_date()
    while last and last < expected and time.monotonic() < deadline:
        rounds += 1
        print(f'[盘后备料] {expected} 的日线仍未落盘（最新 {last}），第 {rounds} 次重补',
              flush=True)
        time.sleep(interval_s)
        # 每轮的超时也要服从总窗口：单轮补齐最长 1200 秒，不夹住的话整个等待
        # 会变成「900 秒窗口 + 最后一轮 1200 秒」，把 15:30 的清单推到 16:05 之后。
        budget = max(30, int(deadline - time.monotonic()))
        if fetch is None:
            rc = _run('update_kline_daily.py', [],
                      timeout_s=min(KLINE_UPDATE_TIMEOUT_S, budget))
        else:
            rc = fetch()
        last = _kline_last_date()
    return rc, last, bool(last and last >= expected)


def _refresh_kline_cache() -> tuple:
    """盘后备料前把 kline_cache 补到最近交易日，返回 (退出码, 补齐后的最新日期)。

    失败不在这里判定（由调用方按日期是否达标决定是否继续）：
    补写本身返回非 0 但缓存已经够新（例如回执写失败）时不应阻断备料。
    """
    if not _maintenance_flag('afterclose_kline_update', True):
        logger.info('maintenance.afterclose_kline_update 关闭 → 跳过日线补齐')
        return 0, _kline_last_date()
    print('-' * 72, flush=True)
    print('[盘后备料] 先补齐 kline_cache 全市场日线（否则明天会用旧日线选股）', flush=True)
    rc = _run('update_kline_daily.py', [], timeout_s=KLINE_UPDATE_TIMEOUT_S)
    last = _kline_last_date()
    expected = _expected_kline_date()
    print(f'[盘后备料] 日线最新 {last or "（空）"} ｜ 应覆盖到 {expected} ｜ 补齐退出码 {rc}',
          flush=True)
    if last and last < expected:
        # 补齐脚本没能把日期推进到今天：多半是当天那根还没落盘。等到落库为止。
        print(f'[盘后备料] 日线还停在 {last}，等 {expected} 落盘'
              f'（最多 {KLINE_SYNC_WAIT_S} 秒，每轮重补一次）', flush=True)
        rc, last, landed = _sync_kline_until(expected)
        if landed:
            print(f'[盘后备料] 已补到 {last} ｜ 退出码 {rc}', flush=True)
        else:
            print(f'[盘后备料] 等了 {KLINE_SYNC_WAIT_S} 秒，{expected} 的日线仍未落盘'
                  f'（最新 {last or "（空）"}）', flush=True)
    coverage = _kline_coverage(expected)
    if coverage is not None:
        print(f'[盘后备料] 应覆盖日 {expected} 的全市场覆盖率 {coverage:.2%}'
              f'（正常日约 99.3%~99.6%）', flush=True)
    return rc, last


def _kline_coverage(day: str) -> float:
    """应覆盖交易日那天、库里有多少比例的股票有日线（读不到返回 None）。

    2026-12-06 新增：日期达标不等于截面完整。全市场预取跑到一半被杀时，last
    是今天，缺的却是几千只票。补齐闸门只看日期，就是这次要曝光的那个缝隙；
    这里把它量成一行百分比，正常日稳定在 99.3%~99.6%，掉到 90% 以下一眼能看见。
    """
    db = _kline_db_path()
    if not day or not os.path.exists(db):
        return None
    import sqlite3
    uri = 'file:%s?mode=ro' % db.replace(os.sep, '/').replace('\\', '/')
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        total = conn.execute('SELECT COUNT(DISTINCT code) FROM kline_cache').fetchone()
        total = int(total[0]) if total and total[0] else 0
        if not total:
            return None
        row = conn.execute('SELECT COUNT(DISTINCT code) FROM kline_cache WHERE date = ?',
                           (day,)).fetchone()
        covered = int(row[0]) if row and row[0] else 0
        return covered / total
    except Exception as exc:  # noqa: BLE001 - 覆盖率只是旁证，读不到不影响清单
        logger.warning(f'kline_cache 覆盖率读取失败：{exc}')
        return None
    finally:
        if conn is not None:
            conn.close()


def _prewarm_summary() -> str:
    """读 v5 预热回执的一行摘要（读不到不影响主流程）。

    连续成功天数是阶段 0.1 的验收口径（连续 5 个交易日 success=true）：回执每天被
    整份覆盖，所以这个数字由 prewarm 自己按交易日累积在 history 里。
    """
    path = os.path.join(RUN_STATE_DIR, 'v5_kline_prewarm.json')
    try:
        with open(path, encoding='utf-8') as stream:
            rec = json.load(stream)
        deep = rec.get('deep_coverage')
        rate = '%.2f%%' % (float(deep) * 100) if isinstance(deep, (int, float)) else '未知'
        streak = rec.get('success_streak')
        days = '%d/5 天' % streak if isinstance(streak, int) else '未知'
        return '状态 %s ｜ 深度覆盖 %s ｜ 连续成功 %s' % (
            rec.get('status') or '未知', rate, days)
    except Exception as exc:  # noqa: BLE001 - 回执只是旁证，读不到不影响预热本身
        logger.warning(f'v5 预热回执读取失败：{exc}')
        return '回执不可读'


def _refresh_db_backup() -> int:
    """交易日盘后备份 predictions.db（实盘唯一真源）。

    2026-12-07 之前这份备份只在节假日的维护路径里跑，交易日（真正会写
    predictions 的日子）从不备份：实测 data/backup 里最新一份停在
    predictions_20261206.db，12-07 当天的写入没有快照。备份幂等（同日覆盖
    同一文件）、用 sqlite backup API + integrity_check，失败只 warning。
    开关 maintenance.daily_db_backup（默认开）。
    """
    if not _maintenance_flag('daily_db_backup', True):
        logger.info('maintenance.daily_db_backup 关闭 → 跳过 predictions 备份')
        return 0
    print('-' * 72, flush=True)
    print('[盘后备料] 备份 predictions.db', flush=True)
    try:
        rc = _run('backup_predictions.py', ['--keep', '14'], timeout_s=600)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f'predictions 备份异常：{exc}')
        return 1
    if rc != 0:
        logger.warning(f'predictions 备份返回 {rc}（不影响主任务结果）')
    return rc


def _refresh_valuation_snapshot() -> int:
    """交易日盘后落当日市值/估值快照（size / PE / PB 的 point-in-time 数据线）。

    2026-12-07 之前这条只在节假日的维护路径里跑，交易日从不执行，
    `valuation_snapshot` 从 2026-11-10 起断档。开关
    maintenance.daily_valuation_snapshot（默认开）。
    """
    if not _maintenance_flag('daily_valuation_snapshot', True):
        logger.info('maintenance.daily_valuation_snapshot 关闭 → 跳过估值快照')
        return 0
    print('-' * 72, flush=True)
    print('[盘后备料] 追加每日市值/估值快照（P5 数据线）', flush=True)
    try:
        rc = _run('snapshot_valuation_daily.py', [], timeout_s=600)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f'估值快照异常：{exc}')
        return 1
    if rc != 0:
        logger.warning(f'估值快照写入返回 {rc}（不影响主任务结果）')
    return rc


def _refresh_drift_samples() -> int:
    """盘后补算漂移监控的日度样本（feedback/drift_sample.py）。

    该采样原本只在尾盘正式推荐那一步顺带触发；一旦当天没有正式推荐就整段
    不执行，`drift_daily_sample` 同样停在 2026-11-10。这里是纯本地计算
    （候选池 × kline_cache），零联网、幂等，失败只 warning。
    """
    if not _maintenance_flag('afterclose_drift_samples', True):
        logger.info('maintenance.afterclose_drift_samples 关闭 → 跳过漂移采样')
        return 0
    print('-' * 72, flush=True)
    print('[盘后备料] 补算漂移监控日度样本', flush=True)
    try:
        rc = _run('seed_drift_samples.py', [], timeout_s=600)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f'漂移样本补算异常：{exc}')
        return 1
    if rc != 0:
        logger.warning(f'漂移样本补算返回 {rc}（不影响主任务结果）')
    return rc


def _refresh_minute_history() -> int:
    """盘后采集候选池 + 当日热榜的 5 分钟线（minute_history_v5.db）。

    为什么需要：日线回答不了「14:46 那一刻这只票能不能按看到的价格成交」。
    2026-12-08 体检时该库只有 3,940 根、停在 2026-11-16 —— 库和下游分析
    （core/five_minute_coverage_v5.py 等）都写好了，缺的只是日常采集。

    范围只取候选池 + 当日热榜（约 210 只，实测 16 并发 5 分钟左右、约
    0.2MB/日）：可执行性研究关心的是「今天真正考虑过的票」，全市场采集
    成本高 20 倍而边际信息很低（需要时手工跑 --scope market）。

    失败只 warning：分钟线是可执行性研究的积累，不该拖垮当天的盘后备料。
    """
    if not _maintenance_flag('afterclose_minute_history', True):
        logger.info('maintenance.afterclose_minute_history 关闭 → 跳过分钟线采集')
        return 0
    print('-' * 72, flush=True)
    print('[盘后备料] 采集候选池 5 分钟线（可执行性研究的底料）', flush=True)
    try:
        rc = _run('collect_v5_minutes_pool.py', ['--scope', 'pool', '--workers', '16'],
                  timeout_s=MINUTE_COLLECT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f'分钟线采集异常：{exc}')
        return 1
    if rc != 0:
        logger.warning(f'分钟线采集返回 {rc}（不影响主任务结果）')
    return rc


def _refresh_v5_prewarm() -> int:
    """盘后补 v5 日线快照（阶段 0.1），返回预热脚本的退出码。

    为什么放在本进程而不是只靠守护进程：`run_v5_scheduler_daemon.py` 挂在用户
    登录会话上，退出登录就没了（2026-12-05 19:05 起它已停，心跳停在
    2026-12-05T19:03:59）；而这条链路由 15:30 的定时任务驱动，交易日天天都会醒。

    失败只 warning：预热写的是 v5 库的 60 根历史，今日清单已经落盘；它决定的是
    明天的因子历史深度，不该让今天的交付变成失败。
    """
    if not _maintenance_flag('afterclose_v5_prewarm', True):
        logger.info('maintenance.afterclose_v5_prewarm 关闭 → 跳过 v5 日线预热')
        return 0
    print('-' * 72, flush=True)
    print('[盘后备料] 补 v5 日线快照（60 根历史，供因子面板补位）', flush=True)
    try:
        rc = _run('prewarm_v5_kline.py', [], timeout_s=KLINE_PREWARM_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f'v5 日线预热异常：{exc}')
        return 1
    print('[盘后备料] v5 日线预热退出码 %d ｜ %s' % (rc, _prewarm_summary()), flush=True)
    if rc != 0:
        logger.warning(f'prewarm_v5_kline.py 返回 {rc}（不影响备料结果）')
    return rc


def _run_nightly() -> int:
    """19:00 之后的收尾预热：补当天 V5 日线快照 + 估值快照。

    为什么必须单独一条：scripts/prewarm_v5_kline.py 的 PUBLISH_READY_TIME 是
    19:00，15:30 的盘后链路跑预热时 baostock 还没发布当天日线，_published_day
    会把 required 退回上一交易日，于是**当天桶永远写不出来**。而次日 14:46
    决策时 DataEngine._required_kline_date(次日) 恰好指向当天，
    get_kline(require_provenance=True, cache_only=True) 就整市场读空，
    amount_factor_coverage_reason 判 0/N → 「数据质量熔断：真实成交额历史
    覆盖不足」。2026-12-07 实测：库里只有 2026-12-04 一个 required_date 桶，
    12-08 的 required(12-07) 缺失；21:00 手工跑一次才补上 5219 只。
    """
    now = _beijing_now()
    if now.hour < 19:
        logger.error('夜间预热须在19:00之后启动（当前 %s）', now.strftime('%H:%M'))
        return 1
    from core.trading_calendar import is_trading_day_readonly
    if is_trading_day_readonly(now.date()) is not True:
        logger.info('夜间预热：今日非交易日，无需补当天日线')
        print('[夜间预热] 今日非交易日，跳过。', flush=True)
        return 0
    print('[夜间预热] 补当天 V5 日线快照（19:00 后 baostock 才发布）+ 估值快照', flush=True)
    rc = _refresh_v5_prewarm()
    # 估值快照在这里重跑一次是**兜底**不是重复：15:30 那条链路只要日线没补齐
    # （_run_after_close_picks 在覆盖率不足时直接 return 1）就根本走不到估值快照，
    # 而 snapshot_valuation_daily 是 INSERT OR REPLACE 的幂等写入，重跑 4~5 秒。
    _refresh_valuation_snapshot()
    if rc != 0:
        logger.error('夜间预热失败：v5 日线快照未补齐（退出码 %s）', rc)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='每日统一调度入口')
    parser.add_argument('--time-mode',
                        choices=['auto', 'eod', 'afterclose', 'prefetch', 'maintenance', 'nightly'],
                        default='auto')
    parser.add_argument('--host-briefing', action='store_true', help='仅输出结构化的本次简报，省略人读正文')
    parser.add_argument('--scheduled-date', type=date.fromisoformat, help='宿主提供的原排程北京时间日期')
    args = parser.parse_args()
    if args.host_briefing and args.time_mode not in ('auto', 'eod', 'afterclose'):
        parser.error('--host-briefing 仅用于 auto / eod / afterclose')
    if args.scheduled_date is not None:
        if not args.host_briefing:
            parser.error('--scheduled-date 仅用于宿主交付')
        now = _beijing_now()
        if now.date() != args.scheduled_date:
            from reports.short_delivery import HOST_BRIEFING_PREFIX

            result = {'version': 1, 'status': 'no_new_report', 'date': now.date().isoformat(),
                      'scheduled_date': args.scheduled_date.isoformat(), 'reason': 'scheduled_date_mismatch',
                      'checked_at_beijing': now.isoformat(), 'briefing_path': None, 'briefing_sha256': None,
                      'briefing_text': None, 'valid_until_beijing': None}
            print(HOST_BRIEFING_PREFIX + json.dumps(result, ensure_ascii=True), flush=True)
            return 0

    _prune_logs()

    # 加载 ASHAREHUB_API_KEY（cron 环境不 source bashrc）
    if not os.environ.get('ASHAREHUB_API_KEY'):
        try:
            import re
            for p in (os.path.expanduser('~/.bashrc'), '/c/Users/Administrator/.bashrc'):
                try:
                    with open(p, encoding='utf-8') as f:
                        _src = f.read()
                    # 2026-09-22 修复（缺陷排查 P2-23）：原正则会在**注释行**里命中
                    # （如 `# export ASHAREHUB_API_KEY=旧值`）→ 加载已失效的 key，
                    # 随后 ASHAREHub 四源静默降级。改为锚定行首的可执行 export/赋值。
                    m = None
                    for _line in _src.splitlines():
                        if _line.lstrip().startswith('#'):
                            continue
                        m = re.match(
                            r'\s*(?:export\s+)?ASHAREHUB_API_KEY\s*[=:]\s*["\']?([^"\'\s#]+)',
                            _line)
                        if m:
                            break
                    if m:
                        os.environ['ASHAREHUB_API_KEY'] = m.group(1)
                        break
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"ASHAREHUB_API_KEY 加载失败: {e}")

    from core.trading_calendar import beijing_now
    today = beijing_now().strftime('%Y-%m-%d')

    # 尾盘路径只执行选股；备份和其他维护由独立盘后任务执行。
    if args.time_mode == 'eod':
        return _run_eod(host_briefing=args.host_briefing)
    if args.time_mode == 'nightly':
        return _run_nightly()
    if args.time_mode == 'afterclose':
        if not _afterclose_due():
            logger.error(f'盘后备料须在 {AFTERCLOSE_START_HHMM // 100:02d}:{AFTERCLOSE_START_HHMM % 100:02d} 之后启动')
            return 1
        # 非交易日必须直接结束：面板最后一行就是上一个交易日，selecter 会把那份
        # 清单原样再生成一遍（data_stale_days 甚至是 0），等于把昨天的名单当成
        # 今天的交付出去。定时任务按 MO-FR 触发，节假日它会照常醒来。
        from core.trading_calendar import is_trading_day_readonly as _is_td
        _td = _is_td(today)
        if _td is None:
            logger.error('交易日历不可用，拒绝盘后备料')
            return 1
        if not _td:
            # 2026-12-07：非交易日不再纯跳过。收盘价没有更新，但 V5 日线快照
            # 可能仍缺桶（15:30 预热永远早于 19:00 发布时刻，见 _run_nightly），
            # 补一次是幂等且廉价的：库里已到 60 日深度就直接 already_ready 早退。
            logger.info('今日非交易日：跳过选股，但补一次 V5 日线快照（幂等）')
            print('[盘后备料] 今日非交易日，仅补 V5 日线快照。', flush=True)
            _refresh_v5_prewarm()
            return 0
        return _run_after_close_picks(host_briefing=args.host_briefing)
    if args.time_mode == 'auto':
        from core.trading_calendar import is_trading_day_readonly as is_trading_day
        trading_day = is_trading_day(today)
        if trading_day is None:
            logger.error('交易日历不可用，拒绝自动调度')
            return 1
        if trading_day:
            # 2026-12-06 复原：交易日的尾盘自动调度回到原短线链路（eod_stock_picker.py）。
            # 正式推荐、predictions 落库、drift 采样、run_context 全在它里面——
            # 它才是原项目「预测→验证→校准」闭环的入口，不该被换掉。
            eod_rc = _run_eod(host_briefing=args.host_briefing)
            if eod_rc != 0:
                return eod_rc
            if _afterclose_due():
                # 盘后只备料：补全市场日线、结算账本、补 v5 日线快照。不产出任何清单。
                return _run_after_close_picks(host_briefing=args.host_briefing)
            return 0
    if args.time_mode == 'maintenance' and beijing_now().hour < 15:
        logger.error('盘后维护须在15:00之后启动')
        return 1

    # 2026-12-07：节假日分支每天只跑一次。2026-12-06（周六）实测该分支被执行了
    # 6 轮（27 次子进程、2380 行日志），每轮都因为当日配额已被上一个交易日用完而
    # 打出「可用 0 次 → 本批上限 0 只」空转。这里用一个当日标记文件兜住重复触发；
    # --time-mode maintenance 是人工显式调用，不受此限制。
    if args.time_mode != 'maintenance':
        marker = os.path.join(RUN_STATE_DIR, '_holiday_job_%s.marker' % today)
        if os.path.exists(marker):
            logger.info('今日节假日维护已在 %s 执行过，本次跳过', today)
            print('[节假日维护] 今日已执行过，跳过。', flush=True)
            return 0
        try:
            with open(marker, 'w', encoding='utf-8') as fh:
                fh.write(_beijing_now().isoformat())
        except OSError as exc:
            logger.warning('节假日标记写入失败（不阻断）: %s', exc)

    # 2026-09-18 审查 P1-3：predictions.db 每日备份（实盘唯一真源，此前无任何备份）。
    # 放在主任务**之前**执行——即使当日选股流程失败/中断，也保证有可恢复快照。
    # 失败仅 warning（备份属保障性任务，不应阻断选股）。开关 maintenance.daily_db_backup。
    if _maintenance_flag('daily_db_backup', True):
        logger.info("追加 predictions.db 每日备份（P1-3 修复）")
        brc = _run('backup_predictions.py', ['--keep', '14'])
        if brc != 0:
            logger.warning(f"predictions.db 备份返回 {brc}（不影响主任务）")

    if args.time_mode == 'maintenance':
        main_rc = 0
    else:
        # auto reaches here only after the read-only calendar confirmed a holiday.
        main_rc = _run('prefetch_asharehub.py')

    # T10（2026-09-17）：周日全市场 K 线预取，防 kline_cache 覆盖塌缩。
    # 在现有主任务之后追加；prefetch 脚本自带断点续传（跳过 7 天内已抓的票），
    # 实际增量小。开关 maintenance.weekly_kline_prefetch 默认开。
    if _is_sunday(today) and _weekly_kline_prefetch_enabled():
        logger.info("周日 → 追加全市场 K 线预取（防 kline_cache 覆盖塌缩）")
        krc = _run('prefetch_kline_fullmarket.py', ['--workers', '4'])
        # 主任务失败时优先保留其退出码；主任务成功时以预取结果为准
        main_rc = main_rc if main_rc != 0 else krc

    # P5（2026-09-18）：每日市值/估值快照落库（腾讯行情，免费、零 ASHareHub 配额）——
    # 为 size（精确市值）/PE/PB 因子积累 point-in-time 日频历史，≥60 交易日后可进 OOS
    # 验证 → 权重审批。开关 maintenance.daily_valuation_snapshot（默认开）。
    # 失败不影响主任务退出码（数据积累类任务不应掩盖选股结果）。
    if _maintenance_flag('daily_valuation_snapshot', True):
        logger.info("追加每日市值/估值快照（P5 数据线）")
        vrc = _run('snapshot_valuation_daily.py')
        if vrc != 0:
            logger.warning(f"估值快照写入返回 {vrc}（不影响主任务结果）")

    # 2026-12-07：非交易日（工作日里的节假日）补一次 V5 日线快照。收盘价没变，
    # 但库里可能缺桶，而缺桶会直接导致下一个交易日 14:46 全市场读空并熔断。
    # 预热本身幂等（已到 60 日深度就 already_ready 早退），代价可忽略。
    if _maintenance_flag('afterclose_v5_prewarm', True):
        logger.info("非交易日 → 补一次 V5 日线快照（幂等）")
        _refresh_v5_prewarm()

    # 月度滚动复检（2026-09-18 P5③）：每月 1 日执行 IC 趋势检测 + 降权提案。
    # 开关 maintenance.monthly_review（默认开）。失败不影响主任务退出码。
    if _beijing_now().day == 1 and _maintenance_flag('monthly_review', True):
        logger.info("每月 1 日 → IC 月度滚动复检（降权提案，只读不自动改权重）")
        mrc = _run('monthly_review.py')
        if mrc != 0:
            logger.warning(f"月度复检返回 {mrc}（不影响主任务结果）")

    return main_rc


if __name__ == '__main__':
    with job_lock(os.path.join(PROJECT_ROOT, 'data', 'cache', 'daily_job.lock')) as acquired:
        if not acquired:
            logger.error('另一调度任务仍在运行，本次不启动')
            sys.exit(1)
        sys.exit(main())
