"""User-session fallback scheduler for the V5 production runner.

Use this only when Windows Task Scheduler registration is unavailable.  It is
started from the current user's login Run key, holds a single-instance lock,
prewarms the current stock universe before the tail session, and invokes the
production runner at or after 14:50 Beijing time.  It never places orders or
sends messages.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time as time_module
from datetime import datetime, time, timedelta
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
MODEL_EVIDENCE = ROOT / 'data' / 'run_state' / 'v5_model_release_evidence.json'
PREWARM_STATE = ROOT / 'data' / 'run_state' / 'v5_universe_prewarm.json'
MAX_ATTEMPTS_PER_DAY = 3
RETRY_SECONDS = 120
PREWARM_START = time(14, 25)
PREWARM_END = time(14, 45)
MAX_PREWARM_ATTEMPTS = 2
ACCEPTANCE_TRADING_DAYS = 5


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


def _load_prewarm_state(path, day):
    path = Path(path)
    if not path.is_file():
        return {'date': day.isoformat(), 'attempts': 0, 'success': False,
                'finished_at_beijing': None}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'预热状态不可读: {exc}') from exc
    if not isinstance(value, dict):
        raise ValueError('预热状态格式无效')
    if value.get('date') != day.isoformat():
        return {'date': day.isoformat(), 'attempts': 0, 'success': False,
                'finished_at_beijing': None}
    attempts = value.get('attempts')
    if (isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0 or
            not isinstance(value.get('success'), bool)):
        raise ValueError('预热状态字段无效')
    return value


def _fresh_universe(root, now):
    from core.v5_universe_cache import read_universe
    return read_universe(Path(root) / 'data' / 'cache' / 'universe_v5.db', as_of=now)


def prewarm_decision(now, *, root=ROOT, state_path=PREWARM_STATE,
                     trading_day_fn=None, calendar_hint_fn=None,
                     universe_fn=_fresh_universe):
    """Return one bounded prewarm action before 14:50 without changing state."""
    if not PREWARM_START <= now.time() < PREWARM_END:
        return None, None
    if trading_day_fn is None:
        from core.trading_calendar import cached_trading_day_hint, is_trading_day_readonly
        trading_day_fn = is_trading_day_readonly
        calendar_hint_fn = calendar_hint_fn or cached_trading_day_hint
    state = trading_day_fn(now.date())
    if state is None and calendar_hint_fn is not None and calendar_hint_fn(now.date()) is True:
        state = True
    if state is not True:
        return 'prewarm_not_trading_day' if state is False else 'prewarm_calendar_unknown', None
    try:
        fresh = universe_fn(root, now)
        if fresh:
            return 'prewarm_complete', fresh['snapshot_id']
        saved = _load_prewarm_state(state_path, now.date())
    except Exception as exc:
        return 'prewarm_state_error', str(exc)
    if saved.get('success'):
        return 'prewarm_state_error', '预热状态声称成功但股票池快照不可用'
    attempts = saved['attempts']
    if attempts >= MAX_PREWARM_ATTEMPTS:
        return 'prewarm_attempts_exhausted', attempts
    finished = saved.get('finished_at_beijing')
    if finished:
        try:
            elapsed = (now - datetime.fromisoformat(finished)).total_seconds()
        except (TypeError, ValueError):
            return 'prewarm_state_error', '预热完成时间无效'
        if elapsed < RETRY_SECONDS:
            return 'prewarm_retry_wait', max(0, int(RETRY_SECONDS - elapsed))
    return 'prewarm_run', attempts + 1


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
                run_fn=run_production, prewarm_state=PREWARM_STATE,
                prewarm_fn=None, universe_fn=_fresh_universe, trading_day_fn=None,
                calendar_hint_fn=None, now_fn=_now):
    now = now or now_fn()
    prewarm_action, prewarm_detail = prewarm_decision(
        now, root=root, state_path=prewarm_state, trading_day_fn=trading_day_fn,
        calendar_hint_fn=calendar_hint_fn, universe_fn=universe_fn)
    if prewarm_action == 'prewarm_run':
        if prewarm_fn is None:
            from scripts.v5_shadow_job import run_job
            prewarm_fn = lambda: run_job('universe', root=root, timeout_seconds=180)
        code = prewarm_fn()
        checked = now_fn()
        try:
            fresh = universe_fn(root, checked)
        except Exception as exc:
            fresh, reason = None, str(exc)
        else:
            reason = None if fresh else '预热结束后没有可用的当日股票池快照'
        saved = {'version': 1, 'date': now.date().isoformat(),
                 'attempts': prewarm_detail, 'success': bool(code == 0 and fresh),
                 'finished_at_beijing': checked.isoformat(), 'exit_code': code,
                 'snapshot_id': fresh['snapshot_id'] if fresh else None,
                 'reason': reason if code == 0 else f'prewarm_exit_{code}'}
        _atomic_json(prewarm_state, saved)
        return 'prewarm', saved
    if prewarm_action is not None:
        return prewarm_action, prewarm_detail
    action, detail = scheduler_decision(now, receipts_dir)
    if action == 'run':
        code, receipt = run_fn(root=root, receipts_dir=receipts_dir, logs_dir=logs_dir,
                               scheduled_date=now.date(), trigger='user_session_daemon')
        return action, {'exit_code': code, 'run_id': receipt['run_id'], 'outcome': receipt['outcome']}
    return action, detail


def write_acceptance_snapshot(day, *, root=ROOT, receipts_dir=RECEIPTS,
                              path=ACCEPTANCE, model_evidence_path=None,
                              trading_day_fn=None, audit_fn=None):
    """Audit the rolling production period; failure never converts a run to success."""
    if audit_fn is None:
        from scripts.audit_v5_production_acceptance import audit_production_acceptance
        audit_fn = audit_production_acceptance
    receipts, errors = load_receipts(receipts_dir)
    if errors:
        details = '; '.join(f"{row.get('path', '?')}: {row.get('error', '未知错误')}"
                            for row in errors)
        raise ValueError('调度回执不可解析: ' + details)
    completed_days = [datetime.fromisoformat(row['scheduled_date']).date() for row in receipts
                      if row.get('phase') == 'finished' and row.get('outcome') == 'briefing_ready'
                      and row.get('exit_code') == 0 and row.get('scheduled_date')
                      and row['scheduled_date'] <= day.isoformat()]
    evidence_start = min(completed_days) if completed_days else day
    if trading_day_fn is None:
        from core.trading_calendar import is_trading_day_readonly
        trading_day_fn = is_trading_day_readonly
    cursor, recent = day, []
    while cursor >= evidence_start and len(recent) < ACCEPTANCE_TRADING_DAYS:
        state = trading_day_fn(cursor)
        if state is True:
            recent.append(cursor)
        elif state is not False:
            # Preserve the full observed period so the acceptance audit reports
            # the unknown day instead of silently stepping around it.
            recent = []
            break
        cursor -= timedelta(days=1)
    start = min(recent) if len(recent) == ACCEPTANCE_TRADING_DAYS else evidence_start
    if model_evidence_path is None:
        model_evidence_path = Path(root) / 'data' / 'run_state' / MODEL_EVIDENCE.name
    report = audit_fn(receipts_dir, Path(root) / 'data' / 'cache' / 'intraday_quotes_v5.db',
                      start, day, minimum_trading_days=ACCEPTANCE_TRADING_DAYS,
                      model_evidence_path=model_evidence_path,
                      shadow_db=Path(root) / 'data' / 'cache' / 'tail_shadow_v5.db',
                      shadow_start=evidence_start, trading_day_fn=trading_day_fn)
    _atomic_json(path, report)
    return {key: report.get(key) for key in
            ('reference_service_ready', 'formal_data_ready', 'model_ready', 'production_ready')}


def acceptance_snapshot_needed(action, day, path=ACCEPTANCE):
    """Recover a missing post-run audit once, without rewriting a current report."""
    if action == 'run':
        return True
    if action != 'already_complete':
        return False
    try:
        report = json.loads(Path(path).read_text(encoding='utf-8'))
        rows = report['scheduler']['days']
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return True
    if (not isinstance(report, dict) or report.get('version') != 1 or
            report.get('end') != day.isoformat() or not isinstance(rows, list)):
        return True
    matching = [row for row in rows if isinstance(row, dict) and
                row.get('date') == day.isoformat()]
    return not (len(matching) == 1 and
                type(matching[0].get('briefing_successes')) is int and
                matching[0]['briefing_successes'] >= 1)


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
                if acceptance_snapshot_needed(action, now.date()):
                    try:
                        summary = write_acceptance_snapshot(now.date())
                        if action == 'run':
                            detail['acceptance'] = summary
                        else:
                            detail = {'run_id': detail, 'acceptance': summary,
                                      'acceptance_recovered': True}
                    except Exception as exc:
                        if action == 'run':
                            detail['acceptance_error'] = str(exc)
                        else:
                            detail = {'run_id': detail, 'acceptance_error': str(exc),
                                      'acceptance_recovered': True}
                        logging.exception('V5 验收审计写入失败')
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
