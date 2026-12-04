"""Deterministic V5 champion/challenger research models.

The module never writes production weights or submits recommendations.  It
expects point-in-time features and cost-inclusive decimal ``net_return``
labels, fits every trainable model on the same forward-only split, and ranks
the same test cross-section for an apples-to-apples comparison with frozen G.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import ElasticNet, LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from core.oos_comparison import paired_block_bootstrap
from core.pit_validation import forward_prediction_split


FROZEN_G_WEIGHTS_V1 = {
    'hot_theme': 0.55,
    'liq_dev': 0.14,
    'reversal_20d': 0.10,
    'vol_dev': 0.07,
    'volatility': 0.06,
    'momentum': 0.02,
    'technical': 0.02,
    'volume_price': 0.02,
    'dragon_tiger': 0.01,
    'capital_flow': 0.01,
}

G_SPECS_V1 = {
    'g_frozen_v1': dict(FROZEN_G_WEIGHTS_V1),
    'g_no_hot_theme_v1': {
        key: value for key, value in FROZEN_G_WEIGHTS_V1.items() if key != 'hot_theme'
    },
    'g_no_liq_dev_v1': {
        key: value for key, value in FROZEN_G_WEIGHTS_V1.items() if key != 'liq_dev'
    },
    'g_reduced_core_v1': {
        key: FROZEN_G_WEIGHTS_V1[key]
        for key in ('hot_theme', 'liq_dev', 'reversal_20d', 'volatility')
    },
}

RESERVED_COLUMNS = {
    'code', 'signal_time', 'label_end', 'label_available_at',
    'feature_available_at', 'net_return',
}


def frozen_g_spec_hash() -> str:
    raw = json.dumps(G_SPECS_V1, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _validate_inputs(panel: pd.DataFrame, features):
    required = RESERVED_COLUMNS
    if (not isinstance(panel, pd.DataFrame) or panel.empty or not panel.index.is_unique or
            not features or len(features) != len(set(features)) or
            set(features) & RESERVED_COLUMNS or not required.union(features) <= set(panel.columns)):
        raise ValueError('挑战者面板、特征或唯一索引无效')
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    available = pd.to_datetime(panel['feature_available_at'], errors='coerce')
    if (signal.isna().any() or available.isna().any() or
            signal.dt.tz is not None or available.dt.tz is not None or
            (available > signal).any()):
        raise ValueError('特征可用时间缺失或晚于信号')
    codes = panel['code'].astype(str)
    if codes.str.strip().eq('').any():
        raise ValueError('证券代码缺失')


def _numeric_features(frame, features):
    values = frame.loc[:, features].apply(pd.to_numeric, errors='coerce')
    return values.replace([np.inf, -np.inf], np.nan)


def _weighted_score(values: pd.DataFrame, weights: dict) -> pd.Series:
    active = {key: float(weight) for key, weight in weights.items()
              if key in values and math.isfinite(float(weight)) and float(weight) > 0}
    if not active:
        raise ValueError('G 规范与研究特征没有交集')
    subset = values.loc[:, list(active)]
    finite = subset.notna()
    weight_series = pd.Series(active, dtype=float)
    numerator = subset.fillna(0).mul(weight_series, axis=1).sum(axis=1)
    denominator = finite.mul(weight_series, axis=1).sum(axis=1)
    return numerator.div(denominator.where(denominator > 0))


def score_g_specs(values: pd.DataFrame) -> pd.DataFrame:
    """Score every frozen G specification from one factor-score matrix."""
    if not isinstance(values, pd.DataFrame) or values.empty:
        raise ValueError('G 因子矩阵无效')
    numeric = values.apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    return pd.DataFrame({model_id: _weighted_score(numeric, weights)
                         for model_id, weights in G_SPECS_V1.items()}, index=values.index)


def _fixed_models(*, include_lightgbm=True):
    models = {
        'elastic_net_return_v1': make_pipeline(
            SimpleImputer(strategy='median'), StandardScaler(),
            ElasticNet(alpha=0.001, l1_ratio=0.5, random_state=0, max_iter=5000)),
        'logistic_win_v1': make_pipeline(
            SimpleImputer(strategy='median'), StandardScaler(),
            LogisticRegression(C=1.0, max_iter=2000, random_state=0)),
        'hist_gbdt_return_v1': make_pipeline(
            SimpleImputer(strategy='median'),
            HistGradientBoostingRegressor(max_iter=120, max_leaf_nodes=15,
                                          learning_rate=0.05, l2_regularization=1.0,
                                          random_state=0)),
        'hist_gbdt_win_v1': make_pipeline(
            SimpleImputer(strategy='median'),
            HistGradientBoostingClassifier(max_iter=120, max_leaf_nodes=15,
                                           learning_rate=0.05, l2_regularization=1.0,
                                           random_state=0)),
    }
    skipped = {}
    if include_lightgbm:
        try:
            from lightgbm import LGBMClassifier, LGBMRegressor
        except ImportError:
            skipped['lightgbm_return_v1'] = 'lightgbm 未安装'
            skipped['lightgbm_win_v1'] = 'lightgbm 未安装'
        else:
            common = dict(n_estimators=160, learning_rate=0.03, num_leaves=15,
                          max_depth=5, min_child_samples=40, subsample=0.8,
                          colsample_bytree=0.8, reg_alpha=0.5, reg_lambda=2.0,
                          random_state=0, n_jobs=1, verbosity=-1)
            models['lightgbm_return_v1'] = LGBMRegressor(**common)
            models['lightgbm_win_v1'] = LGBMClassifier(**common)
    return models, skipped


def challenger_artifact_hash(artifact):
    if not isinstance(artifact, dict):
        raise ValueError('挑战者工件无效')
    payload = {key: value for key, value in artifact.items()
               if key != 'artifact_hash'}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def load_challenger_artifact(path):
    artifact = json.loads(Path(path).read_text(encoding='utf-8'))
    expected = artifact.get('artifact_hash') if isinstance(artifact, dict) else None
    if not expected or expected != challenger_artifact_hash(artifact):
        raise ValueError('挑战者工件摘要不一致')
    return artifact


def fit_elastic_net_artifact(panel, features, train_end, *, metadata=None):
    """Freeze the transparent fixed ElasticNet pipeline for future shadows."""
    features = list(features)
    _validate_inputs(panel, features)
    cutoff = pd.Timestamp(train_end)
    if pd.isna(cutoff) or cutoff.tzinfo is not None:
        raise ValueError('挑战者训练截止时间无效')
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    label_end = pd.to_datetime(panel['label_end'], errors='coerce')
    available = pd.to_datetime(panel['label_available_at'], errors='coerce')
    returns = pd.to_numeric(panel['net_return'], errors='coerce')
    training = signal < cutoff
    immature = (label_end.isna() | available.isna() | (available >= cutoff) |
                ~np.isfinite(returns))
    incomplete_days = set(signal[training & immature].dt.normalize())
    train = panel.loc[training & ~signal.dt.normalize().isin(incomplete_days)].copy()
    if train.empty or returns.loc[train.index].nunique() < 2:
        raise ValueError('冻结挑战者没有足够成熟训练标签')
    x_train = _numeric_features(train, features)
    if x_train.isna().all().any():
        missing = x_train.columns[x_train.isna().all()].tolist()
        raise ValueError('冻结挑战者训练特征整列缺失: ' + ','.join(missing))
    model = _fixed_models(include_lightgbm=False)[0]['elastic_net_return_v1']
    model.fit(x_train, returns.loc[train.index])
    imputer = model.named_steps['simpleimputer']
    scaler = model.named_steps['standardscaler']
    estimator = model.named_steps['elasticnet']
    artifact = {
        'version': 1,
        'model_id': 'elastic_net_return_proxy_v1',
        'model_family': 'ElasticNet',
        'training_data_convention': 'daily_close_proxy',
        'release_eligible': False,
        'features': features,
        'train_end_exclusive': cutoff.isoformat(),
        'train_rows': int(len(train)),
        'train_days': int(signal.loc[train.index].dt.normalize().nunique()),
        'imputer_median': [float(value) for value in imputer.statistics_],
        'scaler_mean': [float(value) for value in scaler.mean_],
        'scaler_scale': [float(value) for value in scaler.scale_],
        'coefficients': [float(value) for value in estimator.coef_],
        'intercept': float(estimator.intercept_),
        'alpha': float(estimator.alpha),
        'l1_ratio': float(estimator.l1_ratio),
        'warning': ('完整T日日线训练的代理模型，只允许从冻结后的未来14:50横截面做影子预测；'
                    '不得修改生产G排名或解释为可交易收益'),
        'metadata': dict(metadata or {}),
    }
    artifact['artifact_hash'] = challenger_artifact_hash(artifact)
    return artifact


def score_elastic_net_artifact(values, artifact):
    """Replay the frozen pipeline from auditable numeric JSON only."""
    if (not isinstance(values, pd.DataFrame) or values.empty or
            not isinstance(artifact, dict) or artifact.get('version') != 1 or
            artifact.get('model_id') != 'elastic_net_return_proxy_v1' or
            artifact.get('release_eligible') is not False or
            artifact.get('artifact_hash') != challenger_artifact_hash(artifact)):
        raise ValueError('冻结挑战者矩阵或工件无效')
    features = artifact.get('features')
    if not isinstance(features, list) or not features or len(features) != len(set(features)):
        raise ValueError('冻结挑战者特征无效')
    arrays = [artifact.get(name) for name in
              ('imputer_median', 'scaler_mean', 'scaler_scale', 'coefficients')]
    if any(not isinstance(row, list) or len(row) != len(features) for row in arrays):
        raise ValueError('冻结挑战者参数维度无效')
    parameters = np.asarray(arrays, dtype=float)
    intercept = float(artifact.get('intercept'))
    if (not np.isfinite(parameters).all() or not math.isfinite(intercept) or
            (parameters[2] <= 0).any()):
        raise ValueError('冻结挑战者参数数值无效')
    numeric = _numeric_features(values.reindex(columns=features), features)
    filled = numeric.fillna(pd.Series(parameters[0], index=features))
    prediction = ((filled.to_numpy(dtype=float) - parameters[1]) /
                  parameters[2]) @ parameters[3] + intercept
    if not np.isfinite(prediction).all():
        raise ValueError('冻结挑战者预测非有限')
    return pd.Series(prediction, index=values.index,
                     name=artifact['model_id'])


def fit_challengers(panel, features, train_end, test_start, test_end, *,
                    include_lightgbm=True):
    """Fit fixed, untuned challengers and return predictions for one OOS block."""
    features = list(features)
    _validate_inputs(panel, features)
    train, test = forward_prediction_split(panel, train_end, test_start, test_end)
    y_train = pd.to_numeric(train['net_return'], errors='coerce')
    if not np.isfinite(y_train).all() or y_train.nunique() < 2 or (y_train > 0).nunique() != 2:
        raise ValueError('训练净收益标签无效或胜负类别不足')
    x_train, x_test = _numeric_features(train, features), _numeric_features(test, features)
    all_missing = x_train.columns[x_train.isna().all()].tolist()
    if all_missing:
        raise ValueError('训练特征整列缺失: ' + ','.join(all_missing))

    predictions = pd.DataFrame(index=test.index)
    g_scores = score_g_specs(x_test)
    for model_id in g_scores:
        predictions[model_id] = g_scores[model_id]

    models, skipped = _fixed_models(include_lightgbm=include_lightgbm)
    for model_id, model in models.items():
        target = y_train > 0 if model_id.endswith('_win_v1') else y_train
        model.fit(x_train, target)
        if model_id.endswith('_win_v1'):
            predictions[model_id] = model.predict_proba(x_test)[:, 1]
        else:
            predictions[model_id] = model.predict(x_test)

    predictions.insert(0, 'code', test['code'].astype(str))
    predictions.insert(1, 'signal_time', pd.to_datetime(test['signal_time']))
    predictions.insert(2, 'net_return', pd.to_numeric(test['net_return'], errors='coerce'))
    return {
        'predictions': predictions,
        'features': features,
        'train_rows': int(len(train)),
        'test_rows': int(len(test)),
        'train_days': int(pd.to_datetime(train['signal_time']).dt.normalize().nunique()),
        'test_days': int(pd.to_datetime(test['signal_time']).dt.normalize().nunique()),
        'g_spec_hash': frozen_g_spec_hash(),
        'skipped_models': skipped,
    }


def _max_drawdown(daily_returns):
    equity = (1.0 + daily_returns).cumprod()
    drawdown = equity.div(equity.cummax()).sub(1.0)
    return float(drawdown.min())


def _ranking_ic(frame, model_id):
    values = []
    for _, group in frame.groupby('_day', sort=True):
        if len(group) < 3 or group[model_id].nunique() < 2 or group['net_return'].nunique() < 2:
            continue
        value = group[model_id].corr(group['net_return'], method='spearman')
        if pd.notna(value) and math.isfinite(float(value)):
            values.append(float(value))
    if not values:
        return {'mean_rank_ic': None, 'rank_icir': None, 'rank_ic_days': 0}
    mean = float(np.mean(values))
    std = float(np.std(values, ddof=1)) if len(values) > 1 else 0.0
    return {'mean_rank_ic': mean,
            'rank_icir': mean / std if std > 0 else None,
            'rank_ic_days': len(values)}


def evaluate_challengers(result, *, top_n=3, block_length=5, samples=2000, seed=0):
    """Evaluate top-N selections and paired daily returns against frozen G."""
    predictions = result.get('predictions') if isinstance(result, dict) else None
    if (not isinstance(predictions, pd.DataFrame) or predictions.empty or
            isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1):
        raise ValueError('挑战者预测或 top_n 无效')
    frame = predictions.copy()
    frame['_day'] = pd.to_datetime(frame['signal_time'], errors='coerce').dt.normalize()
    frame['net_return'] = pd.to_numeric(frame['net_return'], errors='coerce')
    if frame['_day'].isna().any() or not np.isfinite(frame['net_return']).all():
        raise ValueError('测试期尚未形成完整净收益标签')
    model_ids = [column for column in frame.columns
                 if column not in {'code', 'signal_time', 'net_return', '_day'}]
    if 'g_frozen_v1' not in model_ids:
        raise ValueError('缺少冻结 G 基准')
    for model_id in model_ids:
        frame[model_id] = pd.to_numeric(frame[model_id], errors='coerce')
    comparable = frame.dropna(subset=model_ids)
    counts = comparable.groupby('_day').size()
    valid_days = counts[counts >= top_n].index
    comparable = comparable[comparable['_day'].isin(valid_days)].copy()
    if comparable.empty:
        raise ValueError('测试期没有足够的同日可比候选')

    metrics, daily = {}, {}
    for model_id in model_ids:
        chosen = (comparable.sort_values(['_day', model_id, 'code'],
                                         ascending=[True, False, True], kind='mergesort')
                  .groupby('_day', sort=True, as_index=False).head(top_n))
        returns = chosen['net_return']
        daily_returns = chosen.groupby('_day', sort=True)['net_return'].mean()
        wins, losses = returns[returns > 0], returns[returns < 0]
        daily[model_id] = daily_returns
        std = float(daily_returns.std(ddof=1)) if len(daily_returns) > 1 else 0.0
        metrics[model_id] = {
            'trades': int(len(chosen)),
            'days': int(len(daily_returns)),
            'win_rate': float((returns > 0).mean()),
            'mean_net_return': float(returns.mean()),
            'median_net_return': float(returns.median()),
            'profit_factor': float(wins.sum() / -losses.sum()) if len(losses) else None,
            'payoff_ratio': float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else None,
            'mean_daily_net_return': float(daily_returns.mean()),
            'daily_sharpe': float(daily_returns.mean() / std * math.sqrt(252)) if std > 0 else None,
            'max_drawdown': _max_drawdown(daily_returns),
            **_ranking_ic(comparable, model_id),
        }

    baseline = daily['g_frozen_v1']
    comparisons = {}
    for model_id, series in daily.items():
        if model_id == 'g_frozen_v1':
            continue
        aligned = pd.concat([series.rename('candidate'), baseline.rename('baseline')], axis=1).dropna()
        if len(aligned) < 20:
            comparisons[model_id] = {'passed_minimum_days': False,
                                     'observations': int(len(aligned)),
                                     'reason': '配对交易日不足20日'}
            continue
        comparison = paired_block_bootstrap(
            aligned['candidate'], aligned['baseline'], aligned.index,
            block_length=min(block_length, len(aligned)), samples=samples, seed=seed)
        comparison['passed_minimum_days'] = True
        comparison['beats_g_at_95pct'] = comparison['ci_low'] > 0
        comparisons[model_id] = comparison
    daily_frame = pd.DataFrame(daily).sort_index()
    return {'metrics': metrics, 'comparisons_vs_g': comparisons,
            'daily_returns': daily_frame, 'top_n': top_n,
            'comparable_rows': int(len(comparable)),
            'comparable_days': int(comparable['_day'].nunique())}
