# -*- coding: utf-8 -*-
"""长线退出规则常量与描述的唯一来源（升级②：等价重构，不改数值）。

历史行为：core/scoring_model 的长线分支把 +15%/-8% 硬编码在价格与文案里，
strategies/long_term 又把「3-6个月」持有建议硬编码。本模块把这些约定值集中为
**唯一常量来源**，两个消费方改为引用；短线 sell_config（含 ATR / T+N / 不设止盈）
仍归短线逻辑所有，与本模块无关。

所有数值入参经 core.numeric 的 is_finite / float_or 归一，非有限值回退到默认值，
保证历史文案（如 +15% / -8% / 3-6个月）逐字不变。
"""

from core.numeric import float_or, is_finite

__all__ = [
    'DEFAULT_TAKE_PROFIT', 'DEFAULT_STOP_LOSS',
    'DEFAULT_MIN_HOLD_MONTHS', 'DEFAULT_MAX_HOLD_MONTHS',
    'DEFAULT_HOLD_ADVICE',
    'normalize', 'describe', 'hold_range', 'hold_advice',
]

# 长线默认退出阈值（历史约定值，禁止随意调整）
DEFAULT_TAKE_PROFIT = 0.15
DEFAULT_STOP_LOSS = -0.08
# 长线默认持有建议（与历史文案一致）
DEFAULT_MIN_HOLD_MONTHS = 3
DEFAULT_MAX_HOLD_MONTHS = 6
DEFAULT_HOLD_ADVICE = "建议按月跟踪北向资金变化和季报业绩"


def normalize(take_profit=None, stop_loss=None,
              min_hold_months=None, max_hold_months=None):
    """把长线退出参数归一为有限 float / int。

    非有限（None / NaN / Inf / 非数值 / bool）一律回退到默认值，
    与历史「无 config 时使用约定值」的行为一致。不抛异常，不阻断主流程。
    显式使用 is_finite（契约 A 唯一判据）+ float_or（缺失→默认值）。
    """
    if is_finite(take_profit):
        tp = float_or(take_profit, DEFAULT_TAKE_PROFIT)
    else:
        tp = DEFAULT_TAKE_PROFIT
    if is_finite(stop_loss):
        sl = float_or(stop_loss, DEFAULT_STOP_LOSS)
    else:
        sl = DEFAULT_STOP_LOSS
    if is_finite(min_hold_months):
        mn = int(float_or(min_hold_months, DEFAULT_MIN_HOLD_MONTHS))
    else:
        mn = DEFAULT_MIN_HOLD_MONTHS
    if is_finite(max_hold_months):
        mx = int(float_or(max_hold_months, DEFAULT_MAX_HOLD_MONTHS))
    else:
        mx = DEFAULT_MAX_HOLD_MONTHS
    return tp, sl, mn, mx


def describe(price, take_profit=None, stop_loss=None):
    """长线退出文案（与历史 _generate_reasoning 长线分支逐字一致）。

    返回形如：「中长期配置价值。目标{price*1.15:.2f}（+15%），
    止损{price*0.92:.2f}（-8%）。」；
    数值恒等式 1.0+0.15==1.15 / 1.0+(-0.08)==0.92 保证输出逐字不变。
    """
    p = float_or(price, 0.0) if is_finite(price) else 0.0
    tp, sl, _, _ = normalize(take_profit, stop_loss)
    return (f"中长期配置价值。"
            f"目标{p * (1.0 + tp):.2f}（+{abs(tp) * 100:.0f}%），"
            f"止损{p * (1.0 + sl):.2f}（-{abs(sl) * 100:.0f}%）。")


def hold_range(min_hold_months=None, max_hold_months=None):
    """长线持有期区间（不含「个月」后缀），如「3-6」。"""
    _, _, mn, mx = normalize(None, None, min_hold_months, max_hold_months)
    return f"{mn}-{mx}"


def hold_advice(min_hold_months=None, max_hold_months=None):
    """长线持有期建议；文案与历史 get_hold_advice 逐字一致。"""
    return f"{hold_range(min_hold_months, max_hold_months)}个月", DEFAULT_HOLD_ADVICE
