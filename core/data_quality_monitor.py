# -*- coding: utf-8 -*-
"""数据质量监控（2026-09-06 第一梯队 T5）

对当日全市场行情快照做自动化巡检，拦截"脏数据悄悄进库"：
  - 重复代码（同 code 多行 → 拼接/去重逻辑出错）
  - 价格/成交额非正值
  - 涨跌幅绝对越界（>31% / <-31%，超过 30cm 板上限即不可能）
  - 关键列缺失率（close / pct_chg / amount 的 NaN 占比）
  - 零成交（疑似停牌）占比异常

输出结构化结果 dict（level/issues/stats），供简报追加展示与日志告警。
只读巡检，不修改任何数据。
"""
from __future__ import annotations

import logging
import math

import pandas as pd

logger = logging.getLogger(__name__)


class DataQualityMonitor:
    """全市场行情快照质量巡检器（每次运行只读，无状态）。"""

    # 关键列与允许的缺失率上限（超过即告警）
    # 2026-12-08 审查（MED 死常量）：原值是 ('close', 'pct_chg', 'amount')，全仓
    # 没有任何地方引用它；而 get_all_quotes 的价格列名其实是 price，'close' 只
    # 出现在 K 线帧里。改成别名形式，让 check_quotes 真正按它校验。
    REQUIRED_COLS = ('price', 'pct_chg', 'amount')
    REQUIRED_COL_ALIASES = {'price': ('price', 'close')}
    MAX_MISSING_RATE = 0.05
    # 涨跌幅绝对越界线（30cm 板上限 30% + 容差 1%）
    PCT_ABS_LIMIT = 31.0

    @staticmethod
    def decision_window_reason(now):
        from core.ashare_session import continuous_session_end
        if continuous_session_end(now) is None:
            return '不在沪深股票连续竞价时间'
        return None

    # 2026-12-08 方案2：交付复检以快照采集时刻为基准。默认 now 保持旧行为。
    @staticmethod
    def _snapshot_baseline(quotes_df, now, as_of=None, max_pipeline_seconds=0):
        """Resolve the as-of baseline for a quote snapshot.

        Returns (baseline, reason). When as_of is omitted the wall-clock now is
        used, preserving all historical callers. When supplied, the age of the
        snapshot is measured against that moment instead, subject to a hard
        pipeline guard so a stale snapshot cannot be laundered indefinitely.
        """
        wall = pd.Timestamp(now)
        if pd.isna(wall) or wall.tzinfo is not None:
            return None, '复检时刻不可验证'
        if as_of is None:
            baseline = wall
        else:
            try:
                baseline = pd.Timestamp(as_of)
            except (ValueError, TypeError, pd.errors.OutOfBoundsDatetime):
                return None, '行情快照基准时刻不可验证'
            if pd.isna(baseline) or baseline.tzinfo is not None:
                return None, '行情快照基准时刻不可验证'
            if baseline > wall:
                return None, '行情快照基准时刻晚于复检时刻'
            try:
                limit = float(max_pipeline_seconds)
            except (TypeError, ValueError):
                limit = 0.0
            if limit > 0 and (wall - baseline).total_seconds() > limit:
                return None, f'行情快照采集至复检耗时超过护栏：{(wall - baseline).total_seconds():.0f}s>{limit:.0f}s'
        return baseline, None

    @staticmethod
    def recommendation_freshness_reason(recommendations, now, max_age_seconds=120, *, require_quote_evidence=False):
        """Validate the original quote cutoff immediately before consuming a signal.

        2026-12-08: if a recommendation carries `quote_as_of`, freshness is
        measured against that snapshot baseline (with the pipeline guard), so a
        long enrichment pipeline no longer makes every row look stale. Records
        without the field keep the original wall-clock semantics.
        """
        reason = DataQualityMonitor.decision_window_reason(now)
        if reason:
            return reason
        for rec in recommendations:
            if not rec.get('code'):
                continue
            baseline, reason = DataQualityMonitor._snapshot_baseline(
                None, now, rec.get('quote_as_of'), rec.get('quote_pipeline_max_seconds', 0))
            if reason:
                return reason
            cutoff = pd.to_datetime(rec.get('quote_cutoff'), format='%Y%m%d%H%M%S', errors='coerce')
            if pd.isna(cutoff):
                return '推荐缺少可验证的行情截止时间'
            age = (baseline - cutoff).total_seconds()
            if not 0 <= age <= max_age_seconds or cutoff.date() != baseline.date():
                return '推荐使用的行情已经过期'
            if require_quote_evidence:
                source = pd.to_datetime(rec.get('quote_source_time'), format='%Y%m%d%H%M%S', errors='coerce')
                received = pd.to_datetime(rec.get('quote_received_at'), errors='coerce')
                if (pd.isna(source) or pd.isna(received) or source.tzinfo is not None or received.tzinfo is not None or
                        not cutoff <= source <= received <= baseline):
                    return '推荐缺少有效的单股行情源时间或接收时间'
            if rec.get('universe_observed_at') is not None:
                observed = pd.to_datetime(rec['universe_observed_at'], errors='coerce')
                if pd.isna(observed) or observed.tzinfo is not None:
                    return '推荐股票池采集时间不可验证'
                universe_age = (baseline - observed).total_seconds()
                if observed.date() != baseline.date() or not 0 <= universe_age <= 1800:
                    return '推荐使用的股票池快照已经过期'
        return None

    @staticmethod
    def recommendation_kline_reason(recommendations, required_date, decision_time):
        if required_date is None:
            return '无法确定最近完整交易日'
        from datetime import timedelta
        from core.trading_calendar import cached_trading_days_readonly
        sessions = cached_trading_days_readonly(required_date - timedelta(days=90), required_date)
        if sessions is None or len(sessions) < 20 or sessions[-1] != required_date:
            return '无法核验最近20个交易日的日线覆盖'
        expected = sessions[-20:]
        for rec in recommendations:
            source = rec.get('_src') or {}
            bars = source.get('kline_df') if isinstance(source, dict) else None
            if not isinstance(bars, pd.DataFrame) or bars.empty or len(bars) < 20 or 'date' not in bars:
                return f"{rec.get('code', '')} 日线缺失或不足20条"
            provenance = bars.attrs.get('v5_provenance') or {}
            retrieved = pd.to_datetime(provenance.get('retrieved_at'), errors='coerce')
            if (not provenance.get('source') or not provenance.get('snapshot_id') or provenance.get('adjustment') != 'none' or
                    provenance.get('return_reference') != 'provider_preclose' or
                    pd.isna(retrieved) or retrieved > pd.Timestamp(decision_time)):
                return f"{rec.get('code', '')} 日线来源、公司行为参考价或可用时间不可验证"
            dates = pd.to_datetime(bars['date'], errors='coerce')
            if dates.isna().any() or dates.duplicated().any() or dates.empty or dates.max().date() != required_date:
                return f"{rec.get('code', '')} 日线未覆盖最近完整交易日"
            actual = set(dates.dt.date)
            if any(day not in actual for day in expected):
                return f"{rec.get('code', '')} 最近20个交易日缺少日线，无法排除停牌或数据缺失"
            # 2026-12-08 审查（MED 崩栈）：列缺失时 pd.to_numeric 返回标量 NaN，
            # 后面的 .tail(20) 会抛 AttributeError，把「缺列」变成异常而不是原因。
            if 'preclose' not in bars.columns:
                return f"{rec.get('code', '')} 最近20个交易日缺少除权参考价"
            references = pd.to_numeric(bars['preclose'], errors='coerce')
            if (not isinstance(references, pd.Series) or
                    references.tail(20).isna().any() or
                    not (references.tail(20) > 0).all()):
                return f"{rec.get('code', '')} 最近20个交易日缺少除权参考价"
        return None

    @staticmethod
    def amount_factor_coverage_reason(stocks, min_coverage=0.8):
        """Require actual CNY turnover history, never a close×volume proxy."""
        if not stocks:
            return '成交额因子无候选样本'
        valid = 0
        for stock in stocks:
            bars = stock.get('kline_df')
            if not isinstance(bars, pd.DataFrame) or len(bars) < 30 or 'amount' not in bars:
                continue
            provenance = bars.attrs.get('v5_provenance') or {}
            amounts = pd.to_numeric(bars['amount'], errors='coerce')
            # The factor uses up to 60 bars, with a minimum of 30. Missing
            # entries anywhere in that actual window must not be skipped.
            last_amounts = amounts.tail(60)
            if (provenance.get('amount_unit') == 'CNY' and last_amounts.notna().all() and
                    last_amounts.map(math.isfinite).all() and (last_amounts > 0).all()):
                valid += 1
        if valid / len(stocks) < min_coverage:
            return f'真实成交额历史覆盖不足：{valid}/{len(stocks)}'
        return None

    @staticmethod
    def amount_factor_valid_candidates(stocks):
        """Keep only candidates with an independently valid turnover window."""
        return [stock for stock in stocks
                if DataQualityMonitor.amount_factor_coverage_reason([stock]) is None]

    @staticmethod
    def liq_dev_decision_time_reason():
        """Return no hard stop after the operator-authorized staged release.

        The evidence gap remains material and is exposed by
        :meth:`liq_dev_decision_time_notice`. Removing this one gate does not
        make the model production-accepted and does not relax data, execution,
        cost or independent-OOS checks.
        """
        return None

    @staticmethod
    def liq_dev_decision_time_notice():
        return ('G模型当日成交额因子尚无严格同口径的14:50历史样本及独立样本外证据；'
                '本次按人工授权分阶段启用，仅供人工决策，不代表模型或生产验收通过')

    @staticmethod
    def short_model_validation_reason():
        """No current short model has verified PIT/execution/OOS evidence."""
        return '尾盘模型尚无同一执行成本口径的独立样本外验证证据'

    @staticmethod
    def selected_ask_reason(quotes, selected_codes):
        """Require an observable positive best ask; this does not imply a fill."""
        if not {'code', 'ask1_price', 'ask1_qty_raw'} <= set(quotes.columns):
            return '推荐标的缺少可验证的卖一盘口'
        wanted = {str(code).zfill(6) for code in selected_codes}
        frame = quotes[quotes['code'].astype(str).str.zfill(6).isin(wanted)]
        if len(frame) != len(wanted) or set(frame['code'].astype(str).str.zfill(6)) != wanted:
            return '推荐标的盘口覆盖不足'
        for row in frame.itertuples(index=False):
            try:
                price, quantity = float(row.ask1_price), float(row.ask1_qty_raw)
            except (TypeError, ValueError):
                return f'{row.code} 卖一盘口缺失'
            if not math.isfinite(price) or price <= 0 or not math.isfinite(quantity) or quantity <= 0:
                return f'{row.code} 无有效卖一盘口'
        return None

    @staticmethod
    def selected_quote_trade_reason(quotes, selected_codes):
        """Reject missing basics; this alone does not establish tradability."""
        required = {'code', 'name', 'price', 'pre_close', 'pct_chg', 'volume', 'amount', 'volume_ratio', 'quote_received_at'}
        if not required <= set(quotes.columns):
            return '推荐标的缺少价格、昨收或成交信息'
        wanted = {str(code).zfill(6) for code in selected_codes}
        frame = quotes[quotes['code'].astype(str).str.zfill(6).isin(wanted)]
        if len(frame) != len(wanted) or set(frame['code'].astype(str).str.zfill(6)) != wanted:
            return '推荐标的行情覆盖不足'
        for row in frame.itertuples(index=False):
            name = row.name
            if not isinstance(name, str) or not name.strip() or 'ST' in name.upper() or '退' in name:
                return f'{row.code} 证券简称缺失或存在风险警示'
            try:
                values = [float(getattr(row, field)) for field in ('price', 'pre_close', 'pct_chg', 'volume', 'amount', 'volume_ratio')]
            except (TypeError, ValueError):
                return f'{row.code} 关键行情缺失'
            if not all(math.isfinite(x) for x in values) or any(values[i] <= 0 for i in (0, 1, 3, 4, 5)):
                return f'{row.code} 关键行情无效或无成交'
        return None

    @staticmethod
    def candidates_with_volume_ratio(candidates, min_coverage=0.8):
        """Separate unknown volume-ratio inputs before cross-sectional scoring."""
        if not candidates or not 0 < min_coverage <= 1:
            return [], '量比因子候选池或覆盖阈值无效'
        valid = []
        for candidate in candidates:
            try:
                value = float(candidate.get('volume_ratio'))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                valid.append(candidate)
        if len(valid) / len(candidates) < min_coverage:
            return valid, f'候选池真实量比覆盖不足：{len(valid)}/{len(candidates)}'
        return valid, None

    @staticmethod
    def universe_provenance_reason(quotes):
        if not all(quotes.attrs.get(k) for k in ('universe_snapshot_id', 'universe_observed_at', 'universe_source')):
            return '股票池缺少可追溯的来源、快照或采集时间'
        known = quotes.attrs.get('universe_codes')
        expected = quotes.attrs.get('expected_codes')
        if (not isinstance(known, (list, tuple)) or isinstance(expected, bool) or
                not isinstance(expected, int) or len(known) != expected or
                len(set(known)) != expected or any(not isinstance(code, str) or
                                                    len(code) != 6 or not code.isdigit()
                                                    for code in known)):
            return '股票池快照缺少完整且唯一的代码清单'
        observed = set(quotes['code'].astype(str).str.zfill(6)) if 'code' in quotes else set()
        if not observed <= set(known):
            return '行情包含股票池快照之外的代码'
        return None

    @staticmethod
    def fresh_quotes(quotes_df, now, max_age_seconds=120, min_coverage=0.8, *,
                     as_of=None, max_pipeline_seconds=0):
        """Return only timely quotes and a reason if market coverage is insufficient.

        2026-12-08 方案2：`as_of` lets the delivery recheck measure freshness
        against the snapshot capture moment instead of the wall clock, because
        the AShareHub daily quota forbids parallelising the enrichment pipeline.
        Default `as_of=None` keeps the original behaviour exactly. A positive
        `max_pipeline_seconds` hard-caps how old the snapshot baseline may be.

        Source timestamps are Asia/Shanghai local time; future timestamps are invalid.
        The expected universe is recorded by the quote fetcher before any batch fails.
        """
        if quotes_df is None or quotes_df.empty or 'quote_time' not in quotes_df:
            return pd.DataFrame(), '行情缺少可验证的源时间'
        baseline, reason = DataQualityMonitor._snapshot_baseline(
            quotes_df, now, as_of, max_pipeline_seconds)
        if reason:
            return pd.DataFrame(), reason
        if quotes_df.attrs.get('universe_stale') is True:
            return pd.DataFrame(), '股票池缓存已过期，不能验证市场覆盖'
        universe_at = quotes_df.attrs.get('universe_observed_at')
        if universe_at is not None:
            observed = pd.to_datetime(universe_at, errors='coerce')
            if pd.isna(observed) or observed.tzinfo is not None:
                return pd.DataFrame(), '股票池采集时间不可验证'
            age = (baseline - observed).total_seconds()
            if observed.date() != baseline.date() or not 0 <= age <= 1800:
                return pd.DataFrame(), '股票池快照已过期'
        expected = quotes_df.attrs.get('expected_codes')
        if (isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0 or
                len(quotes_df) > expected or 'code' not in quotes_df or quotes_df['code'].duplicated().any()):
            return pd.DataFrame(), '行情股票池覆盖或代码唯一性不可验证'
        timestamps = pd.to_datetime(quotes_df['quote_time'], format='%Y%m%d%H%M%S', errors='coerce')
        age = (baseline - timestamps).dt.total_seconds()
        valid = age.between(0, max_age_seconds) & (timestamps.dt.date == baseline.date())
        if 'quote_received_at' in quotes_df.columns:
            received = pd.to_datetime(quotes_df['quote_received_at'], errors='coerce')
            valid &= (received.notna() & (timestamps <= received) & (received <= baseline) &
                      (received.dt.date == baseline.date()))
        fresh = quotes_df.loc[valid].copy()
        if len(fresh) / expected < min_coverage:
            return fresh, f'新鲜行情覆盖不足：{len(fresh)}/{expected}'
        return fresh, None

    def check_quotes(self, quotes_df) -> dict:
        result = {'level': 'ok', 'issues': [], 'stats': {}}
        if quotes_df is None or quotes_df.empty:
            result['level'] = 'error'
            result['issues'].append('行情快照为空（数据源整体失败）')
            return result

        stats = {'total': int(len(quotes_df))}
        df = quotes_df

        # 0. 关键列存在性（2026-12-08 审查：REQUIRED_COLS 此前无人引用，价格列的
        #    实际列名是 price，而下面第 2 项只认 close —— 那条检查在实盘路径上
        #    从未执行过）。这里只做存在性 + 价格缺失率；pct_chg / amount 的缺失率
        #    由下面第 3、4 项按各自阈值报，避免同一件事报两遍。
        missing_cols = []
        price_col = None
        for canonical in self.REQUIRED_COLS:
            aliases = self.REQUIRED_COL_ALIASES.get(canonical, (canonical,))
            actual = next((name for name in aliases if name in df.columns), None)
            if actual is None:
                missing_cols.append(canonical)
                continue
            if canonical == 'price':
                price_col = actual
                price_missing = float(pd.to_numeric(df[actual], errors='coerce').isna().mean())
                stats['price_missing_rate'] = round(price_missing, 4)
                if price_missing > self.MAX_MISSING_RATE:
                    result['issues'].append(
                        f'价格缺失率 {price_missing:.1%} 超阈值 {self.MAX_MISSING_RATE:.0%}')
        if missing_cols:
            stats['missing_columns'] = missing_cols
            result['issues'].append(f'关键列缺失：{missing_cols}')

        # 1. 重复代码
        dup = int(df['code'].duplicated().sum()) if 'code' in df.columns else 0
        stats['duplicate_codes'] = dup
        if dup > 0:
            result['issues'].append(f'重复代码 {dup} 行（拼接/去重异常）')

        # 2. 价格非正值
        #    2026-12-08 审查（MED 列名不符）：get_all_quotes / 快照表给的价格列名
        #    是 price，而这里只认 close —— 实盘巡检的「价格非正值」分支从未真正
        #    执行过（tests 的 normal 帧同样只有 price）。两个名字都认。
        if price_col is not None:
            bad_price = int((pd.to_numeric(df[price_col], errors='coerce') <= 0).sum())
            stats['non_positive_price'] = bad_price
            if bad_price > 0:
                result['issues'].append(f'价格非正值 {bad_price} 行')

        # 3. 涨跌幅越界
        #    新股豁免（2026-09-12）：注册制下主板/创业板/科创板新股上市前 5 日
        #    无涨跌幅限制（N/C/开头名称），首日 +179% 属合法行情（实证：9/11
        #    N燧原-U +179.22% 被误报脏数据）。XD/XR/DR/ST 等其他前缀仍受限，
        #    不豁免。
        if 'pct_chg' in df.columns:
            pct = pd.to_numeric(df['pct_chg'], errors='coerce')
            # name 列存在且以 N/C 开头（未开板新股）→ 豁免越界检查。
            # fillna('') 防 None→'None' 字符串误豁免（2026-09-12 审查轮发现）。
            is_new_stock = None
            if 'name' in df.columns:
                names = df['name'].fillna('').astype(str).str.strip()
                is_new_stock = names.str.startswith(('N', 'C'))
            checked_pct = pct[~is_new_stock] if is_new_stock is not None else pct
            out_of_range = int((checked_pct.abs() > self.PCT_ABS_LIMIT).sum())
            missing_pct = float(pct.isna().mean())
            stats['pct_out_of_range'] = out_of_range
            stats['pct_missing_rate'] = round(missing_pct, 4)
            if out_of_range > 0:
                result['issues'].append(
                    f'涨跌幅越界（|pct|>{self.PCT_ABS_LIMIT}%）{out_of_range} 行')
            if missing_pct > self.MAX_MISSING_RATE:
                result['issues'].append(
                    f'涨跌幅缺失率 {missing_pct:.1%} 超阈值 {self.MAX_MISSING_RATE:.0%}')

        # 4. 成交额缺失/非正
        if 'amount' in df.columns:
            amt = pd.to_numeric(df['amount'], errors='coerce')
            missing_amt = float(amt.isna().mean())
            stats['amount_missing_rate'] = round(missing_amt, 4)
            if missing_amt > self.MAX_MISSING_RATE:
                result['issues'].append(
                    f'成交额缺失率 {missing_amt:.1%} 超阈值')

        # 5. 零成交占比（停牌属正常，但占比异常高说明快照质量问题）
        if 'volume' in df.columns:
            vol = pd.to_numeric(df['volume'], errors='coerce')
            # 2026-12-08 审查（MED 伪造零成交）：NaN <= 0 恒为 False，原写法把
            # 「成交量缺失」稀释进分母，量全缺时反而报 0% 零成交。只在有效值上算。
            measured = vol.dropna()
            zero_vol_rate = (float((measured <= 0).mean())
                             if len(measured) else 0.0)
            stats['zero_volume_rate'] = round(zero_vol_rate, 4)
            if zero_vol_rate > 0.20:
                result['issues'].append(
                    f'零成交占比 {zero_vol_rate:.1%} 异常偏高（>20%）')

        result['stats'] = stats
        if result['issues']:
            result['level'] = 'error' if any('整体失败' in i or '越界' in i
                                             for i in result['issues']) else 'warn'
            for i in result['issues']:
                logger.warning(f"[数据质量] {i}")
        return result


def format_quality_line(result: dict) -> str:
    """把巡检结果压成简报追加用的一行文本（level=ok 时极简）。"""
    if result['level'] == 'ok':
        total = result.get('stats', {}).get('total', 0)
        return f"    🧪 数据质量: OK（{total} 只，无异常）"
    issues = '; '.join(result['issues'])
    return f"    🧪 数据质量: {result['level'].upper()} — {issues}"
