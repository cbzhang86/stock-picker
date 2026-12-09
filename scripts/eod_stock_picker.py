"""
尾盘选股主入口

用法：
  # 运行短线尾盘策略（每日简报模式）
  python scripts/eod_stock_picker.py --mode short

  # 运行长线策略
  python scripts/eod_stock_picker.py --mode long

  # 查看模型状态
  python scripts/eod_stock_picker.py --status

  # 保存简报文件
  python scripts/eod_stock_picker.py --out reports/daily.md
"""

import argparse
import hashlib
import json
import logging
import math
import sqlite3
import sys
import os

# 全局socket超时15秒，防止akshare/mootdx在境外网络挂死
import socket; socket.setdefaulttimeout(15)

# 解决 Windows 控制台 GBK 编码不支持 emoji 的问题
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

# 添加项目根目录到路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import yaml

from strategies.short_term import ShortTermStrategy
from strategies.long_term import LongTermStrategy
from reports.daily_report import DailyReportGenerator
from reports.market_briefing import generate_market_briefing
from reports.decision_onepager import build_decision_onepager, load_run_context
from reports.alerts import evaluate_alerts
from reports.short_reference import short_reference_briefing
from reports.short_delivery import CHILD_RESULT_PREFIX
from feedback.tracker import PredictionTracker
from feedback.optimizer import WeightsOptimizer
from feedback.data_collector import FactorDataCollector
from core.data_engine import DataEngine
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger(__name__)


def _persist_scheduler_quote_frame(frame, received, recommendations, model_rows=None):
    """Persist one exact full-market quote frame used by a V5 run.

    Manual and test invocations remain side-effect free unless the audited
    production runner supplied its run id.  Failure blocks formal output but
    still permits a reference briefing.
    """
    run_id = os.environ.get('V5_SCHEDULER_RUN_ID')
    if not run_id:
        return recommendations
    # 2026-12-08：daily_job 的 14:46 链路会自己注入 run_id（宽松模式），
    # 上限审计入口 run_v5_production.py 不设这个变量 → 保持严格。
    # 宽松模式下「证据写失败」与「快照不具备正式决策资格」都只记录、
    # 不把推荐替换成 skip_reason：那条链路本来就是影子/参考交付，
    # 让证据缺失反过来吃掉整份简报，等于用次要问题否决主要产出。
    strict = os.environ.get('V5_EVIDENCE_STRICT', '1') != '0'
    scheduled = os.environ.get('V5_SCHEDULED_DATE')
    try:
        if frame is None or frame.empty or received is None:
            raise ValueError('生产运行没有完整行情快照')
        if scheduled != received.date().isoformat():
            raise ValueError('生产快照与排程日期不一致')
        from core.data_quality_monitor import DataQualityMonitor
        provenance_reason = DataQualityMonitor.universe_provenance_reason(frame)
        universe = None
        if provenance_reason is None:
            import pandas as pd
            observed = pd.Timestamp(frame.attrs.get('universe_observed_at')).to_pydatetime()
            universe = {'codes': list(frame.attrs['universe_codes']),
                        'snapshot_id': frame.attrs.get('universe_snapshot_id'),
                        'observed_at': observed, 'source': frame.attrs.get('universe_source')}
        _, freshness_reason = DataQualityMonitor.fresh_quotes(frame, received)
        eligibility_reason = provenance_reason or freshness_reason
        decision_eligible = _short_formal_window(received) and eligibility_reason is None
        if not _short_formal_window(received):
            eligibility_reason = '快照完成时已不在正式尾盘窗口'
        from scripts.collect_intraday_quotes import store_snapshot
        path = os.environ.get('V5_INTRADAY_DB') or os.path.join(
            PROJECT_ROOT, 'data', 'cache', 'intraday_quotes_v5.db')
        count = store_snapshot(path, frame, received, universe_snapshot=universe,
                               scheduler_run_id=run_id, decision_eligible=decision_eligible,
                               require_row_receipts=True)
        evidence = {'intraday_snapshot_received_at': received.isoformat(),
                    'intraday_snapshot_rows': count, 'scheduler_run_id': run_id,
                    'intraday_snapshot_decision_eligible': decision_eligible,
                    'intraday_snapshot_eligibility_reason': eligibility_reason}
        for recommendation in recommendations:
            recommendation.update(evidence)
        logger.info('已保存生产同时间行情证据: %s 行，快照 %s', count, received.isoformat())
        shadow_path = os.environ.get('V5_TAIL_SHADOW_DB')
        if decision_eligible and shadow_path:
            try:
                from core.tail_shadow_v5 import record_tail_shadow
                shadow = record_tail_shadow(
                    shadow_path, frame, received, scheduler_run_id=run_id,
                    snapshot_received_at=received)
                evidence['tail_shadow_score_rows'] = shadow['score_rows']
                evidence['tail_shadow_feature_spec_hash'] = shadow['feature_spec_hash']
                for recommendation in recommendations:
                    recommendation.update({
                        'tail_shadow_score_rows': shadow['score_rows'],
                        'tail_shadow_feature_spec_hash': shadow['feature_spec_hash'],
                    })
                logger.info('已保存预注册尾盘影子评分: %s 行', shadow['score_rows'])
            except Exception as exc:
                # Research capture is deliberately non-publishing and cannot
                # convert a valid briefing into a production failure.
                logger.error('尾盘影子评分保存失败（不影响简报）: %s', exc)
        model_shadow_path = os.environ.get('V5_MODEL_SHADOW_DB')
        if decision_eligible and model_shadow_path and model_rows:
            try:
                from core.model_challengers_v5 import load_challenger_artifact
                from core.model_shadow_v5 import record_model_shadow
                artifact_path = os.environ.get('V5_MODEL_CHALLENGER_ARTIFACT')
                artifact = (load_challenger_artifact(artifact_path)
                            if artifact_path else None)
                model_shadow = record_model_shadow(
                    model_shadow_path, model_rows, received,
                    scheduler_run_id=run_id,
                    challenger_artifact=artifact)
                evidence['model_shadow_feature_rows'] = model_shadow['feature_rows']
                evidence['model_shadow_feature_spec_hash'] = model_shadow['feature_spec_hash']
                for recommendation in recommendations:
                    recommendation.update({
                        'model_shadow_feature_rows': model_shadow['feature_rows'],
                        'model_shadow_feature_spec_hash': model_shadow['feature_spec_hash'],
                    })
                logger.info('已保存真实尾盘模型挑战者因子矩阵: %s 行',
                            model_shadow['feature_rows'])
                if model_shadow['challenger_models']:
                    logger.info('已保存冻结挑战者前向分数: %s',
                                ','.join(model_shadow['challenger_models']))
            except Exception as exc:
                logger.error('模型挑战者因子矩阵保存失败（不影响简报）: %s', exc)
        if not decision_eligible and any(rec.get('code') for rec in recommendations):
            status = recommendations[0].get('data_source_status') if recommendations else None
            if strict:
                return [{'skip_reason': '生产快照不具备正式决策资格：' + str(eligibility_reason),
                         'data_source_status': status, **evidence}]
            logger.warning('生产快照不具备正式决策资格（宽松模式，仅记录）: %s',
                           eligibility_reason)
            evidence['evidence_eligibility_blocked'] = str(eligibility_reason)
            for recommendation in recommendations:
                recommendation['evidence_status'] = 'not_eligible'
        return recommendations
    except Exception as exc:
        status = recommendations[0].get('data_source_status') if recommendations else None
        if not strict:
            logger.error('生产同时间行情证据写入失败（宽松模式，仅记录）: %s', exc)
            for recommendation in recommendations:
                recommendation['evidence_error'] = str(exc)[:200]
                recommendation['evidence_status'] = 'write_failed'
            return recommendations
        logger.error('生产同时间行情证据写入失败，正式推荐熔断: %s', exc)
        return [{'skip_reason': '生产快照证据熔断：' + str(exc), 'data_source_status': status}]


def _persist_scheduler_snapshot(strategy, recommendations):
    """Persist the exact strategy snapshot used by a scheduled V5 run."""
    return _persist_scheduler_quote_frame(
        getattr(strategy, '_last_quote_snapshot', None),
        getattr(strategy, '_last_quote_completed_at', None),
        recommendations,
        model_rows=(getattr(strategy, '_last_diagnostics', None) or {}).get('top_pool'),
    )


def _collect_reference_quotes():
    """Fetch a lightweight reference snapshot and retain it as ineligible evidence."""
    quotes = DataEngine(initialize_legacy=False).get_all_quotes()
    from core.trading_calendar import beijing_now
    received = beijing_now().replace(tzinfo=None)
    _persist_scheduler_quote_frame(
        quotes, received, [{'skip_reason': '本次启动时间在正式尾盘窗口之外。'}])
    return quotes


def load_config(path: str = "config.yml") -> dict:
    """加载配置文件"""
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)
    logger.warning(f"配置文件 {path} 不存在，使用默认配置")
    return {}


def backfill_pending_outcomes():
    """自动回填待处理的 T+1/T+5 结果"""
    tracker = PredictionTracker()
    data_engine = DataEngine()

    # no_data 低频重试（2026-09-12）：满 7 天的终态行复活进池探测一次。
    # 仍无 K 线 → bump（已有 30 底数，一次即 >=30）+ mark_no_data 回终态
    # （updated_at 刷新，下轮复活又是 7 天后）；有 K 线 → update_outcomes
    # INSERT OR REPLACE 整行重写，status 归 NULL 自愈离开终态。
    # no_data 行因 status!='no_data' 不在 pending 池，复活后进入本轮回填。
    try:
        revived = tracker.revive_stale_no_data(stale_days=7)
        if revived:
            logger.info(f"no_data 复活 {len(revived)} 条进入本轮探测")
    except Exception as e:
        logger.warning(f"no_data 复活步骤失败(忽略): {e}")

    pending = tracker.get_pending_outcomes()

    if not pending:
        logger.info("没有待处理的推荐结果")
        return (0, 0)   # 2026-09-22：返回 (ok, fail) 供调用方判定（P2-27）

    logger.info(f"自动回填 {len(pending)} 条推荐结果...")
    # 终态标记（2026-09-07 论证后实施）：attempts 计数随回填递增（内存态，
    # 按调用轮次计），同一票连续 30 轮回填仍无 K 线 → 标记 no_data 退出
    # pending 池。停牌票复牌后自然恢复回填；退市票不再消耗每夜网络扫描。
    # （2026-09-12 清理：attempts={} 内存字典是落库计数改造后的死变量，删）
    # 2026-09-22 修复（缺陷排查 P2-27）：统计成功/失败并返回 —— 原实现把每条
    # 失败都吞成 warning、函数恒返回 None → 凌晨脚本无法判定回填是否真的发生。
    _ok = 0
    _fail = 0
    for pred in pending:
        code = pred['code']
        pred_date = pred['date']
        try:
            # 回填走前复权口径（adjust='qfq'）：除权日价差不失真，
            # 避免 mootdx raw 价把送转/分红当暴跌。qfq 绕开 raw 缓存直接 baostock。
            kline = data_engine.get_kline(code, start_date=pred_date, adjust='qfq')
            if kline is not None and not kline.empty:
                tracker.update_outcomes(pred['id'], kline,
                                         pred_date=pred['date'])
                _ok += 1
            else:
                # 计数持久化（2026-09-07 审计修复）：原内存态计数在独立
                # 进程每次从 0 开始，终态永不触发；改为落库累计
                n = tracker.bump_backfill_attempts(pred['id'])
                if n >= 30:
                    tracker.mark_no_data(pred['id'])
                    logger.info(f"{code}@{pred_date} 连续 {n} 次回填无 K 线 → no_data 终态")
                else:
                    _fail += 1
        except Exception as e:
            _fail += 1
            logger.warning(f"回填失败 {code}: {e}")
    return (_ok, _fail)


def _shadow_rows_from(recommendations: list) -> list:
    """提取影子落库行（2026-09-18 影子推荐；2026-09-20 审查 P1-1 修键名）。

    三种情况：
      - 影子模式（极差市/拥挤度断路器触发但仍完成评分）：run() 返回带 shadow 标记的
        推荐 → 全部取出（有 code 的）；
      - 零达标（no_qualified）：返回元信息条目，取其中的最高分候选（含 code/name/score；
        该路径无价格，buy_price 记 0 —— update_outcomes 会从 K 线重算买入价，安全）。
        键名契约：策略端（strategies/short_term.py）零达标分支写入的是
        **'top_candidate'**（2026-09-20 审查 P1-1：原读 'top_unqualified' 恒取空，
        零达标影子台账从未落过库）。保留 'top_unqualified' 回退兼容旧快照/旧调用方；
      - 正常推荐日 / 非交易日 / 其他：返回空列表（不写 shadow）。
    """
    if not recommendations:
        return []
    first = recommendations[0] or {}
    if first.get('shadow'):
        return [r for r in recommendations if r.get('code')]
    if first.get('no_qualified'):
        # 键名契约：生产写 top_candidate（backtest_report 渲染亦读此键）；
        # top_unqualified 仅作历史兼容回退。
        top = first.get('top_candidate') or first.get('top_unqualified') or {}
        if top.get('code'):
            return [{'code': top.get('code'), 'name': top.get('name', ''),
                     'score': top.get('score', 0), 'rating': '', 'price': 0,
                     'breakdown': {}}]
    return []


def run_short_term(config: dict, allow_non_trading_day: bool = False,
                   defer_recording: bool = False) -> list:
    """运行短线尾盘策略"""
    short_cfg = config.get('short_term', {})
    strategy = ShortTermStrategy(short_cfg)
    # 2026-09-23（交接单 A2）：声明配额归属，使额度消耗可在账本/简报中归因
    try:
        strategy.data_engine.set_quota_owner('eod:short')
    except Exception:
        pass
    recommendations = strategy.run()
    recommendations = _persist_scheduler_snapshot(strategy, recommendations)
    if defer_recording and recommendations:
        recommendations[0]['_reference_quotes'] = getattr(strategy, '_last_quote_snapshot', None)
    from core.trading_calendar import beijing_now
    today = beijing_now().date().isoformat()

    # 非交易日守卫（2026-09-17 修复：改为默认开启）。
    # 原默认关闭（--skip-non-trading-day），手工直跑会污染 predictions 库
    # （06-13 周六 / 06-19 端午 / 07-04 周六 三条历史污染记录即此成因）。
    # 现默认跳过非交易日写入，仅显式 --allow-non-trading-day 才允许落库。
    guard_skip = False
    if not allow_non_trading_day:
        try:
            from core.trading_calendar import is_trading_day_readonly as is_trading_day
            _td = is_trading_day(today)
            if _td is False:
                logger.warning(f"{today} 为非交易日（非交易日守卫默认开启）→ "
                               f"报告照常生成，但不写入 predictions/factor 采集")
                guard_skip = True
            elif _td is None:
                logger.warning("交易日历不可用 → 停止正式写入")
                guard_skip = True
        except Exception as e:
            logger.warning(f"非交易日守卫执行失败（停止正式写入）: {e}")
            guard_skip = True

    # 数据链路修复（2026-09-07 回访审查#1/#7）：因子采集（热点/龙虎榜为
    # 市场级数据，与是否 skip/防重无关）提前到所有 return 之前——
    # 原逻辑 skip/防重分支直接 return，导致当日热点与龙虎榜数据断采，
    # 因子库出现日期空洞。enriched 为空时 collect 只写市场级部分（安全）。
    # 非交易日守卫跳过时整段跳过（与"不写入"语义一致）。
    if not guard_skip:
        try:
            enriched = getattr(strategy, '_last_enriched', None) or []
            collector = FactorDataCollector()
            collector.collect(
                data_engine=strategy.data_engine,
                enriched_stocks=enriched,
                hot_df=strategy.data_engine.get_ths_hot_stocks(),
                recommendations=recommendations,
                trade_date=today,
            )
        except Exception as e:
            logger.warning(f"因子数据采集失败(不影响选股): {e}")

        # T6（2026-09-17）：因子采集已消费 _last_enriched，释放其持有的 ~200 个
        # DataFrame 引用以避免内存常驻。注意：必须在采集之后（eod 依赖 run() 返回后
        # 读取 _last_enriched），故清理放在此处而非 run() 内。
        try:
            strategy._last_enriched = None
        except Exception:
            pass

        # 漂移监控日度样本（2026-09-23 交接单 D1 结构性解法）：落当日**候选池 top-N**
        # （含零达标日），并在下次运行/本步顺带补算历史缺样本日的 T+1。
        # 零 ASHareHub 配额、幂等、失败不影响主流程。解读口径见
        # feedback/drift_sample.py 模块 docstring。
        try:
            from feedback.drift_sample import (record_candidate_pool,
                                              backfill_daily_samples)
            _pool = (getattr(strategy, '_last_diagnostics', None) or {}).get('top_pool')
            if _pool:
                _n = record_candidate_pool(today, _pool)
                logger.info(f"漂移样本：候选池已落库 {_n} 只（{today}）")
            _nd = backfill_daily_samples()
            if _nd:
                logger.info(f"漂移样本：补算 {_nd} 个交易日的 T+1 样本")
        except Exception as e:
            logger.warning(f"漂移样本数据线失败(忽略): {str(e)[:80]}")
        finally:
            try:
                strategy._last_diagnostics = None
            except Exception:
                pass

    # 影子推荐落库（2026-09-18）：极端市况（极差市停推 / 动态门槛零达标）当日照常评分
    # 并以 mode='shadow' 落库，但**不下发、不进正式统计**（全工程 7 处统计读取硬滤
    # mode='short'；get_pending_outcomes 不滤 mode → 影子行会自动补 T+1/T+5/T+20 结果，
    # 这正是"攒冰点期直接证据"所需）。目的：破解样本删失。
    # 约束：整个块 try/except 包裹（失败仅日志）；遵守非交易日守卫；批次级防重。
    if not guard_skip and short_cfg.get('shadow_enabled', True):
        try:
            _shadow_rows = _shadow_rows_from(recommendations)
            if _shadow_rows:
                _st = PredictionTracker()
                if _st.has_predictions(today, 'shadow'):
                    logger.info(f"防重: {today} mode=shadow 已有影子记录，跳过写入")
                else:
                    for _r in _shadow_rows:
                        _st.log_prediction(
                            date=today,
                            code=_r.get('code', ''),
                            name=_r.get('name', ''),
                            mode='shadow',
                            score=_r.get('score', 0),
                            rating=_r.get('rating', ''),
                            buy_price=_r.get('price', 0),
                            model_version='v1',
                            factor_scores=_r.get('breakdown', {}) or {}
                        )
                    logger.info(f"影子推荐已落库 {len(_shadow_rows)} 条（mode=shadow，不下发、"
                                f"不进正式统计；原因：{recommendations[0].get('shadow_reason') or recommendations[0].get('skip_reason') or '零达标'}）")
        except Exception as _e:
            logger.warning(f"影子推荐落库失败（不影响主流程）: {_e}")

    # 影子模式（极差市/拥挤度断路器触发但完成评分）：只以 mode='shadow' 落库，
    # **不得写 mode='short'**（否则影子样本混入正式统计）。守卫必须是纯新增判断，
    # 正常推荐日 recommendations[0] 无 shadow 键 → 行为与历史完全一致。
    if recommendations and recommendations[0].get('shadow'):
        return recommendations

    # 元信息条目不落库（2026-09-14 扩展）：
    #   - skip_reason：市场赚钱效应极差，策略停推
    #   - no_qualified：全部候选被动态门槛过滤，零推荐（携带最高分标的供简报展示）
    # 二者都没有 code/score，写入 predictions 会产生空记录并污染胜率/漂移统计。
    if recommendations and (recommendations[0].get('skip_reason')
                            or recommendations[0].get('no_qualified')):
        return recommendations

    if recommendations:
        from core.data_quality_monitor import DataQualityMonitor
        from core.trading_calendar import beijing_now
        reason = DataQualityMonitor.recommendation_freshness_reason(recommendations, beijing_now())
        if reason:
            logger.warning('正式推荐落库前停推: %s', reason)
            stopped = {'skip_reason': '数据时效熔断：' + reason,
                       'data_source_status': strategy.data_engine.get_data_source_summary()}
            if defer_recording:
                stopped['_reference_quotes'] = recommendations[0].get('_reference_quotes')
            return [stopped]

    if guard_skip or defer_recording:
        return recommendations
    # Direct callers receive candidates only. Formal recording requires the
    # main publication path, which commits the report outbox with the batch.
    logger.info('直接调用仅返回候选，正式发布须经报告事务入口')
    return recommendations


def _record_short_predictions(recommendations: list, today: str, *, report_text=None, briefing_text=None) -> bool:
    """记录通过最终时效检查的正式推荐。"""
    tracker = PredictionTracker()
    written = tracker.log_short_batch(today, recommendations, report_text=report_text,
                                      briefing_text=briefing_text, validate_at_commit=True)
    if not written:
        logger.info('当日已有正式推荐或批次为空，未重复写入')
    return bool(written)


def _post_commit_release_reason(recommendations, committed_day, now):
    """Recheck before displaying an already committed short recommendation."""
    from core.data_quality_monitor import DataQualityMonitor
    from core.trading_calendar import is_trading_day_readonly
    if now.date().isoformat() != committed_day or is_trading_day_readonly(now.date()) is not True:
        return '提交后交易日不可验证'
    if not _short_formal_window(now):
        return '提交后已不在尾盘推荐时段'
    return DataQualityMonitor.recommendation_freshness_reason(recommendations, now)


def run_long_term(config: dict) -> list:
    """运行长线策略"""
    long_cfg = config.get('long_term', {})
    strategy = LongTermStrategy(long_cfg)
    # 2026-09-23（交接单 A2）：同上
    try:
        strategy.data_engine.set_quota_owner('eod:long')
    except Exception:
        pass
    recommendations = strategy.run()

    tracker = PredictionTracker()
    from core.trading_calendar import beijing_now
    today = beijing_now().date().isoformat()

    # 非交易日守卫（2026-09-20 审查 P3-1）：short 侧 2026-09-17 已修，long 侧漏改 —
    # 周末手工 --mode long 会把当日快照污染 predictions/factor 库。与 short 侧同口径：
    # 日历不可用（None）时按交易日继续并在日志"响一声"。
    try:
        from core.trading_calendar import is_trading_day
        _td = is_trading_day(today)
        if _td is False:
            logger.warning(f"{today} 为非交易日（long 侧非交易日守卫）→ "
                           f"不写入 predictions/因子采集")
            return recommendations
        elif _td is None:
            logger.warning("交易日历不可用 → long 侧守卫跳过，按交易日继续")
    except Exception as e:
        logger.warning(f"非交易日守卫执行失败（按交易日继续）: {e}")

    # 批次级防重：当日已有推荐则跳过整批写入
    if tracker.has_predictions(today, 'long'):
        logger.info(f"防重: {today} mode=long 已有推荐记录，跳过写入")
        return recommendations

    for rec in recommendations:
        if rec.get('skip_reason') or rec.get('market_assessment'):
            continue
        # 2026-09-22 修复（契约 A）：同 short 侧 —— `get('code','')` 对值为 None
        # 无效，且唯一索引对 NULL 不去重。
        _lcode = str(rec.get('code') or '').strip()
        if not _lcode:
            logger.warning("长线推荐条目缺少 code，跳过落库")
            continue
        tracker.log_prediction(
            date=today,
            code=_lcode.zfill(6),
            name=rec.get('name', ''),
            mode='long',
            score=rec.get('score', 0),
            rating=rec.get('rating', ''),
            buy_price=rec.get('price', 0),
            model_version='v1',
            factor_scores=rec.get('breakdown', {})
        )

    # 采集当日因子数据
    try:
        enriched = getattr(strategy, '_last_enriched', None)
        if enriched:
            collector = FactorDataCollector()
            collector.collect(
                data_engine=strategy.data_engine,
                enriched_stocks=enriched,
                hot_df=strategy.data_engine.get_ths_hot_stocks(),
                recommendations=recommendations,
                trade_date=today,
            )
    except Exception as e:
        logger.warning(f"因子数据采集失败: {e}")

    # T6（2026-09-17）：长线因子采集完成后释放 _last_enriched（见 run_short_term 注释）
    try:
        strategy._last_enriched = None
    except Exception:
        pass

    return recommendations



def show_status(config: dict):
    """显示模型状态"""
    tracker = PredictionTracker()
    accuracy = tracker.calc_accuracy(mode='short', days=30)
    accuracy_long = tracker.calc_accuracy(mode='long', days=30)

    print("\n=== 模型状态 ===")
    print(f"\n📈 短线策略（近30天）")
    print("  注意：以下是历史追踪代理收益，非尾盘实际成交后的净收益。")
    for horizon in ('t1', 't5'):
        count = accuracy.get(f'total_{horizon}', 0)
        label = 'T+1' if horizon == 't1' else 'T+5'
        print(f"  {label} 已成熟样本: {count}")
        if count:
            print(f"  {label} 代理胜率: {accuracy.get(f'win_rate_{horizon}', 0):.1f}%")
            print(f"  {label} 平均代理收益: {accuracy.get(f'avg_return_{horizon}', 0):+.2f}%")
        else:
            print(f"  {label} 代理胜率和收益: 暂无数据")

    print(f"\n📊 长线策略（近30天）")
    print(f"  总记录: {accuracy_long.get('total_records', 0)}")
    print(f"  胜率: {accuracy_long.get('win_rate_t1', 0):.1f}%")

    # 绩效趋势小节（2026-09-07 补齐）：分日明细弥补"快照数字看不出趋势"。
    # 这是手动复盘入口的轻量替代——正式的可视化看板推迟到阶段二
    # （样本 ≥300 且 daily_ics ≥60 日后），避免当前稀疏数据的空壳曲线。
    try:
        import sqlite3
        db = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          'data', 'db', 'predictions.db')
        if os.path.exists(db):
            conn = sqlite3.connect(db)
            rows = conn.execute("""
                SELECT p.date, AVG(o.t1_return) AS day_ret,
                       SUM(CASE WHEN o.t1_return > 0 THEN 1 ELSE 0 END) AS wins,
                       COUNT(o.t1_return) AS n
                FROM predictions p JOIN outcomes o ON o.prediction_id = p.id
                WHERE p.mode='short' AND o.t1_return IS NOT NULL
                GROUP BY p.date ORDER BY p.date DESC LIMIT 20
            """).fetchall()
            conn.close()
            if rows:
                cum = 1.0
                for _, r, w, n in reversed(rows):
                    cum *= (1 + r / 100)
                streak = 0
                for _, r, w, n in rows:           # rows 按日期降序，数最近连亏
                    if r < 0:
                        streak += 1
                    else:
                        break
                print(f"\n📉 历史代理收益趋势（最近 {len(rows)} 个有结果交易日，按日期倒序）")
                print(f"  {'日期':<12}{'代理均收益':>8}{'代理胜率':>8}{'票数':>5}")
                for d, r, w, n in rows:
                    arrow = '↑' if r > 0 else ('↓' if r < 0 else '—')
                    print(f"  {d:<12}{r:>+7.2f}%{arrow} {w}/{n:<4}")
                print(f"  合计: {len(rows)}日代理复合收益 {(cum-1)*100:+.2f}% | "
                      f"代理胜率 {sum(w for _,r,w,n in rows)/max(sum(n for _,r,w,n in rows),1)*100:.0f}% | "
                      f"当前连亏 {streak} 天")
            else:
                print("\n📉 绩效趋势: 暂无已回填的 T+1 结果")
    except Exception as e:
        print(f"  绩效趋势生成失败: {e}")

    # P0-A 一致性：展示实际生效权重（v1.json > config），而非 config 历史草稿
    try:
        from core.scoring_model import ScoringModel
        effective_weights = ScoringModel().get_weights('short')
    except Exception:
        effective_weights = config.get('short_term', {}).get('weights', {})
    print(f"\n⚙️  模型版本: v1")
    print(f"  权重(生效): {effective_weights}")

    # P3-5（2026-09-20 审查）：只展示 short 正式推荐，避免未来 shadow 行混入展示
    recent = tracker.get_recent_predictions(limit=5, mode='short')
    if not recent.empty:
        print(f"\n📋 最近推荐:")
        for _, row in recent.iterrows():
            t1 = row.get('t1_return', None)
            # 2026-09-22 修复（缺陷排查 P2-24）：`recent` 是 DataFrame，SQL NULL
            # 读回来是 NaN —— `t1 is None` 为 False，`NaN > 0` 也为 False
            # → 未回填的记录被显示成 "❌ nan%"，人工复盘结论被反向误导。
            if t1 is None or not math.isfinite(float(t1)):
                mark, t1_disp = '⏳', '待回填'
            else:
                mark, t1_disp = ('✅' if t1 > 0 else '❌'), f"{t1}%"
            print(f"  {row['date']} {row['code']} {row['name']} "
                  f"评分{row['score']} T+1:{t1_disp} {mark}")
    else:
        print(f"\n📋 暂无推荐记录")


def _short_briefing(recommendations):
    """Render the short recommendation without fetching more data."""
    first = recommendations[0]
    lines = ['短线尾盘推荐', '供人工决定是否买入，目标在下一交易日按纪律卖出。']
    for notice in (first.get('model_notices') or []):
        lines.append(f'模型风险提示：{notice}')
    for name, status in (first.get('data_source_status') or {}).items():
        label = status.get('label', name)
        if not status.get('available', True):
            lines.append(f'数据源不可用：{label}')
        elif status.get('degraded'):
            lines.append(f'数据源已降级：{label}')
    for rec in recommendations:
        lines.append(f"{rec['code']} {rec.get('name', '')} | 观察价 {rec.get('price', '未知')} | "
                     f"评分 {rec.get('score', '未知')}")
    return '\n'.join(lines) + '\n'


def _short_formal_window(now):
    return now.hour == 14 and 45 <= now.minute < 57


def _save_report_pair(generator, recommendations, mode, attempt_id, report_text, briefing_text):
    path = generator.save_report(recommendations, mode, attempt_id=attempt_id, report_text=report_text)
    briefing_path = os.path.splitext(path)[0] + '_briefing.md'
    with open(briefing_path, 'x', encoding='utf-8', newline='') as stream:
        stream.write(briefing_text)
    return path, briefing_path


def _emit_short_result(status, now, *, report_path=None, briefing_path=None, briefing_text=None,
                       quote_cutoff=None, evidence_status=None):
    # evidence_status：证据链在宽松模式下出问题时，简报本身仍然交付，但这份结果必须
    # 把「证据不全」带出去。否则上游只看到 status=formal，追不到这条推荐缺什么证据。
    result = {'version': 1, 'status': status, 'date': now.date().isoformat(),
              'completed_at_beijing': now.isoformat(), 'quote_cutoff': quote_cutoff,
              'evidence_status': evidence_status,
              'report_path': os.path.abspath(report_path) if report_path else None,
              'briefing_path': os.path.abspath(briefing_path) if briefing_path else None,
              'briefing_sha256': hashlib.sha256(briefing_text.encode('utf-8')).hexdigest()
              if briefing_text is not None else None}
    print(CHILD_RESULT_PREFIX + json.dumps(result, ensure_ascii=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description='A股智能选股系统')
    parser.add_argument('--mode', choices=['short', 'long'], default='short',
                        help='策略模式: short(短线) / long(长线)')
    parser.add_argument('--out', type=str, help='输出文件路径')
    parser.add_argument('--allow-non-trading-day', action='store_true',
                        help='允许在非交易日写入 predictions/因子采集（默认跳过节假日，仅生成报告）')
    parser.add_argument('--skip-non-trading-day', action='store_true',
                        help='[已废弃] 非交易日跳过写入（2026-09-17 起已成为默认行为，无需显式传）')
    parser.add_argument('--status', action='store_true',
                        help='查看模型状态')
    parser.add_argument('--config', type=str, default='config.yml',
                        help='配置文件路径')

    args = parser.parse_args()

    config = load_config(args.config)

    if args.status:
        show_status(config)
        return

    from core.trading_calendar import beijing_now
    reference_text = None
    if args.mode == 'short':
        now = beijing_now()
        if _short_formal_window(now):
            recommendations = run_short_term(config,
                                             allow_non_trading_day=args.allow_non_trading_day,
                                             defer_recording=True)
        else:
            reason = '本次启动时间在正式尾盘窗口之外。'
            quotes = None
            try:
                quotes = _collect_reference_quotes()
            except Exception as exc:
                logger.warning('参考简报获取行情失败：%s', exc)
            reference_text = short_reference_briefing(beijing_now(), reason, quotes=quotes)
            recommendations = [{'skip_reason': reason}]
            briefing_text = reference_text
    else:
        recommendations = run_long_term(config)
        # 1.5 绩效漂移监控（2026-09-05 审查报告 P3-Q）：事后视角，不阻塞选股。
        #     PSI 分布漂移检测：结果写 data/reports/drift_latest.json + 日志告警
        #     2026-09-23（交接单 D7/D8）：结论**追加进简报尾部**（原为只写文件+日志，
        #     简报里看不到）；与 run_context.regime.killswitch 并列展示 ——
        #     kill-switch 管尾部风险（累计收益→降仓动作），drift 管分布漂移（PSI→告警）。
        drift_result = None
        try:
            from core.drift_monitor import DriftMonitor
            drift_result = DriftMonitor().check()
            drift_path = DriftMonitor().save(drift_result)
            if drift_result.get('verdict') == 'ALERT':
                logger.warning(f"⚠️ 绩效漂移 ALERT: {drift_result.get('note')} "
                               f"(详情: {drift_path})")
            elif drift_result.get('verdict') == 'WATCH':
                logger.info(f"绩效漂移 WATCH: {drift_result.get('note')}")
            elif drift_result.get('verdict') == 'PENDING_BACKFILL':
                logger.info(f"绩效漂移: 待回填 — {drift_result.get('note', '')[:80]}")
            elif drift_result.get('verdict') in ('NO_SAMPLE', 'INSUFFICIENT'):
                # D6：把"监控已冻结/结构性无样本"提到 warning —— 这两个状态说明
                # 监控在最需要它的行情里失效，不能再按普通 info 淹没
                logger.warning(f"绩效漂移监控未就绪（{drift_result.get('verdict')}）: "
                               f"{drift_result.get('note', '')[:120]}")
            else:
                logger.info(f"绩效漂移: {drift_result.get('verdict')} - "
                            f"{drift_result.get('note', '')[:60]}")
        except Exception as e:
            logger.warning(f"漂移监控失败(忽略): {e}")

        # 2. 生成每日市场简报（包含完整信息，不只是推荐列表）
        # 2026-09-16 P1-1：把策略**运行期**的数据源快照透传给简报。
        # 策略在 run() 结束时把 self.data_engine.get_data_source_summary() 挂到
        # 每条推荐上（含 skip_reason / no_qualified 元信息条目），这里取首条即可；
        # 简报据此在首屏渲染降级警示，替代原先恒为全绿的内部实例快照。
        _runtime_src = (recommendations[0].get('data_source_status')
                        if recommendations else None)
        # 2026-09-22 修复（第二轮回归 P2-2 · P1-12 接线补全）：长线模式下
        # `recommendations` 就是 run_long_term 的结果，直接透传给简报，
        # 避免简报内联再跑一遍长线全流程（重复网络/配额消耗 + 口径可能不一致）。
        briefing_text = generate_market_briefing(recommendations, mode=args.mode,
                                                source_status=_runtime_src,
                                                long_recs=recommendations)

        # 2.5 数据质量巡检（T5，2026-09-06 第一梯队）：结果追加到简报尾部，
        # 异常同时打 WARNING 日志。只读巡检，不改变简报既有内容。
        # 注意：这里用独立 DataEngine——模块级行情缓存（分钟键）会命中刚才
        # 选股拉取的同一份快照，几乎零成本。
        try:
            from core.data_quality_monitor import DataQualityMonitor, format_quality_line
            dq = DataQualityMonitor().check_quotes(DataEngine().get_all_quotes())
            briefing_text = briefing_text.rstrip('\n') + '\n' + format_quality_line(dq) + '\n'
        except Exception as e:
            logger.warning(f"数据质量巡检失败(忽略): {e}")

        # 2.6 绩效漂移状态（2026-09-23 交接单 D7）：原结论只进日志/JSON，简报里没有。
        #     仅在非 OK 时追加（OK 时避免噪声；ALERT/WATCH/未就绪都需要可见）。
        try:
            if drift_result and drift_result.get('verdict') not in (None, 'OK'):
                _dv = drift_result.get('verdict')
                _icon = {'ALERT': '🔴', 'WATCH': '🟡'}.get(_dv, '⚪')
                briefing_text = briefing_text.rstrip('\n') + '\n' + (
                    f"{_icon} 绩效漂移: {_dv} — {drift_result.get('note', '')[:160]}\n")
        except Exception as e:
            logger.warning(f"简报追加漂移状态失败(忽略): {e}")

        # 2.7 决策一页纸 + 告警分级（2026-12-09 易用性 #2/#3）：只读策略已写出的
        #     run_context，不重跑策略、不联网；告警只把 WARN/CRIT 追加紧凑小节，
        #     INFO 仅进伴随 JSON，降级警示全文仍由简报首屏负责，这里不重复。
        _run_id = beijing_now().strftime('%Y%m%d')
        _reports_dir = os.path.join(PROJECT_ROOT, 'data', 'reports')
        _onepager_payload, _alerts = {}, []
        try:
            _onepager_text, _onepager_payload = build_decision_onepager(
                date_str=_run_id, reports_dir=_reports_dir)
            briefing_text = briefing_text.rstrip('\n') + '\n\n' + _onepager_text + '\n'
            _ctx = load_run_context(_run_id, _reports_dir)
            _alerts = evaluate_alerts(_ctx, _runtime_src)
            _actionable = [a for a in _alerts if a.get('level') in ('WARN', 'CRIT')]
            if _actionable:
                _lines = ['🚨 运行告警', '─' * 40]
                for _a in _actionable[:8]:
                    _lines.append(f"[{_a.get('level')}] {_a.get('code')}: {_a.get('message')}")
                if len(_actionable) > 8:
                    _lines.append(f'…另有 {len(_actionable) - 8} 条，详见伴随 JSON')
                briefing_text = briefing_text.rstrip('\n') + '\n\n' + '\n'.join(_lines) + '\n'
        except Exception as e:
            logger.warning(f"决策一页纸/告警生成失败(忽略): {e}")

        # 伴随文件：payload + alerts 原子写（临时文件 + os.replace），失败只 warning。
        try:
            _sidecar = os.path.join(_reports_dir, f'decision_onepager_{_run_id}.json')
            os.makedirs(_reports_dir, exist_ok=True)
            _tmp = f'{_sidecar}.tmp.{os.getpid()}'
            with open(_tmp, 'w', encoding='utf-8') as _f:
                json.dump({'payload': _onepager_payload, 'alerts': _alerts}, _f,
                          ensure_ascii=False, indent=2, default=str, allow_nan=False)
            os.replace(_tmp, _sidecar)
        except Exception as e:
            logger.warning(f"决策一页纸伴随文件写入失败(忽略): {e}")

    # 报告生成可能再次耗时；只有在最终输出时仍处于有效窗口才展示代码。
    # 日志和历史报告属于审计证据：重复运行不能覆盖当日结果。
    report_date = beijing_now().strftime('%Y%m%d')
    report_base = os.path.join('data', 'reports', f'{args.mode}_{report_date}')
    prepared_report = None
    original_short_rows = recommendations if args.mode == 'short' else []

    def short_reference(reason, now):
        first = original_short_rows[0] if original_short_rows else {}
        candidates = [row for row in original_short_rows if row.get('code') and not row.get('shadow')]
        return short_reference_briefing(now, reason, quotes=first.get('_reference_quotes'), candidates=candidates)

    if args.mode == 'short' and reference_text is None:
        first = original_short_rows[0] if original_short_rows else {}
        if first.get('code') and not any(row.get('shadow') for row in original_short_rows):
            briefing_text = _short_briefing(recommendations)
        else:
            reason = first.get('skip_reason') or first.get('shadow_reason') or '本次无达标短线推荐。'
            reference_text = briefing_text = short_reference(reason, beijing_now())
            recommendations = [{'skip_reason': reason}]
    if args.mode == 'short' and recommendations and recommendations[0].get('code'):
        from core.data_quality_monitor import DataQualityMonitor
        from core.trading_calendar import beijing_now
        now = beijing_now()
        reason = DataQualityMonitor.recommendation_freshness_reason(recommendations, now)
        if reason:
            logger.warning('报告输出前停推: %s', reason)
            recommendations = [{'skip_reason': '数据时效熔断：' + reason}]
            reference_text = briefing_text = short_reference(reason, now)
        elif not _short_formal_window(now):
            recommendations = [{'skip_reason': '非尾盘模型验证时段，本次仅记录运行状态'}]
            reference_text = briefing_text = short_reference('已离开正式尾盘窗口。', now)
        else:
            if os.path.exists(report_base + '.md') or os.path.exists(report_base + '_briefing.md'):
                logger.error('当日报告已存在，本次不覆盖或重复发布')
                _emit_short_result('no_new_report', beijing_now())
                return
            cutoff = recommendations[0].get('quote_cutoff') or '未知'
            universe = recommendations[0].get('universe_description', '未记录')
            universe_id = recommendations[0].get('universe_snapshot_id') or '旧名单来源未完整记录'
            universe_at = recommendations[0].get('universe_observed_at') or '未知'
            ask_lines = '；'.join(f"{r.get('code')} 卖一 {r.get('ask1_price', '未知')}（接收 {r.get('quote_received_at', '未知')}）"
                                 for r in recommendations)
            briefing_text = (f'行情截止（北京时间）：{cutoff}；报告生成：{now:%Y-%m-%d %H:%M:%S}\n'
                             f'股票池范围：{universe}；快照：{universe_id}；采集完成：{universe_at}\n'
                             f'卖一观察：{ask_lines}（快照不保证成交，盘口数量单位待核验）\n'
                             + briefing_text)
            from core.trading_calendar import is_trading_day_readonly as is_trading_day
            if is_trading_day(now.date()) is True:
                from reports.backtest_report import generate_daily_report
                prepared_report = generate_daily_report(recommendations, args.mode)
                # Rendering may be slow; validate again immediately before the
                # durable batch commit, not only before rendering starts.
                publish_time = beijing_now()
                publish_reason = _post_commit_release_reason(recommendations, now.date().isoformat(), publish_time)
                if publish_reason:
                    recommendations = [{'skip_reason': '数据时效熔断：' + publish_reason}]
                    reference_text = briefing_text = short_reference(publish_reason, publish_time)
                    prepared_report = None
                else:
                    try:
                        written = _record_short_predictions(recommendations, publish_time.date().isoformat(),
                                                            report_text=prepared_report, briefing_text=briefing_text)
                    except (ValueError, sqlite3.Error) as exc:
                        logger.warning('正式推荐未能写入，改出参考简报：%s', exc)
                        reason = '正式推荐写入未通过时点或数据库检查。'
                    else:
                        reason = None if written else '已有正式推荐记录，本次为补充参考。'
                    if reason:
                        recommendations = [{'skip_reason': reason}]
                        reference_text = briefing_text = short_reference(reason, beijing_now())
                        prepared_report = None
            else:
                recommendations = [{'skip_reason': '交易日无法确认或非交易日'}]
                reference_text = briefing_text = short_reference(recommendations[0]['skip_reason'], now)

    if args.mode == 'short' and prepared_report is not None:
        release_reason = _post_commit_release_reason(recommendations, publish_time.date().isoformat(), beijing_now())
        if release_reason:
            logger.error('推荐事务已提交但输出前失效：%s；保留事务供历史审计', release_reason)
            recommendations = [{'skip_reason': '提交后时效熔断：' + release_reason}]
            reference_text = briefing_text = short_reference(recommendations[0]['skip_reason'], beijing_now())
            prepared_report = None

    print(briefing_text)

    if args.mode == 'short' and prepared_report is not None:
        release_reason = _post_commit_release_reason(recommendations, publish_time.date().isoformat(), beijing_now())
        if release_reason:
            logger.error('控制台输出后、报告落盘前失效：%s；仅保留历史事务', release_reason)
            recommendations = [{'skip_reason': '落盘前时效熔断：' + release_reason}]
            reference_text = briefing_text = short_reference(recommendations[0]['skip_reason'], beijing_now())
            prepared_report = None

    # 3. 保存简报文件
    report_generator = DailyReportGenerator()
    attempt_id = None
    if args.mode == 'short' and not any(r.get('code') for r in (recommendations or [])):
        attempt_id = beijing_now().strftime('%H%M%S%f')
    path, briefing_path = _save_report_pair(report_generator, recommendations, args.mode, attempt_id,
                                            prepared_report if reference_text is None else reference_text, briefing_text)
    formal_result = False
    completed_at = beijing_now()
    if args.mode == 'short' and prepared_report is not None and any(r.get('code') for r in recommendations):
        try:
            PredictionTracker().record_short_artifacts(publish_time.date().isoformat(), path, briefing_path)
        except Exception as exc:
            logger.error('报告文件审计记录失败：%s；文件落盘时间不可验证', exc)
            release_reason = '正式报告文件核验失败。'
        else:
            completed_at = beijing_now()
            release_reason = _post_commit_release_reason(recommendations, publish_time.date().isoformat(), completed_at)
        if release_reason:
            when = beijing_now()
            briefing_text = short_reference(release_reason, when)
            path, briefing_path = _save_report_pair(report_generator, [{'skip_reason': release_reason}], 'short',
                                                    when.strftime('%H%M%S%f'), briefing_text, briefing_text)
            print(briefing_text)
            completed_at = beijing_now()
        else:
            formal_result = True
    if args.mode == 'short':
        _emit_short_result('formal' if formal_result else 'reference', completed_at, report_path=path,
                           briefing_path=briefing_path, briefing_text=briefing_text,
                           quote_cutoff=(recommendations[0].get('quote_cutoff') if formal_result else None),
                           evidence_status=(recommendations[0].get('evidence_status')
                                            if recommendations else None))
    print(f"\n📝 报告已保存: {path}")
    print(f"📊 简报已保存: {briefing_path}")

    # 3.5 用户指定的 --out 路径（docstring 承诺的行为，此前为死参数未实现）
    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        os.makedirs(out_dir, exist_ok=True)
        try:
            with open(args.out, 'x', encoding='utf-8') as f:
                f.write(briefing_text)
            print(f"📤 简报已另存: {args.out}")
        except FileExistsError:
            logger.warning('另存路径已存在，保留原文件: %s', args.out)

    # 4. 自动回填 T+1 结果（2026-08-15 起挪到凌晨独立跑 scripts/backfill_pending.py：
    #    qfq 走 baostock ~8s/条，14:45 贴收盘，回填拖延会推迟报告生成；
    #    凌晨数据已完整，回填与策略无依赖，时序无关。cron: dream-backfill 3:15）

    # Historical tracker outcomes are proxy returns, not execution-ledger OOS
    # evidence. Do not produce operational weight proposals from that data.


# 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
def _print_optimizer_report(report: dict):
    """打印优化器报告摘要到控制台"""
    print("\n" + "=" * 55)
    print("📊 权重优化报告")
    print("=" * 55)

    d = report.get('data_diagnostics', {})

    # 2026-09-22 修复（缺陷排查 P2-24 · 契约 A）：`d.get(k, '?')` 的默认值只在
    # 键缺失时生效 —— 键存在而值为 null 时 `'?'.format` / `None * 100` 会
    # TypeError。本函数在"选股已成功落库"之后的收尾阶段执行，一旦抛出
    # 整个 eod 以非 0 退出，daily_job 会判为失败（简报已生成，语义误导）。
    def _fmt_num(v, fmt='{:.1f}', default='—'):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return default
        return fmt.format(fv) if math.isfinite(fv) else default

    print(f"  训练数据: {d.get('total_records') or '—'} 条 | "
          f"胜率 {_fmt_num(d.get('win_rate'), '{:.1f}', '—')}% | "
          f"平均收益 {_fmt_num(d.get('avg_return_t1'), '{:+.2f}', '—')}%")
    print(f"  时间范围: {d.get('date_range') or '—'}")
    print(f"  数据新鲜度: {_fmt_num((d.get('fresh_ratio') or 0) * 100, '{:.0f}', '—')}%")

    print(f"\n  因子信号诊断:")
    for fname, stats in (d.get('factor_stats') or {}).items():
        _uv = stats.get('unique_values') or 0
        sig = "✅" if _uv >= 3 else "❌"
        print(f"    {sig} {fname}: {stats.get('n_samples') or 0}条, "
              f"{_uv}个唯一值, "
              f"范围 {stats.get('min') if stats.get('min') is not None else '—'}"
              f"~{stats.get('max') if stats.get('max') is not None else '—'}")

    old = report.get('old_weights', {})
    new = report.get('proposed_weights', {})
    deltas = report.get('factor_deltas', {})

    if new:
        print(f"\n  权重对比:")
        print(f"  {'因子':<18} {'当前':>6} {'建议':>6} {'变化':>6}")
        print(f"  {'-'*18} {'-'*6} {'-'*6} {'-'*6}")
        for fname in sorted(set(list(old.keys()) + list(new.keys()))):
            o = old.get(fname, 0)
            n = new.get(fname, 0)
            d = deltas.get(fname, {}).get('delta', n - o)
            mark = " ⚠️" if abs(d) >= 0.05 else ""
            print(f"  {fname:<18} {o:>6.0%} {n:>6.0%} {d:>+6.0%}{mark}")
    else:
        print(f"\n  ⚠️ Ridge 未产出有效权重")

    rd = report.get('ridge_detail', {})
    if rd.get('coefficients'):
        print(f"\n  Ridge 回归系数 (R²={rd.get('r2_score', '?'):})")
        for f, c in rd['coefficients'].items():
            print(f"    {f}: {c:+.6f}")

    print("=" * 55)


if __name__ == '__main__':
    from scripts.daily_job import job_lock
    _lock_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              'data', 'cache', 'eod_stock_picker.lock')
    with job_lock(_lock_path) as _acquired:
        if not _acquired:
            logger.error('另一选股进程仍在运行，本次不启动')
            sys.exit(1)
        main()
