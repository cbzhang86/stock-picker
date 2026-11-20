"""Time-ordered research baselines; output predictions, not trading returns."""
import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import ElasticNet, LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from core.pit_validation import forward_prediction_split


def fit_baselines(panel, features, train_end, test_start, test_end):
    reserved = {'net_return', 'signal_time', 'label_end', 'label_available_at', 'feature_available_at'}
    if (not features or len(features) != len(set(features)) or set(features) & reserved or
            'feature_available_at' not in panel or 'net_return' not in panel or not panel.index.is_unique):
        raise ValueError('需要特征、可用时间和净收益标签')
    available = pd.to_datetime(panel['feature_available_at'], errors='coerce')
    signal = pd.to_datetime(panel['signal_time'], errors='coerce')
    if available.isna().any() or signal.isna().any() or (available > signal).any():
        raise ValueError('特征可用时间缺失或晚于信号')
    train, test = forward_prediction_split(panel, train_end, test_start, test_end)
    y = pd.to_numeric(train['net_return'], errors='coerce')
    if not np.isfinite(y).all() or len(np.unique(y > 0)) < 2:
        raise ValueError('训练标签无效或分类标签不足两类')
    x_train = train.loc[:, features].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    x_test = test.loc[:, features].apply(pd.to_numeric, errors='coerce').replace([np.inf, -np.inf], np.nan)
    if x_train.isna().all().any():
        raise ValueError('训练特征整列缺失')
    linear = make_pipeline(SimpleImputer(strategy='median'), StandardScaler(),
                           ElasticNet(alpha=0.001, l1_ratio=0.5, random_state=0))
    logistic = make_pipeline(SimpleImputer(strategy='median'), StandardScaler(),
                             LogisticRegression(random_state=0, max_iter=1000))
    linear.fit(x_train, y)
    logistic.fit(x_train, y > 0)
    return pd.DataFrame({'elastic_net': linear.predict(x_test),
                         'logistic_probability': logistic.predict_proba(x_test)[:, 1]}, index=test.index)
