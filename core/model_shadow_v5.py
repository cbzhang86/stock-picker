"""Store genuine 14:50 G factor matrices for champion/challenger research."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime

import pandas as pd

from core.model_challengers_v5 import (
    FROZEN_G_WEIGHTS_V1,
    G_SPECS_V1,
    frozen_g_spec_hash,
    challenger_artifact_hash,
    score_elastic_net_artifact,
    score_g_specs,
)
from core.sqlite_read_snapshot import sqlite_read_snapshot


FEATURE_SPEC = {
    'version': 2,
    'signal': 'scheduled V5 decision-eligible tail snapshot completion time',
    'features': list(FROZEN_G_WEIGHTS_V1),
    'feature_values': 'production FactorLibrary 0-100 scores; unavailable values are null',
    'production_score': 'existing production G score after production risk adjustments',
    'research_scores': G_SPECS_V1,
    'challenger_scores': 'optional frozen proxy model; shadow-only and never used for production ranking',
    'warning': 'research capture only; no candidate model is authorized for production',
}


def feature_spec_hash():
    raw = json.dumps(FEATURE_SPEC, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _validated_rows(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError('模型影子因子行缺失')
    payload, seen = [], set()
    for rank, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError('模型影子因子行无效')
        code = str(row.get('code') or '').zfill(6)
        factors = row.get('factor_scores')
        score = row.get('score')
        if (not code.isdigit() or len(code) != 6 or code in seen or
                not isinstance(factors, dict)):
            raise ValueError('模型影子证券或因子无效')
        try:
            score = float(score)
        except (TypeError, ValueError):
            raise ValueError('生产 G 分数无效')
        if not math.isfinite(score):
            raise ValueError('生产 G 分数无效')
        clean = {}
        for feature in FROZEN_G_WEIGHTS_V1:
            value = factors.get(feature)
            if value is None:
                clean[feature] = None
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ValueError('模型影子因子含非法值')
            clean[feature] = value if math.isfinite(value) else None
        if all(value is None for value in clean.values()):
            raise ValueError('模型影子因子整行缺失')
        seen.add(code)
        payload.append({'code': code, 'rank': rank, 'production_score': score,
                        'features': clean})
    return payload


def record_model_shadow(db_path, rows, signal_time, *, scheduler_run_id,
                        challenger_artifact=None):
    if not isinstance(scheduler_run_id, str) or not scheduler_run_id.strip():
        raise ValueError('模型影子运行标识无效')
    signal = pd.Timestamp(signal_time)
    if pd.isna(signal) or signal.tzinfo is not None:
        raise ValueError('模型影子信号时间无效')
    payload = _validated_rows(rows)
    matrix = pd.DataFrame([row['features'] for row in payload],
                          index=[row['code'] for row in payload])
    g_scores = score_g_specs(matrix)
    if g_scores.isna().all(axis=None):
        raise ValueError('模型影子 G 消融评分全部缺失')
    spec_hash = feature_spec_hash()
    challenger_scores = pd.DataFrame(index=matrix.index)
    challenger_hash = challenger_json = None
    if challenger_artifact is not None:
        challenger_hash = challenger_artifact_hash(challenger_artifact)
        if challenger_artifact.get('artifact_hash') != challenger_hash:
            raise ValueError('模型影子挑战者工件摘要不一致')
        activation = ((challenger_artifact.get('metadata') or {})
                      .get('forward_activation_not_before'))
        if not activation or signal < pd.Timestamp(activation):
            raise ValueError('模型影子信号早于挑战者冻结生效时点')
        scored = score_elastic_net_artifact(matrix, challenger_artifact)
        challenger_scores[scored.name] = scored
        challenger_json = json.dumps(challenger_artifact, ensure_ascii=False,
                                     sort_keys=True, allow_nan=False)
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        allowed = {'model_shadow_runs_v5', 'model_shadow_features_v5'}
        if tables - allowed:
            raise ValueError('只能写入独立的模型影子数据库')
        conn.execute('''CREATE TABLE IF NOT EXISTS model_shadow_runs_v5 (
            scheduler_run_id TEXT PRIMARY KEY, signal_time TEXT NOT NULL,
            created_at TEXT NOT NULL, feature_spec_hash TEXT NOT NULL,
            feature_spec_json TEXT NOT NULL, g_spec_hash TEXT NOT NULL,
            challenger_spec_hash TEXT, challenger_spec_json TEXT,
            feature_rows INTEGER NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS model_shadow_features_v5 (
            scheduler_run_id TEXT NOT NULL, code TEXT NOT NULL, production_rank INTEGER NOT NULL,
            production_score REAL NOT NULL, features_json TEXT NOT NULL,
            g_scores_json TEXT NOT NULL, feature_available_at TEXT NOT NULL,
            challenger_scores_json TEXT NOT NULL,
            PRIMARY KEY(scheduler_run_id,code))''')
        run_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info(model_shadow_runs_v5)')}
        if 'challenger_spec_hash' not in run_columns:
            conn.execute('ALTER TABLE model_shadow_runs_v5 ADD COLUMN challenger_spec_hash TEXT')
        if 'challenger_spec_json' not in run_columns:
            conn.execute('ALTER TABLE model_shadow_runs_v5 ADD COLUMN challenger_spec_json TEXT')
        feature_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info(model_shadow_features_v5)')}
        if 'challenger_scores_json' not in feature_columns:
            conn.execute("ALTER TABLE model_shadow_features_v5 ADD COLUMN "
                         "challenger_scores_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute('''INSERT INTO model_shadow_runs_v5 (
                         scheduler_run_id,signal_time,created_at,feature_spec_hash,
                         feature_spec_json,g_spec_hash,challenger_spec_hash,
                         challenger_spec_json,feature_rows)
                        VALUES (?,?,?,?,?,?,?,?,?)''',
                     (scheduler_run_id, signal.isoformat(), datetime.now().isoformat(),
                      spec_hash, json.dumps(FEATURE_SPEC, ensure_ascii=False, sort_keys=True),
                      frozen_g_spec_hash(), challenger_hash, challenger_json,
                      len(payload)))
        records = []
        for row in payload:
            scores = {name: (None if pd.isna(g_scores.at[row['code'], name]) else
                             float(g_scores.at[row['code'], name]))
                      for name in g_scores}
            candidate_scores = {
                name: float(challenger_scores.at[row['code'], name])
                for name in challenger_scores}
            records.append((scheduler_run_id, row['code'], row['rank'],
                            row['production_score'],
                            json.dumps(row['features'], ensure_ascii=False, sort_keys=True,
                                       allow_nan=False),
                            json.dumps(scores, ensure_ascii=False, sort_keys=True,
                                       allow_nan=False), signal.isoformat(),
                            json.dumps(candidate_scores, ensure_ascii=False,
                                       sort_keys=True, allow_nan=False)))
        conn.executemany('''INSERT INTO model_shadow_features_v5 (
                            scheduler_run_id,code,production_rank,production_score,
                            features_json,g_scores_json,feature_available_at,
                            challenger_scores_json)
                           VALUES (?,?,?,?,?,?,?,?)''', records)
    return {'feature_rows': len(payload), 'feature_spec_hash': spec_hash,
            'g_spec_hash': frozen_g_spec_hash(),
            'challenger_models': list(challenger_scores)}


def audit_model_shadow(db_path, scheduler_run_id):
    reasons = []
    with sqlite_read_snapshot(db_path, missing_as_sqlite_error=True) as conn:
        run = conn.execute('''SELECT signal_time,feature_spec_hash,feature_spec_json,
                              g_spec_hash,challenger_spec_hash,
                              challenger_spec_json,feature_rows FROM model_shadow_runs_v5
                              WHERE scheduler_run_id=?''', (scheduler_run_id,)).fetchone()
        rows = conn.execute('''SELECT code,production_rank,production_score,features_json,
                               g_scores_json,challenger_scores_json,feature_available_at
                               FROM model_shadow_features_v5 WHERE scheduler_run_id=?
                               ORDER BY production_rank''', (scheduler_run_id,)).fetchall()
    if run is None:
        return {'status': 'missing', 'reasons': ['模型影子运行不存在']}
    try:
        spec = json.loads(run[2])
        if run[1] != feature_spec_hash() or spec != FEATURE_SPEC:
            reasons.append('模型影子特征规范摘要不一致')
        if run[3] != frozen_g_spec_hash():
            reasons.append('冻结 G 规范摘要不一致')
        signal = pd.Timestamp(run[0])
        if pd.isna(signal) or signal.tzinfo is not None:
            reasons.append('模型影子信号时间无效')
        if int(run[6]) != len(rows) or not rows:
            reasons.append('模型影子行数不一致')
        challenger = json.loads(run[5]) if run[5] else None
        if ((challenger is None) != (run[4] is None) or
                (challenger is not None and
                 challenger_artifact_hash(challenger) != run[4])):
            reasons.append('模型影子挑战者规范摘要不一致')
        decoded = []
        ranks = []
        for code, rank, production_score, features_json, scores_json, candidate_json, available_at in rows:
            features, scores = json.loads(features_json), json.loads(scores_json)
            decoded.append(features)
            ranks.append(rank)
            if (not math.isfinite(float(production_score)) or
                    pd.Timestamp(available_at) != signal):
                reasons.append(f'{code} 模型影子分数或可用时间无效')
            if set(scores) != set(G_SPECS_V1):
                reasons.append(f'{code} G 消融模型集合不一致')
        if ranks != list(range(1, len(rows) + 1)):
            reasons.append('模型影子生产排名不连续')
        matrix = pd.DataFrame(decoded, index=[row[0] for row in rows])
        replay = score_g_specs(matrix)
        for index, row in enumerate(rows):
            stored = json.loads(row[4])
            for model_id in replay:
                actual, expected = replay.iloc[index][model_id], stored.get(model_id)
                if ((pd.isna(actual) and expected is not None) or
                        (not pd.isna(actual) and (expected is None or
                         not math.isclose(float(actual), float(expected), rel_tol=0, abs_tol=1e-12)))):
                    reasons.append(f'{row[0]} {model_id} 重放不一致')
        candidate_models = []
        if challenger is not None:
            activation = ((challenger.get('metadata') or {})
                          .get('forward_activation_not_before'))
            if not activation or signal < pd.Timestamp(activation):
                reasons.append('模型影子挑战者早于冻结生效时点')
            candidate_replay = score_elastic_net_artifact(matrix, challenger)
            candidate_models = [candidate_replay.name]
            for index, row in enumerate(rows):
                stored = json.loads(row[5])
                if (set(stored) != {candidate_replay.name} or
                        not math.isclose(float(stored[candidate_replay.name]),
                                         float(candidate_replay.iloc[index]),
                                         rel_tol=0, abs_tol=1e-12)):
                    reasons.append(f'{row[0]} {candidate_replay.name} 重放不一致')
        elif any(json.loads(row[5]) for row in rows):
            reasons.append('模型影子存在无规范的挑战者分数')
    except Exception as exc:
        reasons.append('模型影子审计失败: ' + str(exc))
    return {'status': 'verified' if not reasons else 'invalid',
            'reasons': reasons, 'feature_rows': len(rows),
            'challenger_models': candidate_models if 'candidate_models' in locals() else []}
