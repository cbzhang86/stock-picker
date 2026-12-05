"""Evaluate frozen model-shadow rankings on later T+1 quote-side labels."""
from __future__ import annotations

import json
import hashlib
import math
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP

import numpy as np
import pandas as pd

from core.model_challengers_v5 import (
    FROZEN_G_WEIGHTS_V1,
    G_SPECS_V1,
    challenger_artifact_hash,
    frozen_g_spec_hash,
    score_elastic_net_artifact,
    score_g_specs,
)
from core.model_shadow_v5 import FEATURE_SPEC, feature_spec_hash
from core.oos_comparison import paired_block_bootstrap
from core.sqlite_read_snapshot import sqlite_read_snapshot


@dataclass(frozen=True)
class ProxyCostScenario:
    scenario_id: str
    assumed_quote_notional_cny: str
    commission_rate: str
    minimum_commission_cny: str
    transfer_rate: str
    sell_stamp_rate: str
    adverse_slippage_bps_per_side: int


# Frozen before the first eligible ElasticNet forward signal (2026-12-07).
# These are explicit retail-account sensitivity assumptions, not a claim about
# the user's broker tariff or a verified fill model.
COST_SENSITIVITY_SCENARIOS_V1 = (
    ProxyCostScenario('retail_10k_fee_only_v1', '10000', '0.0003', '5',
                      '0.00001', '0.0005', 0),
    ProxyCostScenario('retail_10k_plus_5bps_v1', '10000', '0.0003', '5',
                      '0.00001', '0.0005', 5),
    ProxyCostScenario('retail_10k_plus_10bps_v1', '10000', '0.0003', '5',
                      '0.00001', '0.0005', 10),
)


def cost_sensitivity_spec_hash():
    payload = json.dumps([asdict(item) for item in COST_SENSITIVITY_SCENARIOS_V1],
                         ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _fen(value):
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _proxy_net_return(entry_ask, exit_bid, scenario):
    """Apply one frozen cost scenario to quote references, without claiming a fill."""
    entry = Decimal(str(entry_ask))
    exit_price = Decimal(str(exit_bid))
    if (not entry.is_finite() or not exit_price.is_finite() or
            entry <= 0 or exit_price <= 0):
        return None
    notional = Decimal(scenario.assumed_quote_notional_cny)
    slip = Decimal(scenario.adverse_slippage_bps_per_side) / Decimal('10000')
    buy_value = notional * (Decimal('1') + slip)
    sell_value = notional * exit_price / entry * (Decimal('1') - slip)
    rate = Decimal(scenario.commission_rate)
    minimum = Decimal(scenario.minimum_commission_cny)
    transfer = Decimal(scenario.transfer_rate)
    stamp = Decimal(scenario.sell_stamp_rate)
    buy_fee = max(minimum, _fen(buy_value * rate)) + _fen(buy_value * transfer)
    sell_fee = (max(minimum, _fen(sell_value * rate)) +
                _fen(sell_value * transfer) + _fen(sell_value * stamp))
    cost = buy_value + buy_fee
    return float((sell_value - sell_fee - cost) / cost)


def _return_metrics(returns, daily_returns):
    wins, losses = returns[returns > 0], returns[returns < 0]
    std = float(daily_returns.std(ddof=1)) if len(daily_returns) > 1 else 0.0
    return {
        'mean_return': float(returns.mean()) if not returns.empty else None,
        'median_return': float(returns.median()) if not returns.empty else None,
        'win_rate': float((returns > 0).mean()) if not returns.empty else None,
        'profit_factor': (float(wins.sum() / -losses.sum()) if len(losses) else None),
        'payoff_ratio': (float(wins.mean() / -losses.mean())
                         if len(wins) and len(losses) else None),
        'mean_daily_return': (float(daily_returns.mean())
                              if not daily_returns.empty else None),
        'daily_sharpe_proxy': (float(daily_returns.mean() / std * math.sqrt(252))
                               if std > 0 else None),
        'max_drawdown_proxy': (_max_drawdown(daily_returns)
                               if not daily_returns.empty else None),
    }


def _cost_sensitivity(mature):
    rows, daily_by_scenario = [], {}
    for scenario in COST_SENSITIVITY_SCENARIOS_V1:
        values = mature.apply(
            lambda row: _proxy_net_return(row['entry_ask1_price'],
                                          row['exit_bid1_price'], scenario), axis=1)
        returns = pd.to_numeric(values, errors='coerce').dropna()
        daily_returns = (mature.assign(_net=values).groupby(
            'signal_time', sort=True)['_net'].mean().dropna())
        daily_by_scenario[scenario.scenario_id] = daily_returns
        rows.append({**asdict(scenario), **_return_metrics(returns, daily_returns)})
    return rows, daily_by_scenario


def _json_object(value, label):
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(label + ' JSON 无效') from exc
    if not isinstance(decoded, dict):
        raise ValueError(label + ' JSON 无效')
    return decoded


def _same_score(actual, expected):
    if pd.isna(actual):
        return expected is None
    try:
        return expected is not None and math.isclose(
            float(actual), float(expected), rel_tol=0, abs_tol=1e-12)
    except (TypeError, ValueError):
        return False


def join_model_shadow_scores(model_shadow_db, quote_panel):
    """Replay saved model scores and retain unavailable T+1 labels as missing."""
    if not isinstance(quote_panel, pd.DataFrame):
        raise ValueError('需要前向报价面板')
    required_panel = {'code', 'entry_snapshot_received_at', 'gross_quote_return',
                      'label_available_at', 'execution_verified',
                      'entry_ask1_price', 'exit_bid1_price'}
    if not required_panel <= set(quote_panel.columns):
        raise ValueError('前向报价面板字段不完整')
    if quote_panel.empty:
        return pd.DataFrame()
    with sqlite_read_snapshot(model_shadow_db) as conn:
        runs = pd.read_sql_query('''SELECT scheduler_run_id,signal_time,
            feature_spec_hash,feature_spec_json,g_spec_hash,
            challenger_spec_hash,challenger_spec_json,feature_rows
            FROM model_shadow_runs_v5''', conn)
        rows = pd.read_sql_query('''SELECT scheduler_run_id,code,production_rank,
            production_score,features_json,g_scores_json,feature_available_at,
            challenger_scores_json FROM model_shadow_features_v5''', conn)
    if runs.empty or rows.empty:
        return pd.DataFrame()
    if (runs['scheduler_run_id'].duplicated().any() or
            rows.duplicated(['scheduler_run_id', 'code']).any()):
        raise ValueError('模型影子运行或证券主键重复')

    panel = quote_panel.drop(columns=['signal_time', 'feature_available_at'],
                             errors='ignore').copy()
    panel['entry_snapshot_received_at'] = pd.to_datetime(
        panel['entry_snapshot_received_at'], errors='coerce')
    panel['code'] = panel['code'].astype(str).str.zfill(6)
    if (panel['entry_snapshot_received_at'].isna().any() or
            panel.duplicated(['entry_snapshot_received_at', 'code']).any()):
        raise ValueError('前向报价面板时点或证券重复')
    entry = pd.to_numeric(panel['entry_ask1_price'], errors='coerce')
    exit_price = pd.to_numeric(panel['exit_bid1_price'], errors='coerce')
    reported = pd.to_numeric(panel['gross_quote_return'], errors='coerce')
    expected = (exit_price / entry - 1).where((entry > 0) & (exit_price > 0))
    if ((reported.notna() != expected.notna()).any() or
            ((reported - expected).abs().dropna() > 1e-12).any()):
        raise ValueError('前向报价面板收益与买一卖一价格不一致')
    panel_times = set(panel['entry_snapshot_received_at'])

    long_rows = []
    for run in runs.itertuples(index=False):
        signal = pd.Timestamp(run.signal_time)
        if pd.isna(signal) or signal.tzinfo is not None:
            raise ValueError('模型影子信号时间无效')
        if signal not in panel_times:
            continue
        spec = _json_object(run.feature_spec_json, '模型影子特征规范')
        if (spec != FEATURE_SPEC or run.feature_spec_hash != feature_spec_hash() or
                run.g_spec_hash != frozen_g_spec_hash()):
            raise ValueError('模型影子特征或 G 规范摘要不一致')
        cohort = rows[rows['scheduler_run_id'] == run.scheduler_run_id].copy()
        ranks = pd.to_numeric(cohort['production_rank'], errors='coerce')
        production = pd.to_numeric(cohort['production_score'], errors='coerce')
        if (len(cohort) != int(run.feature_rows) or cohort.empty or
                ranks.isna().any() or production.isna().any() or
                not production.map(math.isfinite).all()):
            raise ValueError('模型影子行数或生产分数无效')
        cohort['_rank'] = ranks.astype(int)
        cohort = cohort.sort_values('_rank', kind='mergesort')
        if cohort['_rank'].tolist() != list(range(1, len(cohort) + 1)):
            raise ValueError('模型影子生产排名不连续')
        codes = cohort['code'].astype(str).str.zfill(6)
        if codes.str.fullmatch(r'[0-9]{6}').ne(True).any():
            raise ValueError('模型影子证券代码无效')
        available = pd.to_datetime(cohort['feature_available_at'], errors='coerce')
        if available.isna().any() or (available != signal).any():
            raise ValueError('模型影子特征可用时间无效')
        features = [_json_object(value, '模型影子因子')
                    for value in cohort['features_json']]
        if any(set(value) != set(FROZEN_G_WEIGHTS_V1) for value in features):
            raise ValueError('模型影子因子集合不一致')
        matrix = pd.DataFrame(features, index=codes)
        replay_g = score_g_specs(matrix)
        for index, stored_raw in enumerate(cohort['g_scores_json']):
            stored = _json_object(stored_raw, '模型影子 G 分数')
            if set(stored) != set(G_SPECS_V1):
                raise ValueError('模型影子 G 模型集合不一致')
            for model_id in replay_g:
                actual = replay_g.iloc[index][model_id]
                if not _same_score(actual, stored[model_id]):
                    raise ValueError(f'{codes.iloc[index]} {model_id} 重放不一致')
                if pd.notna(actual):
                    long_rows.append({
                        'scheduler_run_id': run.scheduler_run_id,
                        'signal_time': signal, 'code': codes.iloc[index],
                        'model_id': model_id, 'model_spec_hash': run.g_spec_hash,
                        'score': float(actual),
                    })

        artifact = (_json_object(run.challenger_spec_json, '模型影子挑战者规范')
                    if pd.notna(run.challenger_spec_json) else None)
        stored_candidates = [_json_object(value, '模型影子挑战者分数')
                             for value in cohort['challenger_scores_json']]
        if artifact is None:
            if pd.notna(run.challenger_spec_hash) or any(stored_candidates):
                raise ValueError('模型影子存在无规范的挑战者分数')
            continue
        artifact_hash = challenger_artifact_hash(artifact)
        if (artifact.get('artifact_hash') != artifact_hash or
                run.challenger_spec_hash != artifact_hash):
            raise ValueError('模型影子挑战者规范摘要不一致')
        activation = ((artifact.get('metadata') or {})
                      .get('forward_activation_not_before'))
        if not activation or signal < pd.Timestamp(activation):
            raise ValueError('模型影子挑战者早于冻结生效时点')
        replay_candidate = score_elastic_net_artifact(matrix, artifact)
        for index, stored in enumerate(stored_candidates):
            if (set(stored) != {replay_candidate.name} or
                    not _same_score(replay_candidate.iloc[index],
                                    stored.get(replay_candidate.name))):
                raise ValueError(f'{codes.iloc[index]} {replay_candidate.name} 重放不一致')
            long_rows.append({
                'scheduler_run_id': run.scheduler_run_id,
                'signal_time': signal, 'code': codes.iloc[index],
                'model_id': replay_candidate.name,
                'model_spec_hash': artifact_hash,
                'score': float(replay_candidate.iloc[index]),
            })

    if not long_rows:
        return pd.DataFrame()
    frozen = pd.DataFrame(long_rows)
    frozen = frozen.sort_values(
        ['signal_time', 'model_id', 'model_spec_hash', 'score', 'code'],
        ascending=[True, True, True, False, True], kind='mergesort')
    frozen['rank'] = (frozen.groupby(
        ['signal_time', 'model_id', 'model_spec_hash'], sort=False)
        .cumcount().add(1))
    joined = frozen.merge(
        panel, left_on=['signal_time', 'code'],
        right_on=['entry_snapshot_received_at', 'code'], how='left',
        validate='many_to_one', indicator=True)
    joined['cohort_present'] = joined.pop('_merge').eq('both')
    joined['execution_verified'] = False
    return joined.sort_values(
        ['signal_time', 'model_id', 'model_spec_hash', 'rank', 'code']
    ).reset_index(drop=True)


def _max_drawdown(daily_returns):
    equity = (1.0 + daily_returns).cumprod()
    return float(equity.div(equity.cummax()).sub(1.0).min())


def summarize_model_shadow(joined, *, top_n=3, block_length=5,
                           samples=2000, seed=0):
    """Summarize gross quote proxies without promoting them to fill evidence."""
    if (not isinstance(joined, pd.DataFrame) or isinstance(top_n, bool) or
            not isinstance(top_n, int) or top_n <= 0):
        raise ValueError('模型影子结果或 top_n 无效')
    sensitivity_spec = [asdict(item) for item in COST_SENSITIVITY_SCENARIOS_V1]
    empty = {'models': [], 'comparisons_vs_g': [], 'cost_comparisons_vs_g': [],
             'top_n': top_n,
             'execution_verified': False, 'costs_applied': False,
             'cost_sensitivity_applied': True,
             'cost_sensitivity_spec': sensitivity_spec,
             'cost_sensitivity_spec_hash': cost_sensitivity_spec_hash()}
    if joined.empty:
        return empty
    required = {'model_id', 'model_spec_hash', 'signal_time', 'rank',
                'cohort_present', 'label_available_at', 'gross_quote_return',
                'entry_ask1_price', 'exit_bid1_price'}
    if not required <= set(joined.columns):
        raise ValueError('模型影子结果字段不完整')
    metrics, daily, daily_cost = [], {}, {}
    for (model_id, model_hash), group in joined.groupby(
            ['model_id', 'model_spec_hash'], sort=True):
        selected = group[group['rank'] <= top_n].copy()
        cohort_mature = selected.groupby('signal_time').apply(
            lambda values: bool(len(values) == top_n and values['cohort_present'].all() and
                                values['label_available_at'].notna().all() and
                                values['gross_quote_return'].notna().all()),
            include_groups=False)
        mature_days = set(cohort_mature[cohort_mature].index)
        mature = selected[selected['signal_time'].isin(mature_days)].copy()
        returns = pd.to_numeric(mature['gross_quote_return'], errors='coerce')
        daily_returns = (mature.assign(_return=returns).groupby(
            'signal_time', sort=True)['_return'].mean())
        key = (model_id, model_hash)
        daily[key] = daily_returns
        gross_metrics = _return_metrics(returns, daily_returns)
        sensitivity, cost_daily = _cost_sensitivity(mature)
        daily_cost[key] = cost_daily
        metrics.append({
            'model_id': model_id, 'model_spec_hash': model_hash,
            'cohorts': int(selected['signal_time'].nunique()),
            'mature_cohorts': int(len(mature_days)),
            'selected_rows': int(len(selected)),
            'mature_selected_rows': int(len(mature)),
            'mean_gross_quote_return': (float(returns.mean()) if not returns.empty else None),
            'median_gross_quote_return': (float(returns.median()) if not returns.empty else None),
            'win_rate': gross_metrics['win_rate'],
            'profit_factor': gross_metrics['profit_factor'],
            'payoff_ratio': gross_metrics['payoff_ratio'],
            'mean_daily_gross_quote_return': gross_metrics['mean_daily_return'],
            'daily_sharpe_proxy': gross_metrics['daily_sharpe_proxy'],
            'max_drawdown_proxy': gross_metrics['max_drawdown_proxy'],
            'cost_sensitivity': sensitivity,
            'execution_verified': False, 'costs_applied': False,
            'cost_sensitivity_applied': True,
        })

    baseline_keys = [key for key in daily if key[0] == 'g_frozen_v1']
    comparisons = []
    cost_comparisons = []
    if len(baseline_keys) == 1:
        baseline_key = baseline_keys[0]
        for key, series in daily.items():
            if key == baseline_key:
                continue
            aligned = pd.concat([
                series.rename('candidate'), daily[baseline_key].rename('baseline')
            ], axis=1).dropna()
            row = {'model_id': key[0], 'model_spec_hash': key[1],
                   'baseline_model_id': baseline_key[0],
                   'baseline_spec_hash': baseline_key[1],
                   'observations': int(len(aligned)),
                   'passed_minimum_days': len(aligned) >= 20}
            if len(aligned) >= 20:
                comparison = paired_block_bootstrap(
                    aligned['candidate'], aligned['baseline'], aligned.index,
                    block_length=min(block_length, len(aligned)),
                    samples=samples, seed=seed)
                row.update(comparison)
                row['beats_g_at_95pct'] = comparison['ci_low'] > 0
            else:
                row['reason'] = '配对交易日不足20日'
            comparisons.append(row)
            for scenario in COST_SENSITIVITY_SCENARIOS_V1:
                cost_aligned = pd.concat([
                    daily_cost[key][scenario.scenario_id].rename('candidate'),
                    daily_cost[baseline_key][scenario.scenario_id].rename('baseline'),
                ], axis=1).dropna()
                cost_row = {
                    'scenario_id': scenario.scenario_id,
                    'model_id': key[0], 'model_spec_hash': key[1],
                    'baseline_model_id': baseline_key[0],
                    'baseline_spec_hash': baseline_key[1],
                    'observations': int(len(cost_aligned)),
                    'passed_minimum_days': len(cost_aligned) >= 20,
                }
                if len(cost_aligned) >= 20:
                    cost_result = paired_block_bootstrap(
                        cost_aligned['candidate'], cost_aligned['baseline'],
                        cost_aligned.index,
                        block_length=min(block_length, len(cost_aligned)),
                        samples=samples, seed=seed)
                    cost_row.update(cost_result)
                    cost_row['beats_g_at_95pct'] = cost_result['ci_low'] > 0
                else:
                    cost_row['reason'] = '配对交易日不足20日'
                cost_comparisons.append(cost_row)
    return {**empty, 'models': metrics, 'comparisons_vs_g': comparisons,
            'cost_comparisons_vs_g': cost_comparisons}
