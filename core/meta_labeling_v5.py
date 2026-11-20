"""Forward-only meta-label research; never submits or selects live orders."""
import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from core.pit_validation import forward_prediction_split


def fit_meta_label(panel, features, train_end, test_start, test_end):
    """Predict success probability of pre-existing out-of-sample side signals.

    Only long-entry primary signals (+1) are supported. `net_return` is the
    cost-inclusive return of that executed long trade. `primary_labels_available_through`
    is the latest availability time of any label used to train the primary model,
    which must be strictly before each signal. The attestation and source of
    primary predictions still require independent audit by the caller.
    """
    reserved = {'code', 'signal_time', 'label_end', 'label_available_at', 'feature_available_at',
                'net_return', 'primary_side', 'primary_labels_available_through'}
    required = {'signal_time', 'label_end', 'feature_available_at', 'net_return',
                'primary_side', 'primary_labels_available_through'}
    if (not isinstance(panel, pd.DataFrame) or panel.empty or not panel.index.is_unique or
            not features or len(set(features)) != len(features) or set(features) & reserved or
            not required.union(features) <= set(panel.columns)):
        raise ValueError('Meta-label 因子或输入字段无效')
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    available = pd.to_datetime(panel['feature_available_at'], errors='coerce')
    trained = pd.to_datetime(panel['primary_labels_available_through'], errors='coerce')
    side = pd.to_numeric(panel['primary_side'], errors='coerce')
    if (signal.isna().any() or available.isna().any() or trained.isna().any() or
            (available > signal).any() or (trained >= signal).any() or not side.eq(1).all()):
        raise ValueError('主模型训练截止、方向或特征时间不可验证')
    train, test = forward_prediction_split(panel, train_end, test_start, test_end)
    net = pd.to_numeric(train['net_return'], errors='coerce')
    if not np.isfinite(net).all():
        raise ValueError('训练净收益标签无效')
    target = net > 0
    if target.nunique() != 2:
        raise ValueError('Meta-label 训练标签不足两类')
    x_train = train[features].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    x_test = test[features].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    if x_train.isna().all().any():
        raise ValueError('训练因子整列缺失')
    model = make_pipeline(SimpleImputer(strategy='median'), StandardScaler(),
                          LogisticRegression(max_iter=1000, random_state=0))
    model.fit(x_train, target)
    return pd.Series(model.predict_proba(x_test)[:, 1], index=test.index, name='meta_probability')
