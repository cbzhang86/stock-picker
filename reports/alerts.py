# -*- coding: utf-8 -*-
"""运行告警分级（2026-12-09 易用性 #2）。

只依据调用方传入的 run_context / source_status 判定：不读文件、不联网、不重跑策略。
任何异常都在函数内吞掉并只记 warning，绝不阻断选股或简报交付。

分级口径沿用 reports/market_briefing.py::_degradation_note 的既有不变式：
受影响因子权重合计 >= 30% 视为关键加分项失效 → CRIT；其余降级 → WARN/INFO。
"""
import logging
from typing import Dict, List, Optional

from core.numeric import is_finite, opt_float, sanitize_nan
from core.trading_calendar import beijing_now

logger = logging.getLogger(__name__)

_CRITICAL_WEIGHT_SHARE = 0.30

# 与 reports/market_briefing.py::_SOURCE_FACTOR_IMPACT 同源：优先运行时读取简报模块
# （维护只改一处），导入失败才用这份镜像，避免告警因简报模块不可用而整体消失。
_FALLBACK_SOURCE_FACTOR_IMPACT = {
    'akshare_codes': ['全部因子'],
    'tencent_quote': ['全部因子'],
    'sina_quote': ['size', 'valuation_fundamental', 'liquidity'],
    'mootdx_kline': ['technical', 'volume_price', 'momentum', 'reversal_20d',
                     'liq_dev', 'vol_dev', 'volatility', 'liquidity'],
    'baostock_kline': ['technical', 'volume_price', 'momentum', 'reversal_20d',
                       'liq_dev', 'vol_dev', 'volatility', 'liquidity'],
    'akshare_fund_flow': ['capital_flow'],
    'ths_fund_flow': ['capital_flow'],
    'big_deal': ['capital_flow'],
    'asharehub_moneyflow': ['capital_flow'],
    'akshare_north_flow': ['north_flow'],
    'asharehub_tech_factors': ['technical'],
    'asharehub_concepts': ['hot_theme'],
    'ths_hot': ['hot_theme'],
    'eastmoney_blocks': ['hot_theme'],
    'asharehub_financial': ['fundamental', 'valuation'],
    'dragon_tiger': ['dragon_tiger'],
    'lockup': [],
}


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value, limit: int = 100) -> str:
    return '' if value is None else str(value)[:limit]


def _num_text(value, digits: int = 2) -> str:
    """数值统一走 core.numeric；非有限值显示未知，绝不把 nan 写进文案。"""
    if not is_finite(value):
        return '未知'
    text = f'{float(value):.{digits}f}'
    return text.rstrip('0').rstrip('.') if digits > 0 else text


def _alert(level: str, code: str, message: str) -> dict:
    return {'level': level, 'code': code, 'message': str(message)[:220]}


def _source_factor_impact() -> dict:
    try:
        from reports.market_briefing import _SOURCE_FACTOR_IMPACT
        if isinstance(_SOURCE_FACTOR_IMPACT, dict) and _SOURCE_FACTOR_IMPACT:
            return _SOURCE_FACTOR_IMPACT
    except Exception as e:
        logger.warning(f'告警读取降级影响映射失败，改用内置镜像: {str(e)[:80]}')
    return _FALLBACK_SOURCE_FACTOR_IMPACT


def _affected_factors(failed):
    mapping = _source_factor_impact()
    affected = set()
    all_factors = False
    for key in failed:
        for factor in mapping.get(key) or []:
            if factor == '全部因子':
                all_factors = True
            else:
                affected.add(factor)
    return all_factors, sorted(affected)


def _weight_share(affected, mode) -> Optional[float]:
    """复用 ScoringModel 的生效权重；算不出时返回 None（只按因子名提示，不伪造占比）。"""
    if not affected:
        return None
    try:
        from core.scoring_model import ScoringModel
        weights = _as_dict(ScoringModel().get_weights(mode or 'short'))
    except Exception as e:
        logger.warning(f'告警读取生效权重失败（按因子名提示）: {str(e)[:80]}')
        return None
    share = 0.0
    for factor in affected:
        weight = opt_float(weights.get(factor))
        if weight is not None:
            share += weight
    return share if is_finite(share) else None


def _finalize(alerts: List[dict]) -> List[dict]:
    order = {'CRIT': 0, 'WARN': 1, 'INFO': 2}
    alerts.sort(key=lambda a: order.get(a.get('level'), 9))
    if not any(a.get('level') in ('CRIT', 'WARN') for a in alerts):
        alerts.append(_alert('INFO', 'RUN_CONTEXT_OK', '运行上下文与数据源未发现需要升级的告警'))
    return sanitize_nan(alerts)


def evaluate_alerts(run_context: Optional[dict], source_status: Optional[dict] = None) -> List[dict]:
    """评估运行告警：每条含 level(INFO/WARN/CRIT)、code、message。

    run_context 为 None/空 dict 视为 CRIT；日期早于北京时间今日视为过期残档（CRIT）。
    source_status 缺省时回退 run_context['data_source_status']，仍缺省则不报数据源代码。
    """
    try:
        ctx = _as_dict(run_context)
        if not ctx:
            return _finalize([_alert('CRIT', 'RUN_CONTEXT_MISSING',
                                     '运行上下文缺失或不可读，决策依据无法追溯')])

        alerts: List[dict] = []
        today = beijing_now().date().isoformat()
        day = _text(ctx.get('date') or ctx.get('run_id'), 20)
        if day:
            if '-' in day:
                stale = day < today
            elif len(day) == 8 and day.isdigit():
                stale = day < today.replace('-', '')
            else:
                stale = False
            if stale:
                alerts.append(_alert('CRIT', 'RUN_CONTEXT_STALE',
                                     f'运行上下文日期 {day} 早于北京时间今日 {today}，可能是残档'))
        else:
            alerts.append(_alert('WARN', 'RUN_CONTEXT_DATE_UNKNOWN',
                                 '运行上下文缺少日期，无法确认是否当日档'))

        src = _as_dict(source_status) or _as_dict(ctx.get('data_source_status'))
        failed = {k: v for k, v in src.items()
                  if isinstance(v, dict) and v.get('available') is False}
        degraded = {k: v for k, v in src.items()
                    if isinstance(v, dict) and v.get('available') is not False
                    and v.get('degraded') is True}
        if failed:
            labels = [_text(v.get('label') or k, 40) for k, v in failed.items()]
            all_factors, affected = _affected_factors(failed.keys())
            share = 1.0 if all_factors else _weight_share(affected, _text(ctx.get('mode'), 12))
            scope = '全部因子' if all_factors else ('、'.join(affected) if affected else '因子映射未登记')
            if share is not None and is_finite(share) and share >= _CRITICAL_WEIGHT_SHARE:
                alerts.append(_alert('CRIT', 'DATA_SOURCE_CRITICAL',
                                     f"数据源失败（{'、'.join(labels[:4])}）影响 {scope}，"
                                     f"权重合计约 {share * 100:.0f}%，关键评分依据失效"))
            else:
                pct = f'约 {share * 100:.0f}%' if share is not None and is_finite(share) else '未知'
                alerts.append(_alert('WARN', 'DATA_SOURCE_DEGRADED',
                                     f"数据源失败（{'、'.join(labels[:4])}）影响 {scope}，权重合计 {pct}"))
        if degraded:
            labels = [_text(v.get('label') or k, 40) for k, v in degraded.items()]
            alerts.append(_alert('INFO', 'SOURCE_BUDGET_LIMITED',
                                 f"预算受限源 {len(degraded)} 个（{'、'.join(labels[:4])}），仅缓存可用"))

        ensemble = _as_dict(ctx.get('ensemble'))
        dropped = ensemble.get('dropped')
        if isinstance(dropped, list) and dropped:
            codes = [_text(_as_dict(d).get('code') or '未知', 16) for d in dropped[:5]]
            alerts.append(_alert('WARN', 'ENSEMBLE_DROPPED',
                                 f"集成策略丢弃 {len(dropped)} 只标的（{'、'.join(codes)}）"))
        action = _text(ensemble.get('conflict_action'), 20)
        if action.lower() == 'drop':
            alerts.append(_alert('WARN', 'ENSEMBLE_CONFLICT_DROP',
                                 '集成冲突动作为 drop，分歧标的未进入推荐'))
        if ensemble.get('policy_enabled') is False:
            alerts.append(_alert('INFO', 'ENSEMBLE_DISABLED', '集成策略未启用，仅用主模型评分'))

        regime = _as_dict(ctx.get('regime'))
        gate = _as_dict(regime.get('market_gate'))
        if gate.get('open') is False:
            reason = _text(gate.get('reason'), 80)
            suffix = f'（{reason}）' if reason else ''
            alerts.append(_alert('WARN', 'MARKET_GATE_CLOSED',
                                 f"市场宽度闸门关闭，宽度 {_num_text(gate.get('breadth'))}{suffix}"))

        killswitch = _as_dict(regime.get('killswitch'))
        if killswitch.get('triggered') is True:
            alerts.append(_alert('WARN', 'KILLSWITCH_TRIGGERED',
                                 f"收益熔断已触发（累计 {_num_text(killswitch.get('cum_return'))}% / "
                                 f"{_num_text(killswitch.get('n_days'), 0)} 日）"))

        stop_reason = _text(ctx.get('stop_reason'), 160)
        if stop_reason:
            alerts.append(_alert('WARN', 'STOP_REASON', f'策略停推：{stop_reason}'))

        return _finalize(alerts)
    except Exception as e:
        logger.warning(f'告警评估失败（不影响主流程）: {str(e)[:120]}')
        return [_alert('WARN', 'ALERT_EVALUATION_FAILED', '告警评估异常，详见日志')]
