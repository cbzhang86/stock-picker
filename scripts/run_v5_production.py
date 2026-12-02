"""Run one auditable local V5 production cycle.

This wrapper is the supported Windows Task Scheduler entry point.  It never
places orders or sends messages.  A late same-day start is allowed and should
produce a clearly labelled reference briefing; a trading-day start before
14:45 is rejected so a missed prior trigger cannot masquerade as tail-session
output on the following morning.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import uuid
from datetime import date, datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.scheduler_receipts_v5 import successful_receipt, verify_briefing, write_receipt
from reports.short_delivery import HOST_BRIEFING_PREFIX
from scripts.daily_job import job_lock


DEFAULT_RECEIPTS = ROOT / 'data' / 'run_state' / 'v5_scheduler'
DEFAULT_LOGS = ROOT / 'data' / 'logs'


def _now():
    from core.trading_calendar import beijing_now
    return beijing_now().replace(tzinfo=None)


def _host_payload(stdout):
    records = [line[len(HOST_BRIEFING_PREFIX):] for line in stdout.splitlines()
               if line.startswith(HOST_BRIEFING_PREFIX)]
    if len(records) != 1:
        raise ValueError('交易日生产入口必须输出且只能输出一条 V5_HOST_BRIEFING')
    payload = json.loads(records[0])
    if not isinstance(payload, dict) or payload.get('version') != 1:
        raise ValueError('V5_HOST_BRIEFING 版本无效')
    return payload


def _text_output(value):
    if value is None:
        return ''
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else str(value)


def _write_run_log(path, command, stdout='', stderr=''):
    path.write_text('COMMAND ' + json.dumps(command, ensure_ascii=False) + '\nSTDOUT\n' +
                    _text_output(stdout) + '\nSTDERR\n' + _text_output(stderr), encoding='utf-8')


def run_production(*, root=ROOT, receipts_dir=DEFAULT_RECEIPTS, logs_dir=DEFAULT_LOGS,
                   scheduled_date=None, trigger='manual', timeout_seconds=1800, now_fn=_now):
    root, receipts_dir, logs_dir = Path(root), Path(receipts_dir), Path(logs_dir)
    now = now_fn()
    scheduled_date = scheduled_date or now.date()
    if scheduled_date != now.date():
        raise ValueError('生产运行只允许处理当前北京时间日期')
    run_id = str(uuid.uuid4())
    base = {'version': 1, 'run_id': run_id, 'scheduled_date': scheduled_date.isoformat(),
            'phase': 'started', 'outcome': None, 'trigger': trigger,
            'started_at_beijing': now.isoformat(), 'finished_at_beijing': None,
            'pid': os.getpid(), 'parent_pid': os.getppid(), 'hostname': socket.gethostname(),
            'exit_code': None, 'host_status': None, 'briefing_path': None,
            'briefing_sha256': None, 'reason': None, 'log_path': None}
    receipt_path = write_receipt(receipts_dir, base)
    lock_path = root / 'data' / 'cache' / 'v5_production_runner.lock'
    with job_lock(str(lock_path)) as acquired:
        if not acquired:
            final = {**base, 'phase': 'finished', 'outcome': 'locked', 'exit_code': 2,
                     'reason': 'another_production_runner_is_active',
                     'finished_at_beijing': now_fn().isoformat()}
            write_receipt(receipts_dir, final)
            return 2, final

        prior = successful_receipt(receipts_dir, scheduled_date)
        if prior and prior.get('run_id') != run_id:
            if prior.get('outcome') == 'briefing_ready':
                verify_briefing(prior)
            final = {**base, 'phase': 'finished', 'outcome': 'duplicate_suppressed', 'exit_code': 0,
                     'reason': f"already_completed:{prior['run_id']}",
                     'finished_at_beijing': now_fn().isoformat()}
            write_receipt(receipts_dir, final)
            return 0, final

        from core.trading_calendar import is_trading_day_readonly
        trading_day = is_trading_day_readonly(scheduled_date)
        if trading_day is None:
            final = {**base, 'phase': 'finished', 'outcome': 'calendar_unknown', 'exit_code': 3,
                     'reason': 'trading_calendar_unavailable',
                     'finished_at_beijing': now_fn().isoformat()}
            write_receipt(receipts_dir, final)
            return 3, final
        if trading_day and now.time() < time(14, 45):
            final = {**base, 'phase': 'finished', 'outcome': 'too_early', 'exit_code': 4,
                     'reason': 'trading_day_before_1445',
                     'finished_at_beijing': now_fn().isoformat()}
            write_receipt(receipts_dir, final)
            return 4, final

        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / f'v5_production_{scheduled_date:%Y%m%d}_{run_id}.log'
        command = [sys.executable, '-u', str(root / 'scripts' / 'daily_job.py'),
                   '--time-mode', 'auto', '--host-briefing', '--scheduled-date', scheduled_date.isoformat()]
        child_env = {**os.environ, 'PYTHONUTF8': '1', 'V5_SCHEDULER_TRIGGER': trigger,
                     'V5_SCHEDULER_RUN_ID': run_id,
                     'V5_SCHEDULED_DATE': scheduled_date.isoformat()}
        try:
            proc = subprocess.run(command, cwd=str(root), capture_output=True, text=True,
                                  encoding='utf-8', errors='replace', timeout=timeout_seconds,
                                  env=child_env)
            _write_run_log(log_path, command, proc.stdout, proc.stderr)
            if proc.returncode != 0:
                raise RuntimeError(f'daily_job_exit_{proc.returncode}')
            if trading_day:
                payload = _host_payload(proc.stdout)
                if payload.get('status') not in ('formal', 'reference'):
                    raise ValueError(f"没有可交付的本次简报: {payload.get('status')}")
                final = {**base, 'phase': 'finished', 'outcome': 'briefing_ready', 'exit_code': 0,
                         'host_status': payload['status'], 'briefing_path': payload.get('briefing_path'),
                         'briefing_sha256': payload.get('briefing_sha256'), 'reason': None,
                         'log_path': str(log_path.resolve()),
                         'finished_at_beijing': now_fn().isoformat()}
                verify_briefing(final)
            else:
                final = {**base, 'phase': 'finished', 'outcome': 'non_trading_complete', 'exit_code': 0,
                         'reason': 'calendar_non_trading_day', 'log_path': str(log_path.resolve()),
                         'finished_at_beijing': now_fn().isoformat()}
        except subprocess.TimeoutExpired as exc:
            log_error = None
            try:
                _write_run_log(log_path, command, exc.stdout, exc.stderr)
            except OSError as write_exc:
                log_error = f';log_write_failed:{write_exc}'
            final = {**base, 'phase': 'finished', 'outcome': 'timeout', 'exit_code': 124,
                     'reason': f'timeout_after_{timeout_seconds}s{log_error or ""}',
                     'log_path': str(log_path.resolve()) if log_error is None else None,
                     'finished_at_beijing': now_fn().isoformat()}
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            final = {**base, 'phase': 'finished', 'outcome': 'failed', 'exit_code': 1,
                     'reason': str(exc), 'log_path': str(log_path.resolve()),
                     'finished_at_beijing': now_fn().isoformat()}
        write_receipt(receipts_dir, final)
        return final['exit_code'], final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scheduled-date', type=date.fromisoformat)
    parser.add_argument('--trigger', default='manual')
    parser.add_argument('--timeout-seconds', type=int, default=1800)
    args = parser.parse_args()
    if args.timeout_seconds <= 0:
        parser.error('--timeout-seconds 必须为正数')
    code, receipt = run_production(scheduled_date=args.scheduled_date, trigger=args.trigger,
                                   timeout_seconds=args.timeout_seconds)
    print('V5_SCHEDULER_RESULT ' + json.dumps(receipt, ensure_ascii=False), flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main())
