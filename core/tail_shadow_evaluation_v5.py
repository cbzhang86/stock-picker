"""Join frozen tail shadow predictions to later quote-side T+1 labels."""
from __future__ import annotations

import json
import math
import pandas as pd

from core.sqlite_read_snapshot import sqlite_read_snapshot
from core.tail_shadow_v5 import feature_spec_digest


def join_shadow_scores(shadow_db, quote_panel):
    """Return every frozen score, retaining immature or missing T+1 labels."""
    if not isinstance(quote_panel, pd.DataFrame):
        raise ValueError('需要前向报价面板')
    required_panel = {'code', 'entry_snapshot_received_at', 'gross_quote_return',
                      'label_available_at', 'execution_verified'}
    if not required_panel <= set(quote_panel.columns):
        raise ValueError('前向报价面板字段不完整')
    with sqlite_read_snapshot(shadow_db) as conn:
        runs = pd.read_sql_query('''SELECT scheduler_run_id,snapshot_received_at,
            feature_spec_hash,feature_spec_json FROM tail_shadow_runs_v5''', conn)
        scores = pd.read_sql_query('''SELECT scheduler_run_id,model_id,code,rank,score,
            signal_time,feature_available_at FROM tail_shadow_scores_v5''', conn)
    if runs.empty or scores.empty:
        return pd.DataFrame()
    if runs['scheduler_run_id'].duplicated().any() or scores.duplicated(
            ['scheduler_run_id', 'model_id', 'code']).any():
        raise ValueError('影子运行或评分主键重复')
    numeric_rank = pd.to_numeric(scores['rank'], errors='coerce')
    numeric_score = pd.to_numeric(scores['score'], errors='coerce')
    codes = scores['code'].astype(str)
    if (numeric_rank.isna().any() or (numeric_rank <= 0).any() or
            (numeric_rank % 1 != 0).any() or numeric_score.isna().any() or
            not numeric_score.map(math.isfinite).all() or
            codes.str.fullmatch(r'[0-9]{6}').ne(True).any()):
        raise ValueError('影子评分行无效')
    score_models = scores.groupby('scheduler_run_id')['model_id'].agg(
        lambda values: set(values))
    for run in runs.itertuples(index=False):
        try:
            spec = json.loads(run.feature_spec_json)
            declared = spec['models']
            valid = (feature_spec_digest(spec) == run.feature_spec_hash and
                     isinstance(declared, dict) and bool(declared) and
                     set(declared) == score_models.get(run.scheduler_run_id, set()))
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            valid = False
        if not valid:
            raise ValueError('影子评分规范摘要或模型集合无效')
    frozen = scores.merge(runs, on='scheduler_run_id', how='left', validate='many_to_one')
    for column in ('snapshot_received_at', 'signal_time', 'feature_available_at'):
        frozen[column] = pd.to_datetime(frozen[column], errors='coerce')
    if (frozen[['snapshot_received_at', 'signal_time', 'feature_available_at']].isna().any().any() or
            (frozen['snapshot_received_at'] != frozen['signal_time']).any() or
            (frozen['feature_available_at'] > frozen['signal_time']).any() or
            frozen[['feature_spec_hash', 'feature_spec_json']].isna().any().any()):
        raise ValueError('影子评分时点或规范无效')
    panel = quote_panel.drop(columns=['signal_time', 'feature_available_at'],
                             errors='ignore').copy()
    panel['entry_snapshot_received_at'] = pd.to_datetime(
        panel['entry_snapshot_received_at'], errors='coerce')
    panel['code'] = panel['code'].astype(str).str.zfill(6)
    if (panel['entry_snapshot_received_at'].isna().any() or
            panel.duplicated(['entry_snapshot_received_at', 'code']).any()):
        raise ValueError('前向报价面板时点或证券重复')
    joined = frozen.merge(
        panel, left_on=['snapshot_received_at', 'code'],
        right_on=['entry_snapshot_received_at', 'code'], how='left',
        validate='many_to_one', indicator=True)
    joined['cohort_present'] = joined.pop('_merge').eq('both')
    # A missing cohort remains visible. It is not silently dropped or treated
    # as a zero return, because either choice would bias model comparison.
    joined['execution_verified'] = False
    return joined.sort_values(['signal_time', 'model_id', 'rank', 'code']).reset_index(drop=True)


def summarize_shadow_models(joined, *, top_n=5):
    """Summarize label maturity only; quote returns remain non-production proxies."""
    if (not isinstance(joined, pd.DataFrame) or isinstance(top_n, bool) or
            not isinstance(top_n, int) or top_n <= 0):
        raise ValueError('影子评分结果或 top_n 无效')
    if joined.empty:
        return pd.DataFrame(columns=['model_id', 'feature_spec_hash', 'cohorts',
                                     'mature_cohorts', 'selected_rows',
                                     'mature_selected_rows', 'mean_gross_quote_return'])
    required = {'model_id', 'feature_spec_hash', 'signal_time', 'rank',
                'cohort_present', 'label_available_at', 'gross_quote_return'}
    if not required <= set(joined.columns):
        raise ValueError('影子评分结果字段不完整')
    rows = []
    for (model_id, spec_hash), group in joined.groupby(
            ['model_id', 'feature_spec_hash'], sort=True):
        selected = group[group['rank'] <= top_n]
        cohort_mature = selected.groupby('signal_time').apply(
            lambda values: bool(len(values) == top_n and values['cohort_present'].all() and
                                values['label_available_at'].notna().all() and
                                values['gross_quote_return'].notna().all()),
            include_groups=False)
        mature_days = set(cohort_mature[cohort_mature].index)
        mature_rows = selected[selected['signal_time'].isin(mature_days)]
        returns = pd.to_numeric(mature_rows['gross_quote_return'], errors='coerce')
        rows.append({'model_id': model_id, 'feature_spec_hash': spec_hash,
                     'cohorts': int(selected['signal_time'].nunique()),
                     'mature_cohorts': int(len(mature_days)),
                     'selected_rows': int(len(selected)),
                     'mature_selected_rows': int(len(mature_rows)),
                     'mean_gross_quote_return': (float(returns.mean())
                                                 if not returns.empty else None),
                     'execution_verified': False, 'costs_applied': False})
    return pd.DataFrame(rows)
