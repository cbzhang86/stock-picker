"""Forward-only splits with label-overlap purging.

Timestamps include the label's final observation and its actual availability;
callers are responsible for point-in-time feature construction and provenance.
"""
import pandas as pd


def forward_prediction_split(frame, train_end, test_start, test_end):
    """Return mature training cohorts and all test-period feature rows.

    Test predictions do not depend on future exits or label availability.
    Incomplete supplied training cohorts are removed as a whole by signal day.
    The caller must supply the full cohort; missing rows cannot be detected.
    """
    if not {'signal_time', 'label_end', 'label_available_at'} <= set(frame.columns):
        raise ValueError('需要信号、标签结束及标签可用时间')
    train_end, test_start, test_end = map(pd.Timestamp, (train_end, test_start, test_end))
    if any(pd.isna(x) or x.tzinfo is not None for x in (train_end, test_start, test_end)) or not train_end <= test_start < test_end:
        raise ValueError('时间边界无效')
    times = {}
    for name in ('signal_time', 'label_end', 'label_available_at'):
        converted = pd.to_datetime(frame[name], errors='coerce')
        if (frame[name].notna() & converted.isna()).any():
            raise ValueError('时间格式无效')
        times[name] = converted
    start, end, available = (times[x] for x in ('signal_time', 'label_end', 'label_available_at'))
    if (start.isna().any() or (end.isna() != available.isna()).any() or
            (end < start).any() or (available < end).any()):
        raise ValueError('标签时间缺失或顺序无效')
    training = start < train_end
    immature = end.isna() | (available >= train_end)
    if 'net_return' in frame:
        immature |= pd.to_numeric(frame['net_return'], errors='coerce').isna()
    incomplete_days = set(start[training & immature].dt.normalize())
    train = frame.loc[training & ~start.dt.normalize().isin(incomplete_days)].copy()
    test = frame.loc[(start >= test_start) & (start < test_end)].copy()
    if train.empty or test.empty:
        raise ValueError('切分后训练或预测样本为空')
    return train, test


def forward_split(frame, train_end, test_start, test_end):
    """Return train/test frames; labels must be available before each cutoff.

    train_end, test_start and test_end are exclusive, inclusive, exclusive.
    The gap between train_end and test_start is the forward embargo interval.
    If any supplied signal on a date has not matured by its cutoff, the
    entire date is excluded to avoid selecting only quickly closed trades.
    The caller must provide the complete cohort for this check to work.
    """
    if not {'signal_time', 'label_end', 'label_available_at'} <= set(frame.columns):
        raise ValueError('需要信号、标签结束及标签可用时间')
    train_end, test_start, test_end = map(pd.Timestamp, (train_end, test_start, test_end))
    if not train_end <= test_start < test_end:
        raise ValueError('时间边界无效')
    start = pd.to_datetime(frame['signal_time'], errors='coerce')
    end = pd.to_datetime(frame['label_end'], errors='coerce')
    available = pd.to_datetime(frame['label_available_at'], errors='coerce')
    if (start.isna().any() or end.isna().any() or available.isna().any() or
            (end < start).any() or (available < end).any()):
        raise ValueError('标签时间缺失或顺序无效')
    days = start.dt.normalize()
    train_window = start < train_end
    test_window = (start >= test_start) & (start < test_end)
    missing_return = pd.Series(False, index=frame.index)
    if 'net_return' in frame:
        returns = pd.to_numeric(frame['net_return'], errors='coerce')
        missing_return = returns.isna() | returns.isin([float('inf'), float('-inf')])
    incomplete_train = set(days[train_window & ((available >= train_end) | missing_return)])
    incomplete_test = set(days[test_window & ((available >= test_end) | missing_return)])
    train = frame.loc[train_window & ~days.isin(incomplete_train)].copy()
    test = frame.loc[test_window & ~days.isin(incomplete_test)].copy()
    if train.empty or test.empty:
        raise ValueError('切分后训练或测试样本为空')
    return train, test


def walk_forward(frame, folds):
    """Yield expanding-train folds with nonoverlapping forward test windows.

    Each fold is (train_end, test_start, test_end); caller chooses dates before
    model selection. Later train windows can include earlier test observations.
    """
    previous_end = None
    previous_train_end = None
    for train_end, test_start, test_end in folds:
        start, end = pd.Timestamp(test_start), pd.Timestamp(test_end)
        if previous_end is not None and start < previous_end:
            raise ValueError('样本外测试窗口重叠或倒序')
        if previous_train_end is not None and pd.Timestamp(train_end) < previous_train_end:
            raise ValueError('滚动训练截止时间不能倒退')
        train, test = forward_split(frame, train_end, start, end)
        previous_end = end
        previous_train_end = pd.Timestamp(train_end)
        yield train, test


def train_validation_test_split(frame, *, train_end, validation_start, validation_end,
                                test_start, test_end):
    """Return chronological splits with fully observed labels and embargo gaps.

    All end bounds are exclusive. Selection must use validation only; the
    final test must remain untouched until the choices have been frozen.
    """
    boundaries = list(map(pd.Timestamp, (train_end, validation_start, validation_end, test_start, test_end)))
    tr_end, va_start, va_end, te_start, te_end = boundaries
    if not tr_end <= va_start < va_end <= te_start < te_end:
        raise ValueError('训练、验证与测试边界无效')
    train, validation = forward_split(frame, tr_end, va_start, va_end)
    _, test = forward_split(frame, va_end, te_start, te_end)
    return train, validation, test
