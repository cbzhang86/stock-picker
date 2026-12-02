"""Durable receipts for the local V5 production scheduler.

The receipt store is deliberately separate from predictions.db.  It records
process orchestration only and must never be interpreted as a model or trade
result.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime
from pathlib import Path


RECEIPT_VERSION = 1
SUCCESS_OUTCOMES = frozenset({'briefing_ready', 'non_trading_complete'})
BRIEFING_OUTCOMES = frozenset({'briefing_ready', 'pre_schedule_briefing_ready'})


def receipt_path(directory, scheduled_date, run_id):
    day = date.fromisoformat(str(scheduled_date)).isoformat()
    if not run_id or any(ch not in '0123456789abcdef-' for ch in run_id.lower()):
        raise ValueError('run_id 无效')
    return Path(directory) / f'{day}_{run_id}.json'


def write_receipt(directory, receipt):
    """Atomically create or update one run receipt."""
    if receipt.get('version') != RECEIPT_VERSION:
        raise ValueError('调度回执版本无效')
    path = receipt_path(directory, receipt.get('scheduled_date'), receipt.get('run_id'))
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return path


def load_receipts(directory, scheduled_date=None):
    directory = Path(directory)
    pattern = f'{scheduled_date}_*.json' if scheduled_date else '*.json'
    rows, errors = [], []
    if not directory.exists():
        return rows, errors
    for path in sorted(directory.glob(pattern)):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or value.get('version') != RECEIPT_VERSION:
                raise ValueError('版本无效')
            date.fromisoformat(value['scheduled_date'])
            datetime.fromisoformat(value['started_at_beijing'])
            if value.get('finished_at_beijing'):
                datetime.fromisoformat(value['finished_at_beijing'])
            if receipt_path(directory, value['scheduled_date'], value['run_id']).resolve() != path.resolve():
                raise ValueError('文件名与内容不一致')
            rows.append({**value, '_path': str(path.resolve())})
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            errors.append({'path': str(path.resolve()), 'error': str(exc)})
    return rows, errors


def successful_receipt(directory, scheduled_date):
    rows, errors = load_receipts(directory, scheduled_date)
    if errors:
        raise ValueError('存在不可解析的调度回执，拒绝据此防重')
    completed = [row for row in rows if row.get('phase') == 'finished'
                 and row.get('exit_code') == 0 and row.get('outcome') in SUCCESS_OUTCOMES]
    return max(completed, key=lambda row: row.get('finished_at_beijing') or '') if completed else None


def verify_briefing(receipt):
    """Verify a briefing advertised by a finished scheduler receipt."""
    if receipt.get('outcome') not in BRIEFING_OUTCOMES:
        return None
    path_text, expected = receipt.get('briefing_path'), receipt.get('briefing_sha256')
    if not path_text or not expected:
        raise ValueError('简报回执缺少路径或摘要')
    path = Path(path_text).resolve(strict=True)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected:
        raise ValueError('简报文件摘要与调度回执不符')
    return path
