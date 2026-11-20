"""Point-in-time price features for exploratory trend/reversal research."""
import math
import pandas as pd


def tail_price_features(bars, as_of, minutes=30, max_age_seconds=120):
    """Compute a same-day trailing return using only completed available bars.

    `bar_end` is the end of the bar and `available_at` its observed arrival.
    Insufficient history returns None; missing or invalid data are never filled.
    """
    required = {'bar_end', 'available_at', 'close'}
    if not required <= set(bars.columns) or minutes <= 0:
        raise ValueError('分钟行情字段或窗口无效')
    as_of = pd.Timestamp(as_of)
    frame = bars.copy()
    frame['bar_end'] = pd.to_datetime(frame['bar_end'], errors='coerce')
    frame['available_at'] = pd.to_datetime(frame['available_at'], errors='coerce')
    if frame[['bar_end', 'available_at']].isna().any().any() or (frame['available_at'] < frame['bar_end']).any():
        raise ValueError('分钟线时间不可验证')
    frame = frame[(frame['bar_end'] <= as_of) & (frame['available_at'] <= as_of) &
                  (frame['bar_end'] >= as_of - pd.Timedelta(minutes=minutes)) &
                  (frame['bar_end'].dt.date == as_of.date())].sort_values('bar_end')
    if len(frame) < 2 or frame['bar_end'].duplicated().any():
        return None
    if (as_of - frame['bar_end'].iloc[-1]).total_seconds() > max_age_seconds:
        return None
    if (frame['bar_end'].iloc[0] - (as_of - pd.Timedelta(minutes=minutes))).total_seconds() > max_age_seconds:
        return None
    closes = pd.to_numeric(frame['close'], errors='coerce')
    if closes.isna().any() or not all(math.isfinite(x) and x > 0 for x in closes):
        return None
    ret = float(closes.iloc[-1] / closes.iloc[0] - 1)
    return {'trend_return': ret, 'reversal_return': -ret,
            'observations': len(frame),
            'first_bar_end': frame['bar_end'].iloc[0],
            'last_bar_end': frame['bar_end'].iloc[-1],
            'latest_available_at': frame['available_at'].max()}


def tail_quote_features(quotes, as_of, minutes=30, max_age_seconds=120):
    """Use recorded source/receipt timestamps as observations, not minute bars."""
    if not {'code', 'source', 'source_time', 'received_at', 'price'} <= set(quotes.columns):
        raise ValueError('行情缺少证券、来源或双时间戳')
    if (quotes['code'].isna().any() or quotes['code'].astype(str).nunique() != 1 or
            quotes['source'].isna().any() or quotes['source'].astype(str).nunique() != 1 or
            not quotes['source'].astype(str).str.strip().ne('').all()):
        raise ValueError('尾盘特征只能使用单一证券和单一数据来源')
    observations = pd.DataFrame({
        'bar_end': pd.to_datetime(quotes['source_time'], format='%Y%m%d%H%M%S', errors='coerce'),
        'available_at': pd.to_datetime(quotes['received_at'], errors='coerce'),
        'close': quotes['price'],
    })
    # Repeated retrieval of one source quote is one observation; preserve the
    # first availability, never revise an earlier observation with later data.
    observations = observations.sort_values('available_at').drop_duplicates('bar_end', keep='first')
    result = tail_price_features(observations, as_of, minutes, max_age_seconds)
    if result is None:
        return None
    result['first_observation_time'] = result.pop('first_bar_end')
    result['last_observation_time'] = result.pop('last_bar_end')
    return result


def same_time_amount_deviation(quotes, as_of, history_dates, *, min_history=30, max_age_seconds=120):
    """Compare current cumulative CNY turnover with prior same-time snapshots.

    Missing historical days are not filled. `history_dates` must come from a
    separately verified exchange calendar; snapshot timestamps are Beijing time.
    """
    import numpy as np
    required = {'code', 'source_time', 'received_at', 'amount', 'source', 'amount_unit'}
    if not required <= set(quotes.columns) or min_history < 1:
        raise ValueError('同时间成交额需要来源、单位及双时间戳')
    at = pd.Timestamp(as_of)
    if at.tzinfo is not None or max_age_seconds <= 0:
        raise ValueError('需要无时区北京时间及正的时效阈值')
    history = [pd.Timestamp(d).date() for d in history_dates]
    if len(history) != len(set(history)) or any(day >= at.date() for day in history):
        raise ValueError('历史交易日必须唯一且早于决策日')
    df = quotes.copy()
    if df['code'].isna().any() or df['code'].astype(str).nunique() != 1:
        raise ValueError('每次只能计算一个可验证证券的历史')
    df['source_at'] = pd.to_datetime(df['source_time'], format='%Y%m%d%H%M%S', errors='coerce')
    df['received_at'] = pd.to_datetime(df['received_at'], errors='coerce')
    df['amount'] = pd.to_numeric(df['amount'], errors='coerce')
    if df[['source_at', 'received_at']].isna().any().any():
        raise ValueError('行情时间不可验证')
    if (df['source_at'] > df['received_at']).any():
        raise ValueError('源时间晚于接收时间')
    df = df[(df['source'] == 'tencent_quote') & (df['amount_unit'] == 'CNY_from_10000_CNY') &
            (df['received_at'] <= at) & (df['source_at'].dt.date == df['received_at'].dt.date) &
            (df['source_at'].dt.date.isin(set(history) | {at.date()}))]
    if df.empty:
        return None
    cutoff = at - at.normalize()
    source_clock = df['source_at'] - df['source_at'].dt.normalize()
    received_clock = df['received_at'] - df['received_at'].dt.normalize()
    df = df[(source_clock <= cutoff) & (received_clock <= cutoff) &
            (cutoff - source_clock <= pd.Timedelta(seconds=max_age_seconds))]
    df = df[df['amount'].map(lambda x: bool(np.isfinite(x) and x > 0))]
    if df.empty:
        return None
    if df.duplicated(['source_at', 'received_at']).any():
        raise ValueError('同一证券存在重复的源时间与接收时间')
    df = df.sort_values(['source_at', 'received_at'])
    df['day'] = df['source_at'].dt.date
    last = df.groupby('day', sort=False).tail(1).set_index('day')
    if at.date() not in last.index:
        return None
    historic = last[last.index.isin(history)]
    if len(historic) < min_history:
        return None
    baseline = float(np.median(np.log1p(historic['amount'].astype(float))))
    current = float(np.log1p(float(last.loc[at.date(), 'amount'])))
    return {'deviation': current - baseline, 'history_days': len(historic),
            'current_source_at': last.loc[at.date(), 'source_at'],
            'current_received_at': last.loc[at.date(), 'received_at']}
