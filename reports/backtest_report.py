"""
回测报告生成器

输出格式参考：
  Sequoia-X feishu.py 卡片设计
  原提示词风格的简洁Markdown
"""

import logging
from datetime import datetime
from typing import Dict, List

from core.backtest_engine import BacktestResult

logger = logging.getLogger(__name__)


def generate_backtest_report(result: BacktestResult) -> str:
    """
    生成回测报告（Markdown格式）
    """
    lines = []
    lines.append(f"# 回测报告：{result.strategy_name}")
    lines.append(f"**区间**: {result.period[0]} ~ {result.period[1]}")
    lines.append(f"**生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    # === 数据来源说明（明确告知回测局限） ===
    if getattr(result, 'mode', '') == 'kfactor':
        lines.append("## 📋 模式说明：K 线因子回测")
        lines.append("")
        lines.append("- 基于 `data/cache/kline_cache.db` 中各股的日 K 线，**逐日重算技术类因子**（momentum / technical / volume_price）")
        lines.append("- 资金流 / 题材 / 龙虎榜 / 北向 / 基本面因子在 K 线维度下**没有数据**，无法校验")
        lines.append("- 输出每个因子的 IC（Spearman rank 相关系数）+ 胜率分桶 + verdict 解读")
        lines.append("- 适用于因子筛选验证，不替代策略级回测")
        lines.append("")
    else:
        lines.append("## ℹ️ 回测说明")
        lines.append("")
        lines.append("- **数据限制**：历史快照使用完整日 K 线和当前股票列表；不能代表 14:50 可得信息，且存在历史股票池偏差。")
        lines.append("- **资金流 / 龙虎榜 / 北向因子** 在回测期间没有真实历史数据，这些因子恒定为中性分")
        # 2026-09-18 修正：hot_theme 自 658 天热点回填后有真实历史数据（消融可证其驱动选股），
        # 旧文案"题材恒定中性分"已失实
        lines.append("- **题材热度(hot_theme)** 由 658 天热点历史回填提供，在回测中有真实方差")
        lines.append("- **动量(momentum) / 技术(technical) / 量价(volume_price)** 从历史 K 线重算，在回测中有真实方差")
        # 2026-09-18 修正：P0-D 台账模式重写后，组合模拟按策略卖出规则持仓
        # （止盈/止损/T+3 时间止损，严格 T+1），旧文案"T+1 收盘卖出"已失实
        lines.append("- **仓位模拟**：T+1 开盘买入（open_t1），按策略卖出规则持仓"
                     "（配置项：止盈 / 止损 / T+N 时间止损，2026-12-07 起支持不设止盈与 ATR 自适应止损），"
                     "逐日 mark-to-market 含空仓日，PortfolioOptimizer 分配比例执行")
        lines.append("- **成本口径**：分层滑点（按单笔委托金额分档，最低档万十）+ 佣金万三 + 印花税 0.05%（仅卖出）+ 过户费 0.001%（双向）")
        lines.append("- **胜率和平均 T+1 收益**采用次日开盘买入、同日收盘卖出的代理口径，不符合普通 A 股 T+1，不代表可执行交易；总收益/夏普/回撤来自另一套组合模拟，不能混同。")
        lines.append("")

    if result.total_trades == 0:
        lines.append("⚠️ 回测区间内无交易记录")
        lines.append("可能原因：")
        lines.append("- 策略条件过于严格")
        lines.append("- 筛选条件过滤了所有股票")
        lines.append("- 回测区间市场环境不适合")
        return "\n".join(lines)

    lines.append("---")
    lines.append("## 📊 基本统计")
    lines.append("")
    # 交易频率换算：帮助理解 399 次是全年累计，不是每周几百次
    freq_note = ""
    if result.total_trading_days and result.total_trades > 0:
        per_day = result.total_trades / result.total_trading_days
        freq_note = f"（区间 {result.total_trading_days} 个交易日，日均 {per_day:.2f} 笔，周均约 {per_day * 5:.1f} 笔）"
    stats = [
        (f"总交易次数{freq_note}", f"{result.total_trades} 次"),
        ("胜率", f"{result.win_rate:.1f}%"),
        ("平均收益(T+1)", f"{result.avg_return_t1:+.2f}%"),
        ("平均收益(T+5)", f"{result.avg_return_t5:+.2f}%"),
        ("最大单笔盈利", f"{result.max_win_t1:+.2f}%"),
        ("最大单笔亏损", f"{result.max_loss_t1:+.2f}%"),
        ("最大回撤", f"{result.max_drawdown:.2f}%"),
        ("夏普比率", f"{result.sharpe_ratio:.2f}"),
    ]
    for label, value in stats:
        lines.append(f"- **{label}**: {value}")

    lines.append("")
    lines.append("### 收益对比")
    # 2026-12-08 审查（HIGH）：benchmark_return 取不到时曾退化为 0.0，报告直接渲染
    # 「沪深300 +0.00% / 超额 +X%」，看上去像跑赢了指数的真实结论。改为只说不可用。
    _bench = getattr(result, 'benchmark_available', True) and result.benchmark_return is not None
    if _bench:
        lines.append(f"- **沪深300**: {result.benchmark_return:+.2f}%")
    else:
        lines.append("- **沪深300**: 基准数据不可用（区间内无对应指数 K 线）")
    lines.append(f"- **策略收益**: {result.strategy_return:+.2f}%")
    if _bench and result.excess_return is not None:
        lines.append(f"- **超额收益（基准为毛收益未扣成本，超额偏保守）**: "
                     f"{result.excess_return:+.2f}%")
    else:
        lines.append("- **超额收益**: 无基准参照，不计算")
    lines.append("")

    # 权益曲线（文本块状图）
    if result.equity_curve and len(result.equity_curve) > 1:
        lines.append("---")
        lines.append("## 📈 权益曲线")
        lines.append("")
        equity_chart = _render_equity_chart(result.equity_curve)
        lines.append(equity_chart)
        lines.append("")

    # 因子归因分析
    if result.factor_performance:
        lines.append("---")
        lines.append("## 🔬 因子分析（含 IC 信息系数）")
        lines.append("")
        lines.append("**赢单** = return_t1 ≥ 0；**输单** = return_t1 < 0；**IC** = Spearman(rank(raw_score), rank(return_t1))")
        lines.append("")
        lines.append("| 因子 | 赢单平均分 | 输单平均分 | 分差 | IC | 样本 | 判定 |")
        lines.append("|------|-----------|-----------|------|------|------|------|")
        sorted_factors = sorted(
            result.factor_performance.items(),
            key=lambda x: (abs(x[1].get('ic') or 0), abs(x[1].get('spread', 0))),
            reverse=True
        )
        for factor, perf in sorted_factors:
            ic_str = f"{perf.get('ic', 0):+.4f}" if perf.get('ic') is not None else "—"
            n = perf.get('n_samples', 0)
            verdict = perf.get('verdict', '—')
            lines.append(f"| {factor} | {perf.get('win_avg', 0):.1f} | "
                        f"{perf.get('lose_avg', 0):.1f} | "
                        f"{perf.get('spread', 0):+.1f} | "
                        f"{ic_str} | {n} | {verdict} |")

    # 月度表现
    if result.monthly_returns:
        lines.append("")
        lines.append("---")
        lines.append("## 📅 月度表现（仓位模拟）")
        lines.append("")
        lines.append("| 月份 | 收益 | 交易次数 |")
        lines.append("|------|------|---------|")
        for m in result.monthly_returns:
            lines.append(f"| {m['month']} | {m['est_return']:+.2f}% | {m['trades']} |")

    # 交易明细（前10条，仓位模拟版本）
    if result.trade_details:
        lines.append("")
        lines.append("---")
        lines.append("## 📋 交易明细（前10条，含仓位）")
        lines.append("")
        lines.append("| 日期 | 代码 | 名称 | 评分 | 仓位 | 买入价 | 卖出价 | 盈亏% |")
        lines.append("|------|------|------|------|------|--------|--------|-------|")
        for td in result.trade_details[:10]:
            ret = td.get('return_pct', 0)
            mark = "✅" if ret and ret > 0 else "❌"
            alloc = f"{td.get('allocation_pct', 0):.0f}%"
            lines.append(f"| {td['date']} | {td['code']} | {td.get('name','')} | "
                        f"{td.get('score', 0):.0f} | {alloc} | "
                        f"{td.get('buy_price', 0):.2f} | "
                        f"{td.get('sell_price', 0):.2f} | "
                        f"{mark} {ret:+.2f}% |")

    # 优化建议
    lines.append("")
    lines.append("---")
    lines.append("## 💡 建议优化方向")
    lines.append("")
    lines.append("- 以上逐笔胜率是不可执行的历史代理口径，不能据此调整权重或判断策略有效性。")

    lines.append("- 组合指标来自另一套模拟；应先用尾盘入场和统一成交账本验证，再评估风险与收益。")

    return "\n".join(lines)


def _render_equity_chart(values: List[float], width: int = 40) -> str:
    """
    用 unicode 块状图渲染权益曲线
    ▁▂▃▄▅▆▇█ 8级亮度
    """
    if not values:
        return "(无数据)"
    bars = ['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█']

    # 取均匀间隔的点
    step = max(1, len(values) // width)
    sampled = values[::step][:width]
    if len(sampled) < 2:
        return f"最终权益: ¥{values[-1]:.0f}"

    min_v = min(sampled)
    max_v = max(sampled)
    if max_v == min_v:
        chart_line = bars[4] * len(sampled)
    else:
        normalized = [(v - min_v) / (max_v - min_v) for v in sampled]
        chart_line = ''.join(bars[min(int(n * 7), 7)] for n in normalized)

    return (f"```\n{chart_line}\n"
            f"¥{min_v:.0f} ~ ¥{max_v:.0f} (最终: ¥{values[-1]:.0f})\n```")


def generate_daily_report(recommendations: List[Dict], mode: str = 'short') -> str:
    """生成每日选股推荐报告"""
    from datetime import date

    today = date.today()
    lines = []

    if mode == 'short':
        lines.append("┌─────────────────────────────────────────────┐")
        lines.append(f"│ 今日尾盘策略推荐（{today}）               │")
        lines.append("└─────────────────────────────────────────────┘")
        lines.append("")
    else:
        lines.append("┌─────────────────────────────────────────────┐")
        lines.append(f"│ 长线持仓建议（{today} 月度更新）           │")
        lines.append("└─────────────────────────────────────────────┘")
        lines.append("")

    if not recommendations:
        lines.append("今日尾盘策略跳过")
        lines.append("原因：当前没有评分合格的标的")
        return "\n".join(lines)

    if mode == 'short' and recommendations[0].get('quote_cutoff'):
        lines.append(f"行情截止（北京时间）：{recommendations[0]['quote_cutoff']}")
        lines.append(f"股票池范围：{recommendations[0].get('universe_description', '未记录')}")
        lines.append("")

    if mode == 'short':
        for notice in (recommendations[0].get('model_notices') or []):
            lines.append(f"  ⚠️ 模型风险提示：{notice}")
        if recommendations[0].get('model_notices'):
            lines.append("")

    # 门槛过滤零推荐：策略返回的是"元信息条目"（无 code，携带最高分标的），
    # 单独在此渲染，避免落入下方按 code 的逐条渲染产生 N/A 行（2026-09-14）
    if recommendations[0].get('no_qualified'):
        lines.append("  🚫 今日无评分达标标的（min_score 质量门槛过滤）")
        _top = recommendations[0].get('top_candidate') or {}
        if _top:
            lines.append(f"  📌 最高分标的（未达门槛，仅供观察）: "
                         f"{_top.get('code', '')} {_top.get('name', '')} "
                         f"⭐ {_top.get('score', 0):.2f}/100")
            lines.append(f"     距门槛 {recommendations[0].get('min_score', 0):.0f} 差 "
                         f"{_top.get('gap', 0):.2f} 分")
        lines.append("")
        return "\n".join(lines)

    # 市场环境诊断（跳过交易但仍有信息的场景）
    skip_reason = recommendations[0].get('skip_reason', '')
    market_assessment = recommendations[0].get('market_assessment', {})
    if skip_reason:
        lines.append(f"  ⚠️ {skip_reason}")
        lines.append("")
        if market_assessment:
            d = market_assessment.get('details', {})
            lines.append(f"  市场环境综合评分: {market_assessment.get('total', 0)}/100 "
                         f"({market_assessment.get('level', '')})")
            lines.append(f"  涨跌比: {d.get('advancing', 0)}/{d.get('declining', 0)} "
                         f"涨停{d.get('limit_ups', 0)}跌停{d.get('limit_downs', 0)} "
                         f"中位数涨幅{d.get('median_chg', 0):+.2f}%")
            lines.append(f"  强势股: {d.get('hot_count', 0)}只 "
                         f"北向: {d.get('north_total', 0):+.0f}亿")
        lines.append("")
        return "\n".join(lines)

    # 影子推荐过滤（2026-09-20 审查 P1-2）：shadow 条目是"照常评分但不下发"的
    # 观察样本，绝不能以正常推荐样式（评分/仓位）进入日报（daily_report 委托本函数，
    # 该文件随简报一起供人工/自动化阅读）——否则用户照报告买入的交易不会进绩效
    # 统计（DB 层不写 mode='short'，口径分裂）。单独渲染"影子观察"区块并提前返回。
    shadow_recs = [r for r in recommendations if r.get('shadow') and r.get('code')]
    if shadow_recs:
        _sr = (shadow_recs[0].get('shadow_reason')
               or shadow_recs[0].get('skip_reason') or '极端市况')
        lines.append("  🌑 影子观察（极端市况，本次未下发推荐）")
        lines.append(f"  原因：{_sr}")
        for r in shadow_recs:
            lines.append(f"  • {r.get('code', '')} {r.get('name', '')} "
                         f"⭐ {r.get('score', 0):.1f}")
        lines.append("  （已以 mode=shadow 落库观察，不构成操作建议）")
        lines.append("")
        return "\n".join(lines)

    # 数据源状态诊断
    # 2026-09-22 修复（缺陷排查 P2-19 · 契约 A）：`get(k, {})` 的默认值只在
    # 键缺失时生效 —— 值为 null 时返回 None，随后 `.items()` 抛 AttributeError
    # （本函数无 try，且它是 daily_report.save_report → eod 的落盘路径，
    # 故障表现为"简报已生成、日报缺失"的半失败）。改用 `or {}`。
    source_status = recommendations[0].get('data_source_status') or {}
    failed_sources = {k: v for k, v in source_status.items()
                      if isinstance(v, dict) and not v.get('available', True)}
    if failed_sources:
        lines.append("  ⚠️ 数据源状态：")
        for source_name, status in failed_sources.items():
            label = status.get('label', source_name)
            err = status.get('last_error', '')
            err_str = f" ({err})" if err else ""
            lines.append(f"    - {label}: 接口不可用{err_str}")
        lines.append("  ⚠️ 缺失数据源的因子已自动降权。")
        lines.append("")

    # 市场级数据
    market_data = recommendations[0].get('market_data') or {}
    north = market_data.get('north_flow')
    if north and north.get('available'):
        direction = "净流入" if north['total'] > 0 else "净流出"
        lines.append(f"  🌐 北向资金：{direction} {north['total']}亿元"
                     f"（沪股通{north['hgt']:+.2f}亿 / 深股通{north['sgt']:+.2f}亿）"
                     f" [{north.get('time','')}]")
    elif north and not north.get('available'):
        lines.append(f"  🌐 北向资金：数据源暂不可用 ({north.get('error','未知')})")
    lines.append("")

    # 2026-12-08 审查（LOW 数字不符）：原「共推荐 N 只」用 len(recommendations)，
    # 但循环内无 code 的元信息条目会被跳过，实际渲染条数更少。改按渲染计数。
    rendered = 0
    for i, rec in enumerate(recommendations, 1):
        if not rec.get('code'):
            continue
        rendered += 1
        code = rec.get('code', 'N/A')
        name = rec.get('name', 'N/A')
        price = rec.get('price', 0)
        score = rec.get('score', 0)
        rating_cn = rec.get('rating_cn', 'N/A')
        decision = rec.get('decision', '')
        target_price = rec.get('target_price', 0)
        stop_price = rec.get('stop_price', 0)
        reasoning = rec.get('reasoning', '')
        allocation = rec.get('allocation_pct', 0)  # Phase 3: 组合优化

        lines.append(f"  {'─' * 50}")
        alloc_str = f" 建议仓位: {allocation:.0f}%" if allocation else ""
        lines.append(f"  {i}. **{code} {name}** ￥{price:.2f}{alloc_str}")
        lines.append(f"     评分：{score}/100 | 评级：{rating_cn}")
        lines.append(f"     决策：{decision}")
        # 2026-12-07：take_profit=0（不设止盈）时 target_price 为 0，不再渲染成 ￥0.00
        if target_price and float(target_price) > 0:
            lines.append(f"     目标价：￥{float(target_price):.2f}（不设止盈，按纪律持有）"
                         f"  止损价：￥{float(stop_price or 0):.2f}")
        else:
            lines.append(f"     不设固定止盈（让盈利跑）  止损价：￥{float(stop_price or 0):.2f}")

        # 因子得分
        breakdown = rec.get('breakdown', {})
        if breakdown:
            # 2026-12-08 审查（MED 崩溃）：breakdown 的 value 不保证是 dict
            # （历史缓存/外部写入可能是 float），原写法 .get 直接 AttributeError，
            # 而本函数是 daily_report.save_report → eod 的落盘路径且无 try 包裹。
            top_factors = sorted(
                breakdown.items(),
                key=lambda x: (x[1].get('weighted', 0)
                               if isinstance(x[1], dict) else 0),
                reverse=True
            )
            desc_parts = []
            for factor, data in top_factors:
                raw = data.get('raw_score', 0) if isinstance(data, dict) else 0
                desc_parts.append(f"{factor} {raw:.0f}")
            lines.append(f"     关键因子：{' | '.join(desc_parts)}")

        # 选股理由
        if reasoning:
            lines.append(f"     分析：{reasoning}")

        # 板块归属
        blocks = rec.get('blocks', {})
        if blocks and blocks.get('concept_tags'):
            tags = blocks['concept_tags'][:5]
            lines.append(f"     概念板块：{'、'.join(tags)}")

        lines.append("")

    lines.append(f"  {'─' * 45}")
    lines.append(f"  共推荐 {rendered} 只标的")
    if mode == 'short':
        lines.append("  📌 短线：目标下一交易日按纪律卖出；停牌或无法成交时记录未成交并继续管理持仓。")
    if mode == 'long':
        lines.append("  📌 长线：3-6个月持股周期，按月跟踪北向+季报")

    return "\n".join(lines)
