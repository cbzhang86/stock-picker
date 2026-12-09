"""
核心评分模型 — 多因子加权评分系统

设计参考：
  - claude-for-financial-services-cn china-deal-screening 七维评分模型
  - TradingAgents-CN-lite schemas.py 5档评级枚举
  - 原提示词中的因子权重分配

支持：
  - 短线/长线双模式权重
  - 可版本化的权重管理
  - 因子分项展开（可解释性）
  - 评级映射
"""

import json
import math
import os
import logging
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass

import numpy as np
import pandas as pd

from core.factor_library import FactorLibrary, _is_finite_number
from core import exit_rules

logger = logging.getLogger(__name__)


# ---- 评分等级 ----
@dataclass
class RatingLevel:
    """5档评级（参考 TradingAgents-CN-lite PortfolioRating）"""
    name: str
    min_score: float
    max_score: float
    label_cn: str

RATING_LEVELS = [
    RatingLevel('buy', 80, 101, '买入'),
    RatingLevel('overweight', 65, 80, '增持'),
    RatingLevel('hold', 45, 65, '持有'),
    RatingLevel('underweight', 25, 45, '减持'),
    RatingLevel('sell', 0, 25, '卖出'),
]


def score_to_rating(score: float) -> Tuple[str, str]:
    """分数 → 评级"""
    score = min(max(score, 0), 100)  # 先截断到0-100
    for level in RATING_LEVELS:
        if level.min_score <= score < level.max_score:
            return level.name, level.label_cn
    return 'sell', '卖出'


# 2026-09-22（第二轮回归 P2-1）：横截面百分位的最小样本阈值。
# 病理场景 = 池中**只有 1 只**票有数据 → percentile=1.0（n=1 时"唯一值"既是
# 最大也是最小）→ 100 分，与同池其他票的中性 50 形成断崖。
# 阈值取 2：≥2 个样本即可产生有意义的相对排序（2 只票 → 0.5/1.0，方向正确）；
# n=1 时全池保持中性。守卫测试 test_size_factor / test_deviation_factors
# 锁定的 2~3 票行为与此一致。
MIN_CROSS_SECTION_N = 2


class ScoringModel:
    """
    核心评分模型

    支持：
    - 短线/长线权重
    - 权重版本管理（JSON序列化）
    - 单股票评分 + 批量排序
    """

    # 默认权重（fallback 兜底，2026-09-06 审查修复：与 data/weights/v1.json
    # 对齐。原先 DEFAULT 与 v1.json 严重矛盾（hot_theme 0.10 vs 0.50），
    # 一旦 v1.json 丢失会静默回退到 DEFAULT 导致选股行为 5× 漂移）。
    DEFAULT_WEIGHTS = {
        'short': {
            # 2026-09-19 方案G（保守混合，用户决策后定稿，与 v1.json/config.yml 同步）：
            # 口径 = ret_hold1d（尾盘买入，与实盘一致）。
            # 证据：2024-01~2026-09 全市场 OOS，Top5 日均超额 +1.845%（t=21.4）
            # vs 旧基线（hot/rev 等权）+0.850%（t=9.4）。训练/持有切分寻优（500 组
            # 随机搜索 + 坐标精修）持有期最优 +1.754% 未显著超越 G → G 已在持有期前沿。
            # （2026-09-21 更正：原注释写 1.799%，与 config.yml / SKILL.md / README 的
            #  1.754% 不一致。1.754% 是"训练期最优解在持有期的收益"，1.799% 是
            #  "坐标精修训练期最优解在持有期的收益"，两者是不同口径。）
            # 核心增量 = liq_dev（缩量偏离）0.14 / vol_dev（波动收敛偏离）0.07。
            # 噪声腿保留 0.08（用户决策"不归零"，实证代价 0.031 pp/日）。
            'capital_flow': 0.022580645161290318,
            'north_flow': 0.00,   # 2024-08 起北向官方停发，仅东财估算口径
            'momentum': 0.045161290322580636,
            'technical': 0.045161290322580636,
            'volume_price': 0.045161290322580636,
            'hot_theme': 0.00,
            'liq_dev': 0.30,
            'reversal_20d': 0.22580645161290316,
            'vol_dev': 0.15806451612903225,
            'volatility': 0.1354838709677419,
            'dragon_tiger': 0.022580645161290318,
            # 2026-09-21 补登记（守卫测试 test_default_weights_keys_match_v1）：
            # 以下两个零权重键此前只登记在 v1.json 与 config.yml，fallback 层
            # 缺键。`_weights_equivalent` 把缺键当作 0，所以三层"等价性"测试
            # 一直通过 —— 但 v1.json 一旦丢失/被清空，回落到本层后这些因子
            # 从"显式权重 0"退化为"未登记"，会走 factors.get 的默认 50 静默
            # 路径，与"零权重链路先通、≥60 交易日后再审批加权"的约定不对称。
            'size': 0.00,      # 小市值（估值快照积累 ≥60 交易日后 OOS 验证）
            'liquidity': 0.00,  # 原始流动性（已证伪：84% 是小市值效应）
            # 2026-09-22 补登记（缺陷排查 P2-36）：这两个键此前只写在 config.yml，
            # v1.json 与本层均缺 → 三层键集不一致（`_weights_equivalent` 把缺键当 0
            # 故等价性测试恒过，但 v1.json 丢失回落本层时"显式 0"退化为"未登记"）。
            'valuation_fundamental': 0.00,  # 通达信估值/基本面（链路已通，待 OOS）
            'event_catalyst': 0.00,         # 事件催化（链路已通，待 OOS）
        },
        'long': {
            'fundamental': 0.40,
            'north_flow': 0.00,
            'momentum': 0.25,
            'valuation': 0.20,
            'institutional': 0.15,
        }
    }

    def __init__(self, weights: dict = None, model_version: str = 'v1',
                 weights_dir: str = 'data/weights', sell_config: dict = None):
        self.factor_lib = FactorLibrary()
        self.model_version = model_version
        self.weights_dir = weights_dir
        self.sell_config = sell_config or {}
        os.makedirs(self.weights_dir, exist_ok=True)

        # 加载权重（优先级：v1.json > config传入 > DEFAULT_WEIGHTS）
        loaded = self._load_weights(model_version)
        if loaded:
            self.weights = loaded
            # 2026-09-14 整体审查 P3 附带修复：原比较 `weights != loaded` 恒为真——
            # loaded 是 {short:…, long:…} 嵌套结构、weights 是扁平的单一模式权重，
            # 两者永不相等 → 该告警长期是假阳性（被文档列为"已知无害告警"）。
            # 改为语义等价比较（缺失键视为 0、容差 1e-9），使告警只在**真不一致**时出现。
            if weights and not any(
                    self._weights_equivalent(weights, v)
                    for v in loaded.values() if isinstance(v, dict)):
                logger.warning("v1.json 权重与 config.yml 不一致！config 权重被忽略。")
            logger.info(f"权重从 {model_version}.json 加载")
        elif weights:
            self.weights = weights
            logger.info(f"权重从 config 加载（v1.json 尚不存在）")
        else:
            self.weights = self.DEFAULT_WEIGHTS
            logger.info("权重从 DEFAULT_WEIGHTS 加载")

    @staticmethod
    def _weights_equivalent(a: Dict, b: Dict, tol: float = 1e-9) -> bool:
        """权重语义等价比较（2026-09-14 整体审查新增）。

        用于判断"config.yml 传入的权重"与"v1.json 中某一模式的权重"是否一致：
          - 缺失键视为 0（v1.json 不收录零权重因子，config.yml 会显式写 0.00）；
          - None / 非数值一律按 0 处理；
          - 浮点比较带容差。
        """
        keys = set(a) | set(b)
        try:
            return all(
                abs(float(a.get(k) or 0) - float(b.get(k) or 0)) <= tol
                for k in keys
            )
        except (TypeError, ValueError):
            return False

    def _load_weights(self, version: str) -> Optional[Dict]:
        """从文件加载权重"""
        path = os.path.join(self.weights_dir, f'{version}.json')
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"加载权重失败 {path}: {e}")
        return None

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def save_weights(self, version: str = None):
        """保存当前权重"""
        if version is None:
            version = self.model_version
        path = os.path.join(self.weights_dir, f'{version}.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(self.weights, f, ensure_ascii=False, indent=2)
        logger.info(f"权重已保存: {path}")

    def get_weights(self, mode: str = 'short') -> Dict:
        """获取指定模式的权重"""
        # 处理扁平权重 dict（从 config.yml 直接传入，无 'short'/'long' 嵌套）
        # 例: {'capital_flow': 0.25, 'north_flow': 0.10, ...}
        if mode in self.weights:
            return self.weights[mode]
        # 扁平 dict：检查是否有因子名作为 key（而非模式名）
        if self.weights and any(k in self.weights for k in self.DEFAULT_WEIGHTS.get(mode, {})):
            return self.weights
        return self.DEFAULT_WEIGHTS.get(mode, {})

    def score_stock(self, stock_data: Dict, mode: str = 'short') -> Dict:
        """
        对单只股票评分

        参数：
          stock_data: {
              'code': '000001',
              'name': '平安银行',
              'price': 12.50,
              'main_fund_accumulated': 5000_0000,   # 主力累计流入
              'north_flow_accumulated': 2000_0000,  # 北向累计流入
              'rps_20': 85,                         # RPS值
              'macd_status': {...},                  # MACD状态
              'volume_ratio': 1.2,                   # 量比
              'turnover': 2.5,                       # 换手率
              'risk_check': {'passed': True, ...},   # 风控结果
              'pct_chg': 1.5,                        # 当日涨幅
              'amount': 500_000_000,                 # 成交额
          }

        返回：
          {
              'score': 85.0,       # 总分 0-100
              'rating': 'buy',     # 评级
              'rating_cn': '买入', # 中文评级
              'breakdown': {...},  # 各因子分项
              'decision': '推荐买入' # 决策建议
          }
        """
        score = 0.0
        breakdown = {}
        # 2026-09-22 修复（契约 A）：权重文件被手工编辑成 null/NaN/非法字符串时，
        # `sum(weights.values())` 与 `factor_score * weight` 都会 TypeError 中断
        # 当日全流程。非有限权重一律视同缺失（按 0 处理）并告警。
        weights = dict(self.get_weights(mode) or {})
        _bad_w = [k for k, v in weights.items() if not _is_finite_number(v)]
        if _bad_w:
            logger.warning(f"权重表存在非有限值，按 0 处理: {_bad_w}")
        weights = {k: (float(v) if _is_finite_number(v) else 0.0)
                   for k, v in weights.items()}

        # 计算各因子得分
        # P2-K hook（2026-09-05 审查报告）：横截面标准化由 rank_stocks 批量注入
        # _factor_scores（缓存批量现算结果）+ _factors_override（标准化后的分值）。
        # 仅当 config short_term.sell.standardize=true 时注入；单股直调路径不受影响。
        factors = stock_data.get('_factor_scores') \
            or self.factor_lib.compute_all_factors(stock_data, mode)
        override = stock_data.get('_factors_override')
        if override:
            for k, v in override.items():
                if k in factors and v is not None:
                    factors[k] = v

        # 判断各因子是否有真实数据支撑，将"数据不可用"的因子权重重分配给活跃因子
        # 防止 45% 权重输出恒定 50 分导致总分被压缩
        # risk 因子不参与加权（语义上它是过滤/惩罚，不是分项；详见文末 risk penalty 段）
        neutral_weight = 0.0
        factor_scores = {}
        weighted_score = 0.0
        for factor_name, weight in weights.items():
            if factor_name == 'risk':
                continue  # risk 走后的 penalty 路径，不在加权循环里混
            factor_score = factors.get(factor_name, 50.0)
            is_neutral = False

            # 2026-09-22 修复（契约 A · 缺陷排查 P0）：`dict.get(k, default)` 的
            # 默认值**只在键缺失时生效**——键存在而值为 None/NaN/±Inf 时默认值无效，
            # 后续 `factor_score * effective_weight` 会直接 TypeError 中断当日全流程，
            # 或产出 NaN 总分（被 `score >= min_score` 恒 False 静默剔除，日志却报
            # "门槛过滤"）。统一按"数据不可用"处理：回落中性 50 并触发权重让渡。
            if not _is_finite_number(factor_score):
                factor_score = 50.0
                is_neutral = True
            else:
                factor_score = float(factor_score)

            # 资金流/北向：原始数据为 None → 数据不可用
            if factor_name == 'capital_flow' and stock_data.get('main_fund_accumulated') is None:
                is_neutral = True
            if factor_name == 'north_flow' and stock_data.get('north_flow_accumulated') is None:
                is_neutral = True
            # 通达信新因子（2026-09-05 新增）
            if factor_name == 'valuation_fundamental' and stock_data.get('fundamentals') is None:
                is_neutral = True
            if factor_name == 'event_catalyst' and not stock_data.get('recent_events'):
                is_neutral = True
            # 小市值（2026-09-18 R-B）：无市值数据 → 数据不可用（权重让渡）
            if factor_name == 'size' and stock_data.get('total_market_cap') is None:
                is_neutral = True
            # 热点题材（2026-09-05 审查 P1-2）：hot_theme 依赖 is_hot_stock /
            # blocks / concept_names 三源。三者全部缺失（回测快照无热点历史、
            # 或实盘字段意外丢失）→ 数据不可用，权重让渡给活跃因子。
            # 注意区分"查过但不是热点"（is_hot_stock=False 存在）——那是真实
            # 信号，不算缺失，否则实盘 hot_theme 永远失效。
            # 2026-12-08 审查（MED 空壳型假信号）：get_stock_blocks 失败时返回的是
            # {'total': 0, 'boards': [], 'concept_tags': []} —— 一个真值 dict。
            # 用 not stock_data.get('blocks') 判空会把它当成「查过且有归属」，
            # 于是东财板块接口挂掉时 hot_theme 不再让渡权重，而是拿空壳当真数据
            # 去算一个中性 50 分并计入总分。判据改为看 total / 非空列表。
            _blocks = stock_data.get('blocks') or {}
            _blocks_empty = not (
                (isinstance(_blocks, dict)
                 and (_blocks.get('total') or _blocks.get('boards')
                      or _blocks.get('concept_tags')))
                or (not isinstance(_blocks, dict) and _blocks))
            if factor_name == 'hot_theme' \
                    and 'is_hot_stock' not in stock_data \
                    and _blocks_empty \
                    and not stock_data.get('concept_names'):
                is_neutral = True

            # 2026-12-08 补：长线三因子此前**完全没有可用性判定**。
            # 上面那一整段 is_neutral 判据用的全是短线因子名（capital_flow /
            # size / hot_theme / _peri_map 里的七个），而 long_term 的
            # fundamental(0.40) / valuation(0.20) / institutional(0.15) 三条腿
            # 共 0.75 权重从来不走这些分支 —— 数据缺失时它们照样按 50 分计入，
            # 属于「缺失数据伪装成有效信号」，与 2026-09-19 修掉的那次同构。
            # 实测依据：data/cache/tdx_fundamentals.db 的 fundamentals 表
            # 只有 5 只票（600519/300750/002594/600183/002415），
            # dragon_tiger 与 main_fund_accumulated 在长线路径基本拿不到，
            # 于是 institutional 实际恒等于 calc_institutional_score() 的 50 分。
            # 口径：
            #   fundamental —— 无 roe/eps 且无 pe/pb → 无法算基本面分 → 让渡
            #   valuation   —— 无 pe 且无 pb → 无法算估值分 → 让渡
            #   institutional —— 无龙虎榜且无主力净流入 → 恒 50 → 让渡
            if factor_name == 'fundamental':
                _has_ratio = (_is_finite_number(stock_data.get('pe'))
                              or _is_finite_number(stock_data.get('pb')))
                _has_quality = (_is_finite_number(stock_data.get('roe'))
                                or _is_finite_number(stock_data.get('eps'))
                                or bool(stock_data.get('financial_indicators')))
                if not _has_ratio and not _has_quality:
                    is_neutral = True
            if factor_name == 'valuation':
                # 2026-12-08 审查（MED 判据错位）：calc_valuation_score 的入参
                # （core/factor_library.py:478 起）只读 pb / ps / div_yield，pe 在
                # 该函数里明确「不使用（保留字段以兼容上层调用）」。旧判据看 pe，
                # 于是「有 pe 但没 pb」的票被判成有数据，实际拿到的仍是中性 50 分
                # —— 又一次「缺失伪装成有效信号」。判据改为与消费端一致。
                if not (_is_finite_number(stock_data.get('pb'))
                        or _is_finite_number(stock_data.get('ps'))
                        or _is_finite_number(stock_data.get('dividend_yield'))):
                    is_neutral = True
            if factor_name == 'institutional':
                if (stock_data.get('dragon_tiger') is None
                        and stock_data.get('main_fund_accumulated') is None):
                    is_neutral = True

            # 2026-09-19 补（全项目深查 P1-1）：K 线派生的四个新启用因子
            # （liq_dev / vol_dev / volatility / liquidity）此前不在白名单里，
            # 缺失时 factor_library 返回的中性 50 被当作**真实数据**计入权重，
            # 与 OOS 验证口径（NaN 剔除，缺数据行不进 IC）不一致 ——
            # 与"专家失明"同构：缺失数据伪装成有效信号参与加权。
            # 判定依据 = 原始百分位是否写入（由 rank_stocks 计算）：
            #   有百分位 → 真实横截面值（0-100）可参与排序
            #   无百分位 → 数据不足（K 线行数不够 / 快照模式无行情）→ 让渡权重
            # 2026-09-22 修复（剩余项 #2）：momentum / reversal_20d 接入可用性判定。
            # 上游（strategies/short_term.py 的 3 个 fallback 分支）已改为"无 K 线
            # → raw_return_20=None → 不参与横截面 rank → 无 rps_20"，
            # 因此 rps_20 现在是**可靠的可用性判据**：
            #   有 rps_20 → 真实横截面分位（0-100）
            #   无 rps_20 → 数据不足 → 中性 50 + 让渡权重（与 liq_dev 等四因子同机制）
            # 口径一致性：OOS 面板的 daily_ic 本就剔除 NaN 行，即动量/反转的 IC
            # 证据**只来自有数据的样本**——实盘对缺数据票让渡权重与该证据口径一致，
            # 而此前的"伪造 0 → 最低分位"反而与 OOS 口径相悖。
            _peri_map = {
                'liq_dev': '_liq_dev_percentile',
                'vol_dev': '_vol_dev_percentile',
                'volatility': '_volatility_percentile',
                'liquidity': '_liquidity_percentile',
                'size': '_size_percentile',
                'momentum': 'rps_20',
                'reversal_20d': 'rps_20',
            }
            if factor_name in _peri_map \
                    and not _is_finite_number(stock_data.get(_peri_map[factor_name])):
                # 2026-09-22（第二轮回归 P3-5）：原 `is None` 判不出 NaN ——
                # NaN 分位会被当作"真实横截面值"参与加权（契约 A 违反）。
                is_neutral = True

            # （历史遗留说明已删除：momentum/reversal_20d 已于 2026-09-22 接入
            #   _peri_map 可用性判定，见上方注释；上游伪造 0 的三个分支同步修复。）

            factor_scores[factor_name] = (factor_score, weight, is_neutral)
            if is_neutral:
                neutral_weight += weight

        # 活跃因子权重总和（risk 不在内）
        # 改进：用 weights 实际总和作为分母，避免 config 删/加键时分母硬编码 1.0 漂移
        weights_total = sum(weights.values()) if weights else 1.0
        active_weight = weights_total - neutral_weight

        for factor_name, (factor_score, weight, is_neutral) in factor_scores.items():
            if is_neutral:
                # 数据不可用：权重全部让渡给活跃因子，自身不贡献分数。
                # （此前实现同时"按原权重×50 计入"+"active 因子吸收权重"= 双重计权，
                #   权重总和变成 1+neutral_weight，数据缺失时分数反而虚高）
                breakdown[factor_name] = {
                    'raw_score': round(factor_score, 2),
                    'weight': weight,
                    'weighted': 0.0,
                    'effective_weight': 0.0,
                    'data_available': False,
                    'note': '接口不可用，权重已让渡给活跃因子'
                }
            else:
                # 数据可用：获得额外权重分配（按比例吸收不可用因子的权重）
                extra = (neutral_weight * weight / active_weight) if active_weight > 0 else 0
                effective_weight = weight + extra
                weighted = factor_score * effective_weight
                breakdown[factor_name] = {
                    'raw_score': round(factor_score, 2),
                    'weight': weight,
                    'effective_weight': round(effective_weight, 4),
                    'weighted': round(weighted, 2),
                    'data_available': True
                }
                weighted_score += weighted

        # 防御性兜底：active_weight <= 0（所有加权因子都数据不可用）时给中性 50，
        # 避免 weighted_score=0 → 总分 0。当前权重下不会触发（capital_flow/north_flow
        # 之外总有数据），但保留以防未来权重调整引入全 neutral 场景。
        if active_weight <= 0:
            weighted_score = 50.0

        # === Risk penalty（risk 改成纯扣分项，不进加权） ===
        # 设计：risk_filter 已经把 ST/解禁压力/成交额过低/涨停封死的票 in-pass 直接拦。
        # 留到打分阶段的票，可能仍有软风险（成交额偏低、换手率偏高、量比异常等），
        # 这些 penalty<0.8 的"软风险"通过这里在总分上扣减。
        risk_check = stock_data.get('risk_check', {})
        risk_penalty = 0.0
        risk_note = ''
        hard_block = False
        if risk_check:
            if not risk_check.get('passed', True):
                # 硬拦截（2026-09-05 审查 P2-6 统一语义）：risk_filter 保证
                # 未通过 ⇒ penalty ≥ 0.8。旧实现把硬失败也按 ×0.5 折减，
                # 与 rank_stocks 的"直接淘汰"不一致 —— 同一只票走批量路径
                # 被剔除、走单票路径却还能拿 ~57 分。统一为硬失败 = 0 分。
                hard_block = True
                risk_note = 'risk_check 未通过（硬拦截）'
            else:
                # passed=True 但 score_penalty 不为 0：软风险扣分
                # penalty < 0.4 → ×0.2（轻度软风险）
                # penalty ≥ 0.4 → ×0.5（较高风险如低成交额/高换手）
                # 分段系数让轻度软风险（量比异常 0.3）不受太大影响，
                # 同时让高风险的惩罚力度拉开差距
                risk_penalty = risk_check.get('score_penalty', 0)
                # 2026-09-22 修复（契约 A）：同上，值为 null 时默认值失效 →
                # `risk_penalty < 0.4` 直接 TypeError。非有限一律按 0（无扣分）。
                risk_penalty = float(risk_penalty) if _is_finite_number(risk_penalty) else 0.0
                if risk_penalty > 0:
                    risk_note = f"软风险扣分(penalty={risk_penalty})"

        if hard_block:
            score = 0.0
        else:
            risk_coeff = 0.2 if risk_penalty < 0.4 else 0.5
            score = weighted_score * (1 - risk_penalty * risk_coeff)

        # 追高惩罚（2026-09-07 P1 论证后实施，子代理结论：做成风控覆盖项而非
        # 独立加权因子——独立因子会与 hot_theme 0.50 重复计数）。
        # 华泰月度跟踪证实 A 股短线呈反转效应（沪深300 池 1 个月反转 IC 27.69%）：
        # 当日涨幅 >7% 的票次日均值回归风险高。惩罚 = clip((pct-7)/(9.5-7),0,1)×0.5，
        # 即 7%→0%、9.5% 及以上→最多砍 50%。factor_raw 实测仅 1.2% 候选票
        # 涨幅>7%，正常场景几乎不触发（风险覆盖而非常规打分）。
        chase_pct = stock_data.get('pct_chg')
        try:
            chase_pct = float(chase_pct) if chase_pct is not None else None
        except (TypeError, ValueError):
            chase_pct = None
        if mode == 'short' and chase_pct is not None and chase_pct > 7.0:
            chase_penalty = min((chase_pct - 7.0) / 2.5, 1.0) * 0.5
            score *= (1 - chase_penalty)
            logger.info(f"追高惩罚 {stock_data.get('code')}: 当日涨幅 {chase_pct:.1f}% "
                        f"→ 分数 ×{1-chase_penalty:.2f}")

        # 转百分制 + 截断
        final_score = round(min(max(score, 0), 100), 2)

        # 评级
        rating_name, rating_cn = score_to_rating(final_score)

        # 决策建议
        decision = self._make_decision(final_score, mode)

        # 计算目标价和止损价（优先从 sell_config 读取）
        # 2026-09-22 修复（契约 A）：`stock_data.get('price', 0)` 在键存在而值为
        # None 时返回 None → `price * (1+tp)` TypeError。非有限一律按 0 处理
        # （与"键缺失"的既有行为一致，下游 `price<=0` 分支已有守卫）。
        _price_raw = stock_data.get('price', 0)
        price = float(_price_raw) if _is_finite_number(_price_raw) else 0.0
        if mode == 'short':
            # 2026-12-07 升级（用户 m17234 授权）：take_profit=0 表示**不设止盈**，
            # 此时 target_price 不再外推（置 0，下游渲染成"不设止盈"）。
            # stop_mode='atr' 时止损距离 = atr_mult × ATR14 —— 不再与固定距离取 max，
            # 因为固定 −2% 会把它压回去（旧实现等于 ATR 永不生效）。
            tp = self.sell_config.get('take_profit', 0.02)
            try:
                tp = float(tp)
            except (TypeError, ValueError):
                tp = 0.02
            # 2026-12-08 审查（MED 崩栈）：配置里把 stop_loss 写成 null 时
            # abs(None) 直接抛 TypeError，整轮推荐中断；与上面 tp 同口径兜底。
            try:
                sl = abs(float(self.sell_config.get('stop_loss', -0.02)))
            except (TypeError, ValueError):
                sl = 0.02
            if self.sell_config.get('stop_mode', 'fixed') == 'atr':
                atr = self._atr14(stock_data)
                if atr is not None and price > 0:
                    # 2026-12-08 审查（MED 崩栈）：配置写 atr_mult: null 或字符串时
                    # 这里 `None * atr` 抛 TypeError，整轮评分中断。atr 有值但乘数
                    # 不可用时回落到固定止损（下面 else 分支同口径）。
                    try:
                        _am = float(self.sell_config.get('atr_mult', 1.0))
                    except (TypeError, ValueError):
                        _am = None
                    sl_dist = _am * atr
                    if sl_dist is None:
                        sl_dist = price * sl
                    stop_price = round(max(price - sl_dist, 0.01), 2)
                else:
                    stop_price = round(price * (1 - sl), 2)
            else:
                stop_price = round(price * (1 - sl), 2)
            target_price = round(price * (1 + tp), 2) if tp > 0 else 0.0
        else:
            # 升级②：长线退出参数取自唯一来源 core.exit_rules（等价重构，数值不变）
            _lt_tp, _lt_sl, _, _ = exit_rules.normalize()
            target_price = round(price * (1.0 + _lt_tp), 2)
            stop_price = round(price * (1.0 + _lt_sl), 2)

        # 生成选股理由（一句话+数据）
        reasoning = self._generate_reasoning(stock_data, breakdown, mode)

        return {
            'code': stock_data.get('code', ''),
            'name': stock_data.get('name', ''),
            'price': price,
            'score': final_score,
            'rating': rating_name,
            'rating_cn': rating_cn,
            'breakdown': breakdown,
            'decision': decision,
            'target_price': target_price,
            'stop_price': stop_price,
            'reasoning': reasoning,
            'mode': mode,
            'model_version': self.model_version,
            'risk_blocked': hard_block,
        }

    @staticmethod
    def _atr14(stock_data: Dict) -> Optional[float]:
        """从 kline_df 计算 14 日 ATR（TR 简单均值）。

        P2-N 配套：stop_mode='atr' 时的波动率输入。无 K 线或行数 <15 时
        返回 None（调用方回退固定止损）——缺失显式处理，不用猜测值。
        """
        df = stock_data.get('kline_df')
        if df is None or len(df) < 15:
            return None
        try:
            import pandas as pd
            high = df['high'].astype(float)
            low = df['low'].astype(float)
            close = df['close'].astype(float)
            prev_close = close.shift(1)
            tr = pd.concat([high - low,
                            (high - prev_close).abs(),
                            (low - prev_close).abs()], axis=1).max(axis=1)
            atr = float(tr.tail(14).mean())
            return atr if atr > 0 else None
        except Exception:
            return None

    def _make_decision(self, score: float, mode: str) -> str:
        """生成决策建议"""
        if mode == 'short':
            if score >= 80:
                return '强烈推荐买入（尾盘）'
            elif score >= 65:
                return '建议买入（尾盘）'
            elif score >= 50:
                return '可关注，条件不足'
            else:
                return '不推荐'
        else:
            if score >= 80:
                return '强烈推荐建仓'
            elif score >= 65:
                return '建议分批建仓'
            elif score >= 50:
                return '可加入观察池'
            else:
                return '不推荐'

    def _generate_reasoning(self, stock_data: Dict, breakdown: Dict,
                            mode: str = 'short') -> str:
        """生成选股理由 — 一段话+关键数据"""
        parts = []

        # 资金面
        main_fund = stock_data.get('main_fund_accumulated', 0)
        if main_fund is not None and abs(main_fund) > 0:
            direction = '净流入' if main_fund > 0 else '净流出'
            parts.append(
                f"主力资金近10日{direction}约{abs(main_fund)/1e4:.0f}万元"
                if abs(main_fund) >= 1e4 else
                f"主力资金近10日{direction}{abs(main_fund):.0f}元"
            )
        elif main_fund is None:
            parts.append("主力资金接口当日不可用（已降权处理）")

        # 北向资金
        north = stock_data.get('north_flow_accumulated', 0)
        if north is not None and abs(north) > 0:
            nd = '净买入' if north > 0 else '净卖出'
            parts.append(f"北向资金近10日{nd}约{abs(north)/1e4:.0f}万元"
                         if abs(north) >= 1e4 else
                         f"北向资金近10日{nd}{abs(north):.0f}元")
        elif north is None:
            parts.append("北向资金接口当日不可用（已降权处理）")

        # 动量
        rps = stock_data.get('rps_20')
        # 2026-09-22 修复（第二轮回归 P3-3）：原 `if rps` 对 rps='85'（字符串，
        # 来自缓存反序列化）为真 → `float(rps)` 虽能转但与数值分支的判断
        # `not isinstance(rps,(int,float))` 组合后，字符串会**恒走
        # "短期涨幅强劲"**（因为 not isinstance → True），把 3 分位的弱动量
        # 说成"强劲"。缺失/不可解析时改口"暂无"，数值才做分位表述。
        rps_f = None
        if isinstance(rps, (int, float)) and not isinstance(rps, bool) \
                and math.isfinite(float(rps)):
            rps_f = float(rps)
        if rps_f is not None:
            parts.append(f"RPS 20日排位约{rps_f:.0f}分位"
                         if rps_f <= 100 else "短期涨幅强劲，RPS处于较高分位")
        elif rps:
            parts.append("动量数据暂不可用（已按中性处理）")

        # 技术面
        macd = stock_data.get('macd_status', {})
        if isinstance(macd, dict) and macd.get('status'):
            status_map = {
                'golden_cross': 'MACD金叉',
                'bullish': 'MACD多头排列',
                'death_cross': 'MACD死叉',
                'bearish': 'MACD空头排列',
            }
            status_cn = status_map.get(macd['status'], '')
            if status_cn:
                parts.append(status_cn)

        # 量价
        vol_ratio = stock_data.get('volume_ratio')
        if vol_ratio:
            ratio_desc = '放量' if vol_ratio > 1.2 else '缩量' if vol_ratio < 0.8 else '量能适中'
            parts.append(f"{ratio_desc}（量比{vol_ratio:.1f}）")

        # 热点题材
        if stock_data.get('is_hot_stock', False):
            blocks = stock_data.get('blocks', {})
            tags = blocks.get('concept_tags', []) if blocks else []
            if tags:
                parts.append(f"热门题材归属：{'、'.join(tags[:5])}")
            else:
                parts.append("同花顺强势股，有题材归因标签")

        # 龙虎榜（2026-08-14 修正：上榜≠利好，只展示机构真金白银方向）
        dt = stock_data.get('dragon_tiger', {})
        if dt and dt.get('records'):
            inst = dt.get('institution', {})
            # 2026-09-22 修复（契约 A）：值为 null 时 `get(..., 0)` 默认值失效 →
            # 比较/格式化直接 TypeError。非有限按 0（"无机构净买入"）处理。
            _inst_net = inst.get('net_amt', 0) if isinstance(inst, dict) else 0
            inst_net = float(_inst_net) if _is_finite_number(_inst_net) else 0.0
            if inst_net > 0:
                parts.append(f"龙虎榜机构净买入{inst_net:.0f}万")
            elif inst_net < 0:
                parts.append(f"龙虎榜机构净卖出{abs(inst_net):.0f}万")
            else:
                parts.append("龙虎榜上榜（无机构净买入）")

        # 评分汇总
        if breakdown:
            top_factor = max(breakdown.items(),
                           key=lambda x: x[1].get('weighted', 0))
            parts.append(f"最大贡献因子：{top_factor[0]}（{top_factor[1].get('raw_score', 0):.0f}分）")

        # 组合成段落
        if parts:
            reasoning = "；".join(parts) + "。"
        else:
            reasoning = "数据不足，评分仅供参考。"

        # 加上品质评价
        risk = stock_data.get('risk_check', {})
        if isinstance(risk, dict) and risk.get('passed', True):
            quality = "基本面稳健" if mode == 'long' else "流动性良好，风险可控"
            reasoning += f"整体{quality}，具备"

        # 2026-09-22 修复（契约 A）：同 score_stock 主体 —— `get('price', 0)` 对
        # 值为 None 的键无效 → `price * (1+tp)` TypeError（此前在
        # `_generate_reasoning` 这条路径上仍会崩）。
        price = stock_data.get('price', 0)
        price = float(price) if _is_finite_number(price) else 0.0
        if mode == 'short':
            # 从 sell_config 读取，避免 config.yml 调整后简报文案与实际参数脱节
            # （此前此处硬编码 1.02 / 0.98，与 score_stock 中的 sell_config 不一致）
            tp = self.sell_config.get('take_profit', 0.02)
            try:
                tp = float(tp)
            except (TypeError, ValueError):
                tp = 0.02
            # 2026-12-07：支持"不设止盈 + 持有 N 日"新纪律的文案
            _hold = self.sell_config.get('time_stop_days', 3)
            try:
                _hold = int(_hold)
            except (TypeError, ValueError):
                _hold = 3
            if self.sell_config.get('stop_mode', 'fixed') == 'atr':
                _atr_m = self.sell_config.get('atr_mult', 1.0)
                try:
                    _atr_m = float(_atr_m)
                except (TypeError, ValueError):
                    _atr_m = 1.0
                _stop_txt = f"止损 {_atr_m:.1f}×ATR（自适应）"
            else:
                # 2026-12-08 审查（MED 崩栈）：与 score_stock:507 同源 ——
                # stop_loss: null 时 abs(None) 抛 TypeError，reasoning 路径同样崩溃。
                try:
                    _sl = abs(float(self.sell_config.get('stop_loss', -0.02)))
                except (TypeError, ValueError):
                    _sl = 0.02
                _stop_txt = f"止损{price*(1-_sl):.2f}（-{_sl*100:.0f}%止损）"
            if tp > 0:
                reasoning += (f"短线交易价值。"
                             f"目标{price*(1+tp):.2f}（+{tp*100:.0f}%止盈），"
                             f"{_stop_txt}，T+{_hold} 时间止损。")
            else:
                reasoning += (f"短线交易价值。不设固定止盈（让盈利跑），"
                             f"{_stop_txt}，T+{_hold} 时间止损。")
        else:
            # 升级②：与 score_stock 共用 core.exit_rules，文案逐字保持历史输出
            reasoning += exit_rules.describe(price)

        return reasoning

    def rank_stocks(self, stocks_data: List[Dict], mode: str = 'short',
                    top_n: int = 3, min_score: float = 60,
                    diagnostics: Dict = None) -> List[Dict]:
        """
        批量选股评分 + 排序

        参数：
          stocks_data: 股票数据列表
          mode: 'short' / 'long'
          top_n: 最多返回N只
          min_score: 最低评分阈值
          diagnostics: 可选出参 dict。调用方传入后，若全部候选被门槛过滤清零，
                       会写入 top_unqualified（最高分标的的 code/name/score/
                       min_score/gap/candidates），供简报在"无推荐"时展示。
                       不传时行为与历史实现完全一致。

        返回：评分降序排列的推荐列表
        """
        # 横截面排名：capital_flow 用百分位替代绝对值评分，避免全员满分
        # 收集全部有效 main_fund_accumulated，在 200 只内排百分位
        main_values = [
            s.get('main_fund_accumulated')
            for s in stocks_data
            if s.get('main_fund_accumulated') is not None
            and abs(s['main_fund_accumulated']) > 0
        ]
        # 2026-09-22（第二轮回归 P2-1）：横截面分位在**只有 1 个样本**时退化
        # （n=1 → "唯一值"的 rank 恒为 1.0 → 100 分，与同池其他票的中性 50 形成断崖）。
        # 处理：仍照常写分位（保住 `data_available=True` 的"有真实数据"语义，
        # 守卫测试 test_rank_then_score_mixed_kline_lengths 依赖它），
        # 但样本数 < MIN_CROSS_SECTION_N 时把分位**置 0.5（无截面信息）**，
        # 既不虚报 100 分，也不把有数据的票伪装成缺失。
        if main_values:
            for s in stocks_data:
                mv = s.get('main_fund_accumulated')
                if mv is not None and abs(mv) > 0:
                    # 百分位 = 有多少股票 <= 该值 / 总数
                    rank = sum(1 for v in main_values if v <= mv) / len(main_values)
                    s['_capital_flow_percentile'] = (
                        rank if len(main_values) >= MIN_CROSS_SECTION_N else 0.5)

        # R-B（2026-09-18）：小市值因子横截面百分位——市值越小分越高。
        # 依据 study-vault F09 洞察（小市值 = A 股最稳健截面因子，现有 9 因子
        # 无规模维度）。权重 0 链路先行：OOS 面板（kline 构建）无市值数据，
        # 验证条件 = 市值历史快照积累 ≥60 交易日后跑 OOS，再由 calibrate_weights
        # 审批加权（与 valuation_fundamental / event_catalyst 同一启用契约）。
        mcap_values = [s.get('total_market_cap') for s in stocks_data
                       if s.get('total_market_cap')]
        if mcap_values:
            for s in stocks_data:
                mv = s.get('total_market_cap')
                if mv:
                    # 大市值秩（市值<=该值占比）取反 → 小市值百分位
                    big_rank = sum(1 for v in mcap_values if v <= mv) / len(mcap_values)
                    _r = 1.0 - big_rank
                    s['_size_percentile'] = (
                        _r if len(mcap_values) >= MIN_CROSS_SECTION_N else 0.5)

        # R-C（2026-09-18 对标 Barra Liquidity）：流动性因子横截面百分位——
        # 量比与换手率的均值百分位（高流动性=高换手=高分）。
        # 权重 0 链路先行（对标 Barra Liquidity 因子，当前缺失维度）。
        # 启用条件：OOS IC 确认 + calibrate 审批（与 size 同一契约）。
        liq_vals = []
        for s in stocks_data:
            vr = s.get('volume_ratio')
            to = s.get('turnover')
            # 2026-09-22 修复（契约 A）：原 `vr and vr > 0 and to is not None`
            # 无法拦 NaN —— float(nan) 会进入 liq_sorted，令 sorted 顺序未定义，
            # 从而污染**全池**的 _liquidity_percentile。改用有限性判定。
            if _is_finite_number(vr) and vr > 0 and _is_finite_number(to):
                liq_vals.append((s, float(vr) * float(to)))
        if liq_vals:
            liq_sorted = sorted(v for _, v in liq_vals)
            n = len(liq_sorted)
            for s, combined in liq_vals:
                rank = sum(1 for _, v in liq_vals if v <= combined) / n
                s['_liquidity_percentile'] = (
                    rank if n >= MIN_CROSS_SECTION_N else 0.5)

        # R-D（2026-09-18 对标 Barra Volatility）：波动率因子——20 日日收益率标准差
        # 横截面百分位取反（低波动=高分，Barra 低波动溢价）。
        # 由 kline 数据计算，rank_stocks 已有 kline_df 可算。
        for s in stocks_data:
            kline = s.get('kline_df')
            if kline is not None and isinstance(kline, pd.DataFrame) and len(kline) >= 20:
                try:
                    close = kline['close'].astype(float)
                    rets = close.pct_change().dropna()
                    if len(rets) >= 20:
                        vol_20d = float(rets.tail(20).std())
                        if vol_20d > 0:
                            s['_volatility_raw'] = vol_20d
                except Exception:
                    pass
        vol_raws = [(s, s['_volatility_raw']) for s in stocks_data
                    if '_volatility_raw' in s]
        if vol_raws:
            sorted_vols = sorted(v for _, v in vol_raws)
            n_v = len(sorted_vols)
            for s, v in vol_raws:
                rank = sum(1 for _, x in vol_raws if x <= v) / n_v
                s['_volatility_percentile'] = (
                    rank if n_v >= MIN_CROSS_SECTION_N else 0.5)  # 高波动 → 高百分位 → 低分

        # R-E（2026-09-19 方案G·OOS 实证）：缩量偏离因子——当日成交额相对自身常态的偏离。
        # 证据（2024-01~2026-09，299.9万行/647天/5225只，ret_hold1d，剔除接近涨停）：
        #   liq_dev IC +0.0654 / ICIR 0.535 / t +12.81，与规模代理（60日滚动中位数）
        #   横截面相关仅 -0.088 → 与小市值效应正交，是独立 alpha（见
        #   docs/因子扩容与权重论证_20260918.md 第二章）。
        # 方向：偏离越低（当日缩量/地量）→ 分越高（在 factor_library 取反）。
        # 注意与 _liquidity_percentile（量比×换手，高流动性高分）方向相反且口径不同：
        # 原始 liquidity 的 OOS 证据属于 log(amount) 口径，84% 是规模效应（相关 0.838），
        # 不能反向套用到 turnover 乘积口径 —— 故 liquidity 权重保持 0 不动，不加不反。
        liq_raws = []
        for s in stocks_data:
            kline = s.get('kline_df')
            if (kline is not None and isinstance(kline, pd.DataFrame)
                    and 'amount' in kline.columns and len(kline) >= 30):
                try:
                    amt = np.log1p(
                        pd.to_numeric(kline['amount'], errors='coerce').clip(lower=0).dropna())
                    if len(amt) >= 30:
                        # 与 OOS 面板同口径：60 日窗口含当日，min 30 日
                        level = float(amt.tail(60).median())
                        dev = float(amt.iloc[-1] - level)
                        if np.isfinite(dev):
                            s['_liq_dev_raw'] = dev
                            liq_raws.append((s, dev))
                except Exception:
                    pass
        if liq_raws:
            n_liq = len(liq_raws)
            for s, dev in liq_raws:
                rank = sum(1 for _, x in liq_raws if x <= dev) / n_liq
                s['_liq_dev_percentile'] = (
                    rank if n_liq >= MIN_CROSS_SECTION_N else 0.5)  # 高偏离（放量）→ 高百分位 → 低分

        # R-F（2026-09-19 方案G·OOS 实证）：波动收敛偏离因子——20 日波动率相对自身
        # 60 日常态的偏离。证据：vol_dev IC +0.0263 / ICIR 0.225 / t +5.37，
        # 偏离成分优于水平成分（vol_level ICIR 仅 0.126）。方向：偏离越低
        # （波动收敛）→ 分越高。
        vol_dev_raws = []
        for s in stocks_data:
            kline = s.get('kline_df')
            if (kline is not None and isinstance(kline, pd.DataFrame)
                    and 'close' in kline.columns and len(kline) >= 50):
                try:
                    close = pd.to_numeric(kline['close'], errors='coerce').dropna()
                    rets = close.pct_change()
                    vol_series = rets.rolling(20).std().dropna()
                    if len(vol_series) >= 30:
                        level = float(vol_series.tail(60).median())
                        dev = float(vol_series.iloc[-1] - level)
                        if np.isfinite(dev):
                            s['_vol_dev_raw'] = dev
                            vol_dev_raws.append((s, dev))
                except Exception:
                    pass
        if vol_dev_raws:
            n_vd = len(vol_dev_raws)
            for s, dev in vol_dev_raws:
                rank = sum(1 for _, x in vol_dev_raws if x <= dev) / n_vd
                s['_vol_dev_percentile'] = (
                    rank if n_vd >= MIN_CROSS_SECTION_N else 0.5)  # 高偏离（波动放大）→ 高百分位 → 低分

        # P2-K（2026-09-05 审查报告）：横截面因子标准化（实验开关）。
        # 批量预计算因子分 → 每个因子横截面 rank 0-100 → 写入 _factors_override，
        # score_stock 的 hook 会用其覆盖原始因子分。默认关闭（保持历史行为）；
        # 启用后必须重跑 --mode oos 与 calibrate_weights（口径变化）。
        if self.sell_config.get('standardize', False):
            self._apply_factor_standardization(stocks_data, mode)

        results = []
        for stock in stocks_data:
            # 风控前置检查
            risk_check = stock.get('risk_check', {})
            if isinstance(risk_check, dict) and not risk_check.get('passed', True):
                penalty = risk_check.get('score_penalty', 1.0)
                if penalty >= 0.8:
                    continue  # 严重风险，直接跳过

            # 2026-09-22 修复（缺陷排查 P2-5）：单票评分隔离。原实现无 try ——
            # 一只票的脏数据（异常形态的 K 线 / 第三方字段）会中断**当日全池**
            # 评分；而调用方补算环节（strategies/short_term.py）对同一函数是有
            # try 的，两处语义不一致。现统一为"单票失败只跳过该票并告警"。
            try:
                result = self.score_stock(stock, mode)
            except Exception as e:
                logger.warning(f"评分失败（跳过该票）: {stock.get('code')} "
                               f"{type(e).__name__}: {str(e)[:80]}")
                continue
            # 附带全字段源 dict 引用：下游补算（如 blocks/dragon_tiger 补全后重算）
            # 需要完整因子输入，瘦 result 缺 main_fund_accumulated/rps_20/macd_status 等
            result['_src'] = stock
            results.append(result)

        # 按评分降序
        results.sort(key=lambda x: x['score'], reverse=True)

        # 2026-09-23（交接单 D1 结构性解法）：把**当日候选池 top-N** 无条件外送
        # （含"无任何标的达标"的日子）—— 这是绩效漂移监控摆脱幸存者偏差的样本源。
        # 背景：漂移监控原先只统计 predictions 表中"有正式推荐"的交易日，弱市/
        # 门槛清零日不产生样本 → 监控在最需要它的行情里冻结（实测 09 月覆盖率仅 29%）。
        # 口径与既有完全对齐（同一 `score`、同一排序），且不改变任何返回值/行为：
        # diagnostics=None 时（如回测）零副作用。
        # 消费方：strategies/short_term.py 暴露 → scripts/eod_stock_picker.py 落库
        # → feedback/drift_sample.py 计算 T+1 → core/drift_monitor.py 读取。
        if diagnostics is not None:
            # 口径说明（2026-09-23）：记录**完整详评池**（`results`，即当日全部
            # 完成评分的候选，≤200 只），而不是仅 top-20 —— 理由：
            #   ① 与 feedback/data_collector 的 `factor_raw` 表同源同规模
            #      （都是 `_last_enriched` 的详评池）→ live 与历史自举口径一致；
            #   ② 日度均值样本量更大（约 160 只 vs 20 只）→ PSI/均值漂移更稳；
            #   ③ 池的构造与"是否产生推荐"完全无关（含未达标池）→ 消除幸存者偏差。
            diagnostics['top_pool'] = [
                {'code': r.get('code', ''), 'name': r.get('name', ''),
                 'score': round(float(r.get('score', 0.0)), 2),
                 'factor_scores': {
                     name: (float(detail.get('raw_score'))
                            if detail.get('data_available') is True and
                            _is_finite_number(detail.get('raw_score')) else None)
                     for name, detail in (r.get('breakdown') or {}).items()
                 }}
                for r in results[:200] if r.get('code')
            ]

        # 过滤最低分并限制数量
        qualified = [r for r in results if r['score'] >= min_score]

        # 可观测性（2026-09-07 评分审查）：全部被门槛过滤时，记录最高分与
        # 差距——否则"没有评分达标"无法区分"没有好票"与"门槛过高"
        if not qualified and results:
            top = results[0]
            logger.warning(
                f"min_score 过滤清零: 最高分 {top['score']:.1f}（{top.get('code')} "
                f"{top.get('name', '')}），距门槛 {min_score} 差 {min_score - top['score']:.1f} 分"
                f"（候选 {len(results)} 只）")
            # 2026-09-14：把"最高分标的"外送给调用方——简报在无推荐时展示它，
            # 用于区分"市场确实没有好票"与"门槛相对当前评分尺度偏高"。
            # diagnostics=None（默认）时不产生任何副作用，回测等调用方不受影响。
            if diagnostics is not None:
                _top_score = float(top.get('score', 0.0))
                diagnostics['top_unqualified'] = {
                    'code': top.get('code', ''),
                    'name': top.get('name', ''),
                    'score': round(_top_score, 2),
                    'min_score': round(float(min_score), 2),
                    'gap': round(float(min_score) - _top_score, 2),
                    'candidates': len(results),
                }

        # 防凑数：如果第3名与第1名分差超过20分，裁掉尾巴
        if len(qualified) >= 3:
            top_score = qualified[0]['score']
            # 从最后一名往前裁，直到差距合理
            while len(qualified) >= 2 and qualified[-1]['score'] < top_score - 20:
                qualified.pop()
        # 如果只剩1只且评分很好，也是合理结果（不硬凑到3只）

        return qualified[:top_n]

    def _apply_factor_standardization(self, stocks_data: List[Dict],
                                      mode: str) -> None:
        """P2-K：对当日候选池批量做横截面因子标准化（原地写入 stock dict）。

        流程：批量现算因子分（缓存到 _factor_scores，score_stock 直接复用，
        不重复计算）→ 逐因子横截面 rank 0-100 → 写入 _factors_override。
        样本 <5 的因子跳过（标准化无意义）；NaN/None 不参与、保持原中性逻辑。
        """
        from core.factor_standardizer import cross_sectional_standardize
        for s in stocks_data:
            try:
                s['_factor_scores'] = self.factor_lib.compute_all_factors(s, mode)
            except Exception as e:
                logger.warning(f"{s.get('code')} 标准化预计算失败（该股走原始分）: {str(e)[:60]}")
                s['_factor_scores'] = {}
        if not stocks_data:
            return
        # 2026-09-22 修复（缺陷排查 P2-4）：原实现只取首只票的因子键集 ——
        # 若 `stocks_data[0]` 的预计算恰好失败（上面 except 把 `_factor_scores`
        # 置为 {}），`factor_names` 会是空列表 → **全池静默不标准化**，
        # 日志只报 "0/0"，评分口径悄悄退回未标准化。
        # 改为取全池并集并保持稳定顺序。
        _seen = {}
        for s in stocks_data:
            for k in (s.get('_factor_scores') or {}):
                _seen.setdefault(k, None)
        factor_names = list(_seen.keys())
        if not factor_names:
            logger.warning("标准化：全池因子键集为空（预计算全部失败？）→ 本次跳过标准化")
            return
        # 修复（2026-09-06 审查）：risk 不是加权因子（penalty 路径独立处理），
        # 恒中性值进标准化只会制造虚假名次，排除
        factor_names = [f for f in factor_names if f != 'risk']
        n_std = 0
        _std_done = {}          # 因子名 → 本池是否真的执行了标准化
        for fname in factor_names:
            vals = {}
            for s in stocks_data:
                v = (s.get('_factor_scores') or {}).get(fname)
                if v is not None:
                    try:
                        fv = float(v)
                        if fv == fv:  # NaN 过滤
                            vals[str(s.get('code'))] = fv
                    except (TypeError, ValueError):
                        # 2026-09-18 审查 P2-7：因子值不可解析会静默减少参与标准化的
                        # 样本量（影响因子分位），留痕便于发现上游字段漂移。
                        logger.debug(f"因子 {fname} 值不可解析，已跳过: {v!r}")
            if len(vals) < 5:
                _std_done[fname] = False
                continue
            std = cross_sectional_standardize(vals, method='rank')
            for s in stocks_data:
                code = str(s.get('code'))
                if std.get(code) is not None:
                    s.setdefault('_factors_override', {})[fname] = std[code]
            _std_done[fname] = True
            n_std += 1
        # 2026-09-22 修复（第二轮回归 P1-2 · 契约 E）：`_factors_override` 是**逐
        # 因子稀疏写入**的 —— 样本 <5 / 值不可解析的因子不会出现在某些票的
        # override 里。而 `score_stock` 的覆盖逻辑是"override 里有这个键才用"，
        # 缺键 → 静默回落**原始分**。实测（standardize=true，2 票池）：A 票
        # rps_score=82.6、B 票 rps=None 造原始分 50，标准化后 82.6 覆盖、50 落空
        # → **同一因子在相邻分位上出现 82.6 与 50 的断崖**，横截面可比性被破坏
        # （标准化本应为 100 vs 0）。
        # 处理：对"本池确实执行了标准化"的因子，把未拿到标准化值的票显式补成
        # 中性 50，确保 override 对该因子是全集覆盖。
        n_padded = 0
        for s in stocks_data:
            ov = s.setdefault('_factors_override', {})
            for fname in factor_names:
                if fname in ov or not _std_done.get(fname):
                    continue
                ov[fname] = 50.0
                n_padded += 1
        if n_padded:
            logger.info(
                f"标准化补齐: {n_padded} 个 (票,因子) 组合未参与标准化（样本<5 或值不可解析）"
                f"→ 显式置中性 50，避免与已标准化票产生断崖")
        logger.info(f"横截面因子标准化启用: {n_std}/{len(factor_names)} 个因子 "
                    f"已按候选池 rank 0-100 重排（standardize=true）")
