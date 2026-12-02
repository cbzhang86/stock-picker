"""User-session fallback scheduler for the V5 production runner.

Use this only when Windows Task Scheduler registration is unavailable.  It is
started from the current user's login Run key, holds a single-instance lock,
and invokes the production runner at or after 14:50 Beijing time.  It never
places orders or sends messages.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time as time_module
from datetime import datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.scheduler_receipts_v5 import load_receipts, successful_receipt
from scripts.daily_job import job_lock
from scripts.run_v5_production import run_production


RECEIPTS = ROOT / 'data' / 'run_state' / 'v5_scheduler'
LOGS = ROOT / 'data' / 'logs'
HEARTBEAT = ROOT / 'data' / 'run_state' / 'v5_scheduler_daemon.json'
ACCEPTANCE = ROOT / 'data' / 'run_state' / 'v5_acceptance_latest.json'
MAX_ATTEMPTS_PER_DAY = 3
RETRY_SECONDS = 120


def _now():
    from core.trading_calendar import beijing_now
    return beijing_now().replace(tzinfo=None)


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def scheduler_decision(now, receipts_dir=RECEIPTS):
    """Return (action, detail) for one daemon tick without changing state."""
    if now.time() < time(14, 50):
        return 'wait_for_window', None
    try:
        success = successful_receipt(receipts_dir, now.date())
    except ValueError as exc:
        return 'receipt_error', str(exc)
    if success:
        return 'already_complete', success['run_id']
    rows, errors = load_receipts(receipts_dir, now.date())
    if errors:
        return 'receipt_error', errors
    attempted = [row for row in rows if row.get('phase') == 'finished'
                 and row.get('outcome') not in
                 ('duplicate_suppressed', 'pre_schedule_briefing_ready')]
    if len(attempted) >= MAX_ATTEMPTS_PER_DAY:
        return 'attempts_exhausted', len(attempted)
    finished = [datetime.fromisoformat(row['finished_at_beijing']) for row in attempted
                if row.get('finished_at_beijing')]
    if finished:
        elapsed = (now - max(finished)).total_seconds()
        if elapsed < RETRY_SECONDS:
            return 'retry_wait', max(0, int(RETRY_SECONDS - elapsed))
    return 'run', len(attempted) + 1


def daemon_tick(now=None, *, root=ROOT, receipts_dir=RECEIPTS, logs_dir=LOGS,
                run_fn=run_production):
    now = now or _now()
    action, detail = scheduler_decision(now, receipts_dir)
    if action == 'run':
        code, receipt = run_fn(root=root, receipts_dir=receipts_dir, logs_dir=logs_dir,
                               scheduled_date=now.date(), trigger='user_session_daemon')
        return action, {'exit_code': code, 'run_id': receipt['run_id'], 'outcome': receipt['outcome']}
    return action, detail


def write_acceptance_snapshot(day, *, root=ROOT, receipts_dir=RECEIPTS,
                              path=ACCEPTANCE, audit_fn=None):
    """Audit the just-finished day; failure never converts a run to success."""
    if audit_fn is None:
        from scripts.audit_v5_production_acceptance import audit_production_acceptance
        audit_fn = audit_production_acceptance
    report = audit_fn(receipts_dir, Path(root) / 'data' / 'cache' / 'intraday_quotes_v5.db',
                      day, day, minimum_trading_days=1,
                      shadow_db=Path(root) / 'data' / 'cache' / 'tail_shadow_v5.db')
    _atomic_json(path, report)
    return {key: report.get(key) for key in
            ('reference_service_ready', 'formal_data_ready', 'model_ready', 'production_ready')}


def main():
    LOGS.mkdir(parents=True, exist_ok=True)
    log_path = LOGS / 'v5_scheduler_daemon.log'
    # daily_job is imported for its OS lock and configures root logging on
    # import.  Force the daemon's file handler so pythonw never loses its only
    # operational log to a non-existent console.
    logging.basicConfig(filename=log_path, level=logging.INFO, encoding='utf-8', force=True,
                        format='%(asctime)s %(levelname)s %(message)s')
    lock_path = ROOT / 'data' / 'cache' / 'v5_scheduler_daemon.lock'
    with job_lock(str(lock_path)) as acquired:
        if not acquired:
            logging.error('另一个 V5 用户会话调度守护进程正在运行')
            return 2
        logging.info('V5 用户会话调度守护进程启动 pid=%s parent_pid=%s', os.getpid(), os.getppid())
        while True:
            now = _now()
            try:
                action, detail = daemon_tick(now)
                if action == 'run':
                    try:
                        detail['acceptance'] = write_acceptance_snapshot(now.date())
                    except Exception as exc:
                        detail['acceptance_error'] = str(exc)
                        logging.exception('本次运行后的 V5 验收审计失败')
                _atomic_json(HEARTBEAT, {'version': 1, 'pid': os.getpid(),
                                         'checked_at_beijing': now.isoformat(),
                                         'action': action, 'detail': detail})
                if action in ('run', 'receipt_error', 'attempts_exhausted'):
                    logging.info('scheduler action=%s detail=%s', action, detail)
            except Exception:
                logging.exception('V5 调度循环异常；下个轮询周期继续')
            time_module.sleep(30)


if __name__ == '__main__':
    sys.exit(main())
