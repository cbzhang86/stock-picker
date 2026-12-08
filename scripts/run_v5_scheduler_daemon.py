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
import subprocess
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
KLINE_PREWARM_STATE = ROOT / 'data' / 'run_state' / 'v5_kline_prewarm.json'
CALENDAR_REFRESH_STATE = ROOT / 'data' / 'run_state' / 'v5_calendar_refresh.json'
MAX_ATTEMPTS_PER_DAY = 3
RETRY_SECONDS = 120
CALENDAR_REFRESH_START = time(14, 15)
CALENDAR_REFRESH_END = time(14, 25)
CALENDAR_REFRESH_TIMEOUT_SECONDS = 90
MAX_CALENDAR_REFRESH_ATTEMPTS = 2
PREWARM_START = time(14, 25)
PREWARM_END = time(14, 45)
MAX_PREWARM_ATTEMPTS = 2
KLINE_PREWARM_TIMEOUT_SECONDS = 900
"""日常增量批的超时：单日全市场 bulk 实测 100.9 秒，900 秒留 8 倍余量。"""
KLINE_COLD_START_TIMEOUT_SECONDS = 3600
"""冷启动批的宽上限：一批 300 只逐票约 402 秒 + 一次 bulk 单日前滚约 101 秒
≈ 503 秒，3600 秒容得下登录态降级后的单进程重试与慢盘波动；
分批本身已保证单批远小于 900 秒，这一层只是兜底。"""
KLINE_COLD_START_MAX_BATCHES = 40
"""冷启动当天的批次数上限：5222 只 / 300 只一批 ≈ 18 批，留一倍余量。"""
POSTCLOSE_PREWARM_START = time(15, 10)
POSTCLOSE_PREWARM_END = time(16, 0)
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


def _merge_receipt(path, day, overlay):
    """保留预热带自己写的字段，再叠加守护进程的判定结果。

    预热脚本会写 bars/started_at/sources/errors/deep_coverage，守护进程只
    负责 attempts/success/exit_code/reason。直接覆盖会把诊断信息丢掉。
    """
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        value = None
    merged = dict(value) if isinstance(value, dict) and value.get('date') == day else {}
    merged.update(overlay)
    merged.setdefault('version', 1)
    merged.setdefault('success', False)
    if type(merged.get('attempts')) is not int or merged['attempts'] < 0:
        merged['attempts'] = 1
    return merged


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


def _cold_start_partial(value):
    """回执是否处于「冷启动分批未跑完」状态。"""
    if not isinstance(value, dict):
        return False
    if value.get('partial') is True:
        return True
    progress = value.get('progress')
    if not isinstance(progress, dict):
        return False
    remaining = progress.get('remaining_codes')
    return type(remaining) is int and remaining > 0


def _kline_prewarm_timeout(state_path, day):
    """冷启动批走宽上限，日常增量批继续受 900 秒约束。"""
    try:
        value = _load_prewarm_state(state_path, day)
    except Exception:
        return KLINE_PREWARM_TIMEOUT_SECONDS
    if _cold_start_partial(value):
        return KLINE_COLD_START_TIMEOUT_SECONDS
    return KLINE_PREWARM_TIMEOUT_SECONDS


def _fresh_universe(root, now):
    from core.v5_universe_cache import read_universe
    return read_universe(Path(root) / 'data' / 'cache' / 'universe_v5.db', as_of=now)


def _kline_universe(root, now):
    """Reuse the same-day observed universe for a bounded post-close update."""
    from core.v5_universe_cache import read_universe
    return read_universe(Path(root) / 'data' / 'cache' / 'universe_v5.db',
                         as_of=now, max_age_seconds=2 * 60 * 60)


def _kline_required_date(now):
    from core.trading_calendar import (is_trading_day_readonly,
                                       last_trading_day_readonly)
    if now.time() >= time(15):
        state = is_trading_day_readonly(now.date())
        return now.date() if state is True else None
    return last_trading_day_readonly(now.date() - timedelta(days=1))


KLINE_CACHE_NAMES = ('v5_kline_factor_cache.db', 'v5_kline_cache.db')


def _kline_cache_paths(root):
    """按优先级返回候选日线库；只在首选库缺失或不可读时回落到旧库。"""
    return [Path(root) / 'data' / 'cache' / name for name in KLINE_CACHE_NAMES]


def _kline_cache_status(root, now, universe):
    """Return measured BaoStock cache coverage for the latest completed day."""
    from core.v5_kline_cache import read_snapshots
    from scripts.prewarm_v5_kline import factor_history_ready, history_deep_enough
    required = _kline_required_date(now)
    codes = tuple(universe.get('codes') or ()) if universe else ()
    if required is None or not codes:
        return {'sufficient': False, 'required_date': None, 'codes': len(codes),
                'ready': 0, 'deep': 0, 'coverage': 0.0, 'deep_coverage': 0.0}
    start = (required - timedelta(days=220)).isoformat()
    frames, inspected = {}, None
    for path in _kline_cache_paths(root):
        if not path.is_file():
            continue
        try:
            frames = read_snapshots(path, as_of=now, required_date=required,
                                    start_date=start, source='baostock')
        except Exception:
            continue
        if frames:
            inspected = path
            break
    ready = sum(factor_history_ready(frames.get(str(code).zfill(6)), 'baostock')
                for code in codes)
    deep = sum(history_deep_enough(frames.get(str(code).zfill(6))) for code in codes)
    coverage = ready / len(codes)
    deep_coverage = deep / len(codes)
    return {'sufficient': coverage >= 0.80 and deep_coverage >= 0.80,
            'required_date': required.isoformat(), 'codes': len(codes),
            'ready': ready, 'deep': deep, 'coverage': coverage,
            'deep_coverage': deep_coverage,
            'db': str(inspected) if inspected else None}


def _load_calendar_refresh_state(path, day):
    path = Path(path)
    if not path.is_file():
        return {'date': day.isoformat(), 'attempts': 0, 'success': False,
                'finished_at_beijing': None}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'日历刷新状态不可读: {exc}') from exc
    if not isinstance(value, dict):
        raise ValueError('日历刷新状态格式无效')
    if value.get('date') != day.isoformat():
        return {'date': day.isoformat(), 'attempts': 0, 'success': False,
                'finished_at_beijing': None}
    if (type(value.get('attempts')) is not int or value['attempts'] < 0 or
            not isinstance(value.get('success'), bool)):
        raise ValueError('日历刷新状态字段无效')
    return value


def calendar_refresh_decision(now, *, state_path=CALENDAR_REFRESH_STATE,
                              trading_day_fn=None):
    """Refresh before prewarm when current or imminent next-year coverage is unknown."""
    if not CALENDAR_REFRESH_START <= now.time() < CALENDAR_REFRESH_END:
        return None, None
    if trading_day_fn is None:
        from core.trading_calendar import is_trading_day_readonly
        trading_day_fn = is_trading_day_readonly
    current_state = trading_day_fn(now.date())
    next_year_state = True
    if now.month == 12 and now.day >= 15:
        next_year_probe = now.date().replace(year=now.year + 1, month=1, day=15)
        next_year_state = trading_day_fn(next_year_probe)
    if current_state is not None and next_year_state is not None:
        return None, None
    try:
        saved = _load_calendar_refresh_state(state_path, now.date())
    except ValueError as exc:
        return 'calendar_refresh_state_error', str(exc)
    if saved.get('success') or saved['attempts'] >= MAX_CALENDAR_REFRESH_ATTEMPTS:
        return 'calendar_refresh_attempted', saved
    finished = saved.get('finished_at_beijing')
    if finished:
        try:
            elapsed = (now - datetime.fromisoformat(finished)).total_seconds()
        except (TypeError, ValueError):
            return 'calendar_refresh_state_error', '日历刷新完成时间无效'
        if elapsed < RETRY_SECONDS:
            return 'calendar_refresh_retry_wait', max(0, int(RETRY_SECONDS - elapsed))
    return 'calendar_refresh_run', saved['attempts'] + 1


def _run_calendar_refresh(root, timeout_seconds=CALENDAR_REFRESH_TIMEOUT_SECONDS):
    command = [sys.executable, str(Path(root) / 'scripts' / 'refresh_v5_trade_calendar.py'),
               '--output', str(Path(root) / 'data' / 'run_state' / 'v5_trade_calendar.json')]
    process = subprocess.run(command, cwd=str(root), capture_output=True, text=True,
                             encoding='utf-8', errors='replace', timeout=timeout_seconds)
    if process.returncode != 0:
        detail = (process.stderr or process.stdout or '').strip()[-500:]
        raise RuntimeError(f'calendar_refresh_exit_{process.returncode}: {detail}')
    try:
        return json.loads(process.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('日历刷新输出不是有效 JSON') from exc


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


def kline_prewarm_decision(now, *, root=ROOT, state_path=KLINE_PREWARM_STATE,
                           universe_fn=_kline_universe,
                           ready_fn=_kline_cache_status):
    """Return one bounded full-market daily-bar prewarm action."""
    in_pretail = PREWARM_START <= now.time() < PREWARM_END
    in_postclose = POSTCLOSE_PREWARM_START <= now.time() < POSTCLOSE_PREWARM_END
    if not (in_pretail or in_postclose):
        return None, None
    try:
        universe = universe_fn(root, now)
        if not universe:
            return 'kline_prewarm_waiting_universe', None
        status = ready_fn(root, now, universe)
        if not isinstance(status, dict):
            raise ValueError('日线预热覆盖状态无效')
        if status.get('sufficient'):
            return 'kline_prewarm_complete', status
        required_raw = status.get('required_date') or now.date().isoformat()
        required_day = datetime.fromisoformat(required_raw).date()
        saved = _load_prewarm_state(state_path, required_day)
    except Exception as exc:
        return 'kline_prewarm_state_error', str(exc)
    if saved.get('success'):
        return 'kline_prewarm_state_error', '预热状态声称成功但日线覆盖不足'
    attempts = saved['attempts']
    # 冷启动分批续跑一天要跑十几批，用批次数上限；日常增量仍只给 2 次。
    limit = (KLINE_COLD_START_MAX_BATCHES if _cold_start_partial(saved)
             else MAX_PREWARM_ATTEMPTS)
    if attempts >= limit:
        return 'kline_prewarm_attempts_exhausted', attempts
    finished = saved.get('finished_at_beijing')
    if finished:
        try:
            elapsed = (now - datetime.fromisoformat(finished)).total_seconds()
        except (TypeError, ValueError):
            return 'kline_prewarm_state_error', '日线预热完成时间无效'
        if elapsed < RETRY_SECONDS:
            return 'kline_prewarm_retry_wait', max(0, int(RETRY_SECONDS - elapsed))
    return 'kline_prewarm_run', attempts + 1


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
    # 2026-12-08 审查（HIGH 崩溃）：回执是磁盘文件，任一行的 finished_at_beijing
    # 畸形就 fromisoformat 抛 ValueError，把整次 tick 打成未捕获异常（守护进程
    # 会带着这条异常退出，当日不再重试）。与上面 kline 预热段同一处理：
    # 解析不出来就当这条记录没有完成时间，绝不因脏数据崩溃。
    finished = []
    for row in attempted:
        raw = row.get('finished_at_beijing')
        if not raw:
            continue
        try:
            finished.append(datetime.fromisoformat(raw))
        except (TypeError, ValueError):
            continue
    if finished:
        elapsed = (now - max(finished)).total_seconds()
        if elapsed < RETRY_SECONDS:
            return 'retry_wait', max(0, int(RETRY_SECONDS - elapsed))
    return 'run', len(attempted) + 1


def _production_gate_enabled(config_path=None):
    """Read maintenance.v5_production_gate; any failure keeps the gate on."""
    path = Path(config_path) if config_path is not None else ROOT / 'config.yml'
    try:
        import yaml
        config = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        maintenance = config.get('maintenance') or {}
        return maintenance.get('v5_production_gate') is not False
    except Exception:
        return True


def production_gate_decision(now=None, *, path=ACCEPTANCE, config_path=None,
                             gate_enabled=None, snapshot_fn=None):
    """Return (blocked, detail) for the V5 production gate.

    The gate only reads the latest acceptance audit; it never relaxes its
    verdict. A stale audit is refreshed through snapshot_fn when supplied so
    that a newly published model release evidence can unblock the same day.
    """
    now = now or _now()
    if gate_enabled is None:
        gate_enabled = _production_gate_enabled(config_path)
    if not gate_enabled:
        return False, {'reason': 'disabled'}
    path = Path(path)
    evidence_path = ROOT / 'data' / 'run_state' / MODEL_EVIDENCE.name

    def load():
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    report = load()
    stale = (report is None or report.get('version') != 1 or
             report.get('end') != now.date().isoformat())
    if stale and snapshot_fn is not None:
        try:
            snapshot_fn()
        except Exception as exc:
            return True, {'reason': 'acceptance_refresh_failed', 'error': str(exc),
                          'path': str(path)}
        report = load()
    if not isinstance(report, dict) or report.get('version') != 1:
        return True, {'reason': 'acceptance_missing', 'path': str(path)}
    flags = {key: report.get(key) for key in
             ('reference_service_ready', 'formal_data_ready', 'model_ready',
              'production_ready')}
    if report.get('production_ready') is True:
        return False, {'reason': 'ready', 'flags': flags, 'path': str(path)}
    reasons = [key + '_false' for key in ('formal_data_ready', 'model_ready')
               if report.get(key) is not True]
    declared = report.get('model_evidence_reasons')
    if isinstance(declared, list) and declared:
        reasons.append('model_evidence: ' + '; '.join(str(item) for item in declared[:3]))
    gate_reasons = report.get('model_gate_reasons')
    if isinstance(gate_reasons, list) and gate_reasons:
        reasons.append('model_gate: ' + '; '.join(str(item) for item in gate_reasons[:3]))
    return True, {'reason': 'production_not_ready', 'flags': flags,
                  'reasons': reasons, 'path': str(path),
                  'model_evidence_path': str(evidence_path)}

def daemon_tick(now=None, *, root=ROOT, receipts_dir=RECEIPTS, logs_dir=LOGS,
                run_fn=run_production, prewarm_state=PREWARM_STATE,
                prewarm_fn=None, universe_fn=_fresh_universe, trading_day_fn=None,
                kline_prewarm_state=KLINE_PREWARM_STATE,
                kline_prewarm_fn=None, kline_universe_fn=None,
                kline_ready_fn=_kline_cache_status,
                calendar_hint_fn=None, calendar_refresh_state=CALENDAR_REFRESH_STATE,
                calendar_refresh_fn=None, now_fn=_now, production_gate_fn=None):
    now = now or now_fn()
    refresh_action, refresh_detail = calendar_refresh_decision(
        now, state_path=calendar_refresh_state, trading_day_fn=trading_day_fn)
    if refresh_action == 'calendar_refresh_run':
        if calendar_refresh_fn is None:
            calendar_refresh_fn = lambda: _run_calendar_refresh(root)
        try:
            summary = calendar_refresh_fn()
            success, reason = True, None
        except Exception as exc:
            summary, success, reason = None, False, str(exc)
        checked = now_fn()
        saved = {'version': 1, 'date': now.date().isoformat(),
                 'attempts': refresh_detail, 'success': success,
                 'finished_at_beijing': checked.isoformat(),
                 'summary': summary, 'reason': reason}
        _atomic_json(calendar_refresh_state, saved)
        return 'calendar_refresh', saved
    if refresh_action is not None:
        return refresh_action, refresh_detail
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
    if prewarm_action not in (None, 'prewarm_complete'):
        return prewarm_action, prewarm_detail
    in_pretail = PREWARM_START <= now.time() < PREWARM_END
    in_postclose = POSTCLOSE_PREWARM_START <= now.time() < POSTCLOSE_PREWARM_END
    postclose_allowed = False
    if in_postclose:
        try:
            postclose_allowed = successful_receipt(receipts_dir, now.date()) is not None
        except ValueError:
            postclose_allowed = False
    if (prewarm_action == 'prewarm_complete' and in_pretail) or postclose_allowed:
        selected_universe_fn = (kline_universe_fn or
                                (universe_fn if in_pretail else _kline_universe))
        kline_action, kline_detail = kline_prewarm_decision(
            now, root=root, state_path=kline_prewarm_state,
            universe_fn=selected_universe_fn, ready_fn=kline_ready_fn)
        if kline_action == 'kline_prewarm_run':
            if kline_prewarm_fn is None:
                from scripts.v5_shadow_job import run_job
                timeout_seconds = _kline_prewarm_timeout(
                    kline_prewarm_state, now.date())
                kline_prewarm_fn = lambda: run_job(
                    'kline', root=root, timeout_seconds=timeout_seconds)
            code = kline_prewarm_fn()
            checked = now_fn()
            try:
                universe = selected_universe_fn(root, checked)
                status = kline_ready_fn(root, checked, universe)
            except Exception as exc:
                status, reason = None, str(exc)
            else:
                reason = None if status and status.get('sufficient') else (
                    '预热结束后日线成交额历史覆盖仍不足80%')
            success = bool(code == 0 and status and status.get('sufficient'))
            required_date = (status or {}).get('required_date') or now.date().isoformat()
            saved = _merge_receipt(kline_prewarm_state, required_date, {
                'date': required_date, 'attempts': kline_detail, 'success': success,
                'finished_at_beijing': checked.isoformat(),
                'exit_code': code, 'coverage': status,
                'status': 'written' if success else 'failed',
                'reason': reason if code == 0 else f'kline_prewarm_exit_{code}'})
            _atomic_json(kline_prewarm_state, saved)
            return 'kline_prewarm', saved
        if kline_action is not None:
            return kline_action, kline_detail
    action, detail = scheduler_decision(now, receipts_dir)
    if action == 'run' and production_gate_fn is not None:
        blocked, gate_detail = production_gate_fn(now)
        if blocked:
            return 'production_gate_blocked', gate_detail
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
                      model_shadow_db=Path(root) / 'data' / 'cache' / 'model_shadow_v5.db',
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
                gate_fn = lambda current: production_gate_decision(
                    current, snapshot_fn=lambda: write_acceptance_snapshot(current.date()))
                action, detail = daemon_tick(now, production_gate_fn=gate_fn)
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
                if action in ('run', 'receipt_error', 'attempts_exhausted', 'production_gate_blocked'):
                    logging.info('scheduler action=%s detail=%s', action, detail)
            except Exception:
                logging.exception('V5 调度循环异常；下个轮询周期继续')
            time_module.sleep(30)


if __name__ == '__main__':
    sys.exit(main())
