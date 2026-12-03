"""Pre-registered tail-session shadow scores; never publishes recommendations."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime

import numpy as np
import pandas as pd

from core.equal_weight_baseline_v5 import score_equal_weight
from core.risk_filter import RiskFilter


MODEL_SPECS = {
    'tail_trend_equal_v2': {'pct_chg': 1, 'close_position': 1},
    'tail_reversal_equal_v2': {'pct_chg': -1, 'close_position': -1},
}
FEATURE_SPEC = {
    'version': 2,
    'factors': {
        'pct_chg': 'Tencent cumulative percent change at the recorded snapshot',
        'close_position': '(price-low)/(high-low), missing when high<=low',
    },
    'eligibility': (
        'positive price, amount, bid1_price and ask1_price; exclude names containing '
        'ST or 退; exclude pct_chg at or beyond the production risk-filter proxies '
        '(>=98% of the board upper limit or <=-95% of the board lower limit)'
    ),
    'eligibility_limitations': (
        'listing age is unavailable in the point-in-time quote snapshot and is not inferred'
    ),
    'scoring': 'within-snapshot average percentile rank; average ties; complete factors only',
    'evaluation': {
        'portfolio_top_n': 5,
        'entry_reference': 'same-run 14:50 snapshot ask1_price',
        'exit_reference': 'strict next trading-day same-tail snapshot bid1_price',
        'minimum_independent_oos_days': 60,
        'release_metric': 'cost-inclusive ledger net expectancy and paired baseline CI',
        'proxy_warning': 'quote-side gross return is never release evidence',
    },
    'models': MODEL_SPECS,
}


def feature_spec_digest(spec):
    if not isinstance(spec, dict):
        raise ValueError('影子评分规范无效')
    raw = json.dumps(spec, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def feature_spec_hash():
    return feature_spec_digest(FEATURE_SPEC)


def score_frame_from_spec(frame, signal_time, spec):
    """Recompute a stored versioned specification from one genuine quote frame."""
    if not isinstance(spec, dict) or spec.get('version') not in (1, 2):
        raise ValueError('影子评分规范版本无效')
    directions_by_model = spec.get('models')
    if (not isinstance(directions_by_model, dict) or not directions_by_model or
            any(not isinstance(model, str) or not model or not isinstance(directions, dict) or
                set(directions) != {'pct_chg', 'close_position'} or
                any(value not in (-1, 1) for value in directions.values())
                for model, directions in directions_by_model.items())):
        raise ValueError('影子评分模型规范无效')
    required = {'code', 'price', 'high', 'low', 'pct_chg', 'amount',
                'quote_received_at', 'ask1_price', 'bid1_price'}
    if spec['version'] >= 2:
        required.add('name')
    if frame is None or frame.empty or not required <= set(frame.columns):
        raise ValueError('影子评分缺少盘中字段')
    signal_time = pd.Timestamp(signal_time)
    if pd.isna(signal_time) or signal_time.tzinfo is not None:
        raise ValueError('影子评分信号时间无效')
    panel = frame.copy()
    panel['code'] = panel['code'].astype(str).str.zfill(6)
    available = pd.to_datetime(panel['quote_received_at'], errors='coerce')
    price = pd.to_numeric(panel['price'], errors='coerce')
    high = pd.to_numeric(panel['high'], errors='coerce')
    low = pd.to_numeric(panel['low'], errors='coerce')
    amount = pd.to_numeric(panel['amount'], errors='coerce')
    ask = pd.to_numeric(panel['ask1_price'], errors='coerce')
    bid = pd.to_numeric(panel['bid1_price'], errors='coerce')
    if (panel['code'].duplicated().any() or available.isna().any() or
            (available > signal_time).any() or
            (available.dt.date != signal_time.date()).any()):
        raise ValueError('影子评分证券或特征可用时间无效')
    width = high - low
    panel['close_position'] = ((price - low) / width).where(width > 0)
    panel['pct_chg'] = pd.to_numeric(panel['pct_chg'], errors='coerce')
    panel['signal_time'] = signal_time
    panel['feature_available_at'] = available
    tradable_reference = (price > 0) & (amount > 0) & (ask > 0) & (bid > 0)
    if spec['version'] >= 2:
        names = panel['name'].fillna('').astype(str).str.upper()
        board_limit = panel['code'].map(RiskFilter.get_board_limit)
        pct_chg = panel['pct_chg']
        risk_warning = names.str.contains('ST', regex=False) | names.str.contains('退', regex=False)
        price_limit = (pct_chg >= board_limit * 0.98) | (pct_chg <= board_limit * -0.95)
        tradable_reference &= ~risk_warning & ~price_limit
    panel = panel.loc[tradable_reference].copy()
    if panel.empty:
        raise ValueError('影子评分没有具备双边报价的证券')
    rows = []
    for model_id, directions in directions_by_model.items():
        scores = score_equal_weight(panel, directions)
        valid = scores.dropna().sort_values(ascending=False, kind='mergesort')
        for rank, (index, score) in enumerate(valid.items(), 1):
            value = float(score)
            if not math.isfinite(value):
                continue
            rows.append((model_id, str(panel.at[index, 'code']), rank, value,
                         signal_time.isoformat(), available.at[index].isoformat()))
    if not rows:
        raise ValueError('影子评分因子覆盖不足')
    return panel, rows


def _score_frame(frame, signal_time):
    return score_frame_from_spec(frame, signal_time, FEATURE_SPEC)


def record_tail_shadow(db_path, frame, signal_time, *, scheduler_run_id,
                       snapshot_received_at):
    """Persist full cross-sectional scores before any T+1 label exists."""
    if (not isinstance(scheduler_run_id, str) or not scheduler_run_id.strip() or
            not isinstance(snapshot_received_at, datetime) or snapshot_received_at.tzinfo is not None or
            pd.Timestamp(signal_time) != pd.Timestamp(snapshot_received_at)):
        raise ValueError('影子评分运行标识或快照时间无效')
    panel, rows = _score_frame(frame, signal_time)
    spec_hash = feature_spec_hash()
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'tail_shadow_runs_v5', 'tail_shadow_scores_v5'}:
            raise ValueError('只能写入独立的尾盘影子评分数据库')
        conn.execute('''CREATE TABLE IF NOT EXISTS tail_shadow_runs_v5 (
            scheduler_run_id TEXT PRIMARY KEY, snapshot_received_at TEXT NOT NULL,
            created_at TEXT NOT NULL, feature_spec_hash TEXT NOT NULL,
            feature_spec_json TEXT NOT NULL,
            input_rows INTEGER NOT NULL, scored_rows INTEGER NOT NULL,
            model_count INTEGER NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS tail_shadow_scores_v5 (
            scheduler_run_id TEXT NOT NULL, model_id TEXT NOT NULL, code TEXT NOT NULL,
            rank INTEGER NOT NULL, score REAL NOT NULL, signal_time TEXT NOT NULL,
            feature_available_at TEXT NOT NULL,
            PRIMARY KEY(scheduler_run_id,model_id,code))''')
        scored_codes = len({row[1] for row in rows})
        conn.execute('INSERT INTO tail_shadow_runs_v5 VALUES (?,?,?,?,?,?,?,?)',
                     (scheduler_run_id, snapshot_received_at.isoformat(),
                      datetime.now().isoformat(), spec_hash,
                      json.dumps(FEATURE_SPEC, ensure_ascii=False, sort_keys=True),
                      len(panel), scored_codes,
                      len(MODEL_SPECS)))
        conn.executemany('''INSERT INTO tail_shadow_scores_v5
            (scheduler_run_id,model_id,code,rank,score,signal_time,feature_available_at)
            VALUES (?,?,?,?,?,?,?)''',
            [(scheduler_run_id, *row) for row in rows])
    return {'models': len(MODEL_SPECS), 'scored_codes': scored_codes,
            'score_rows': len(rows), 'feature_spec_hash': spec_hash}
