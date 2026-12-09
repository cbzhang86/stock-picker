"""
长线持股策略

核心逻辑：
  月度选股，持股周期3-6个月
  侧重基本面+北向长期资金+估值+中期动量

  权重分配：
    基本面(30%) + 北向资金(20%) + 中期动量(15%)
    + 估值(15%) + 风险(10%) + 机构持仓(10%)

  持股周期建议：
    3-6个月，跟随北向资金+业绩释放节奏
"""

import logging
from typing import Dict, List

import pandas as pd

from strategies.base import BaseStrategy
from core.data_engine import DataEngine
from core.scoring_model import ScoringModel
from core.risk_filter import RiskFilter
from core.portfolio_optimizer import PortfolioOptimizer
from core import exit_rules

logger = logging.getLogger(__name__)


class LongTermStrategy(BaseStrategy):
    """长线持股策略"""

    def __init__(self, config: dict = None):
        super().__init__(config)
        config = config or {}
        self.data_engine = DataEngine()
        # 修复：从 config.yml 的 weights 键加载
        weights_cfg = config.get('weights', config.get('weights_model'))
        self.scoring_model = ScoringModel(
            weights=weights_cfg if weights_cfg else None,
            sell_config=config.get('sell', {})
        )
        # 从嵌套的 buy 段读取参数
        # （2026-09-06 审查清理：删除未使用的 sell_cfg/hold_cfg 局部变量）
        buy_cfg = config.get('buy', {})
        self.risk_filter = RiskFilter(config=buy_cfg)
        self.top_n = buy_cfg.get('max_candidates', 5)
        self.min_score = buy_cfg.get('min_score', 65)
        self.hold_cfg = config.get('hold_period', {})
        self.min_months = self.hold_cfg.get('min_months', 3)
        self.max_months = self.hold_cfg.get('max_months', 6)

    def run(self, market_data: Dict = None) -> List[Dict]:
        """运行长线策略"""
        logger.info("=" * 50)
        logger.info("长线持股策略运行中...")

        # 回测模式标志
        is_backtest = market_data and market_data.get('backtest_mode', False)
        backtest_date = market_data.get('backtest_date') if is_backtest else None
        self._backtest_mode = is_backtest

        if market_data and 'quotes_df' in market_data:
            quotes_df = market_data['quotes_df']
        else:
            quotes_df = self.data_engine.get_all_quotes()

        if quotes_df is None or quotes_df.empty:
            logger.warning("无可用的行情数据")
            return []

        # 预过滤（长线更严格）
        candidates = self._prefilter_long(quotes_df)
        logger.info(f"预过滤后 {len(candidates)} 只进入详评")

        if not candidates:
            return []

        enriched = self._enrich_data(candidates)
        recommendations = self.scoring_model.rank_stocks(
            enriched, mode='long',
            top_n=self.top_n, min_score=self.min_score
        )

        if recommendations:
            logger.info(f"推荐 {len(recommendations)} 只长线标的")
            # 组合优化：评分加权仓位分配
            recommendations = PortfolioOptimizer.allocate(recommendations)

        # 暴露详评数据供因子采集
        self._last_enriched = enriched

        return recommendations

    def _prefilter_long(self, quotes_df: pd.DataFrame) -> list:
        """长线初筛（比短线更严格）"""
        candidates = []

        for _, row in quotes_df.iterrows():
            stock = {
                'code': str(row['code']).zfill(6),
                'name': row.get('name', ''),
                'price': row.get('price', 0),
                'pct_chg': row.get('pct_chg', 0),
                'amount': row.get('amount', 0),
                'turnover': row.get('turnover', 0),
                'volume_ratio': row.get('volume_ratio', 1),
                'pe': row.get('pe', None),
                'pb': row.get('pb', None),
                'total_market_cap': row.get('total_market_cap', 0),
                'circulating_market_cap': row.get('circulating_market_cap', 0),
                'name_raw': row.get('name', ''),
            }

            risk_result = self.risk_filter.check_stock(stock, data_engine=self.data_engine)
            stock['risk_check'] = risk_result

            # 2026-12-08 审查（MED 死条件）：risk_filter.check_stock 的 passed 判据是
            # 「无淘汰原因 或 扣分 < 0.8」，score_penalty < 0.5 是它的子集、永不生效。
            if risk_result['passed']:
                # 长线：排除极小市值股票（<20亿；data_engine 已将腾讯亿元转元，按元比较）
                # 2026-12-08 审查（HIGH 静默丢弃）：total_market_cap 缺失时是 None，
                # 旧写法 or 0 把「不知道」当成「0 亿」，整只票被无声过滤掉 —— 新浪
                # 备用源接管的那几批恰好没有市值字段。缺失按未知放行，由 size 因子让渡。
                mcap_yuan = stock.get('total_market_cap')
                if isinstance(mcap_yuan, (int, float)) and mcap_yuan > 0 and mcap_yuan < 20 * 1e8:
                    continue
                candidates.append(stock)

        return candidates

    def _enrich_data(self, candidates: list) -> list:
        """获取长线所需详细数据（基本面+北向+中期RPS+财务快照）"""
        enriched = []
        total = min(len(candidates), 50)
        is_backtest = getattr(self, '_backtest_mode', False)

        for i, stock in enumerate(candidates[:50]):
            code = stock['code']

            # 北向资金（2024-08 起停公开，不再调用以节省 AShareHub 配额）
            stock['north_flow_accumulated'] = None

            # K线
            try:
                kline = self.data_engine.get_kline(code)
                if kline is not None and not kline.empty:
                    close = kline['close']
                    # 120日RPS（中期动量）
                    # 2026-12-08 审查（HIGH 伪造分数）：历史不足 120 根时旧写法写死
                    # rps_20=50，等于给所有次新股发一个「中位动量」的假分数，还会被
                    # 下面的横截面排名当成真实观测。改为 None —— scoring_model 的
                    # _peri_map 会把 momentum 判中性、权重让渡给活跃因子。
                    if len(close) >= 120:
                        rps_120 = (close.iloc[-1] / close.iloc[-120] - 1) * 100
                        stock['rps_20'] = rps_120
                    else:
                        stock['rps_20'] = None

                    macd = self.scoring_model.factor_lib.calc_macd_status(close)
                    stock['macd_status'] = macd

                    # 存储K线供 TechnicalScorer 使用
                    stock['kline_df'] = kline
                else:
                    stock['macd_status'] = {'score': 50, 'status': 'unknown'}
                    stock['rps_20'] = None
            except Exception:
                stock['macd_status'] = {'score': 50, 'status': 'unknown'}
                stock['rps_20'] = None

            # 基本面财务快照（回测模式下跳过实时API）
            if not is_backtest:
                try:
                    fin = self.data_engine.get_financial_snapshot(code)
                    if fin:
                        stock['roe'] = fin.get('roe')
                        stock['eps'] = fin.get('eps')
                        # profit/income 供报告引用，不直接参与评分
                        stock['profit'] = fin.get('profit')
                        stock['income'] = fin.get('income')
                        stock['fin_report_date'] = fin.get('report_date', '')
                except Exception as e:
                    logger.warning(f"{code} 财务快照获取失败: {e}")

            # 去掉内联 PE/PB 硬编码评分 — 已移至 FactorLibrary 统一计算
            # compute_all_factors(mode='long') 自动调用 calc_fundamental_score / calc_valuation_score

            enriched.append(stock)

        # 横截面RPS计算（长线用120日涨幅排名）
        # 修复（2026-09-05 审查 P3-3）：O(N²) 双重循环 → dict 一次映射 O(N)
        # 只对**真的有 120 日涨幅**的票做横截面排名（2026-12-08 审查）：
        # 旧写法用 s.get('rps_20', 50) 把缺失填成 50，既污染排名基准，又让
        # 缺数据的票拿到一个看似正常的名次。
        all_returns = {s['code']: s.get('rps_20') for s in enriched
                       if isinstance(s.get('rps_20'), (int, float))}
        if all_returns:
            rps_map = dict(zip(
                all_returns.keys(),
                pd.Series(list(all_returns.values())).rank(pct=True) * 100))
            for s in enriched:
                v = rps_map.get(s['code'])
                if v is not None:
                    s['rps_20'] = float(v)

        # 附加数据源状态
        try:
            source_status = self.data_engine.get_data_source_summary()
            for rec in enriched:
                rec['data_source_status'] = source_status
        except Exception as e:
            logger.warning(f"数据源状态附加失败（忽略）: {str(e)[:60]}")

        if total > 0:
            logger.info(f"详评完成: {len(enriched)} 只")
        return enriched

    # 2026-12-08 全仓走查：本函数当前无生产调用点（用户 m26365 决定保留并标注，勿删）。
    def get_hold_advice(self, stock_code: str) -> Dict:
        """查询某只股票的持股建议"""
        # 升级②：持有期与建议文案取自唯一来源 core.exit_rules（数值/文案不变）
        hold_months, advice = exit_rules.hold_advice(self.min_months, self.max_months)
        return {
            'code': stock_code,
            'suggested_hold_months': hold_months,
            'advice': advice
        }

    def get_required_fields(self) -> list:
        return ['code', 'name', 'price', 'pe', 'pb', 'amount']

    def describe(self) -> str:
        # 修复（2026-09-06 审查）：原为硬编码权重字符串，与实际生效权重
        # （v1.json）易脱节。改为与 short_term.describe() 一致，动态读取
        try:
            w = self.scoring_model.get_weights('long')
            parts = [f"{name}({pct*100:.0f}%)" for name, pct in
                     sorted(w.items(), key=lambda kv: -kv[1]) if pct > 0]
            weights_str = '+'.join(parts) if parts else '未配置'
        except Exception:
            weights_str = '动态读取失败'
        hold_range = exit_rules.hold_range(self.min_months, self.max_months)
        return (f"长线持股策略: 月度选股，持有{hold_range}个月。"
                f"权重: {weights_str}")
