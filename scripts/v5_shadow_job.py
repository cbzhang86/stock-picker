"""Run one independent V5 data-collection job with a bounded audit log.

This process neither generates recommendations nor submits orders. It is not
installed in a scheduler by this script.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def run_job(kind, *, root=ROOT, timeout_seconds=180):
    from core.trading_calendar import beijing_now
    from scripts.daily_job import job_lock
    if kind not in ('universe', 'kline', 'quotes') or timeout_seconds <= 0:
        raise ValueError('影子任务类型或超时无效')
    root = Path(root)
    scripts = {
        'universe': 'prewarm_v5_universe.py',
        'kline': 'prewarm_v5_kline.py',
        'quotes': 'collect_intraday_quotes.py',
    }
    script = root / 'scripts' / scripts[kind]
    if not script.is_file():
        raise FileNotFoundError(script)
    cache_dir, log_dir = root / 'data' / 'cache', root / 'data' / 'logs'
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    at = beijing_now()
    path = log_dir / f"v5_shadow_{kind}_{at:%Y%m%d_%H%M%S_%f}.log"
    with job_lock(str(cache_dir / 'v5_shadow_collection.lock')) as acquired:
        with path.open('x', encoding='utf-8') as log:
            log.write(f'job={kind} start_beijing={at.isoformat()}\n')
            if not acquired:
                log.write('result=locked\n')
                return 2
            log.flush()
            try:
                proc = subprocess.run([sys.executable, '-u', str(script)], cwd=str(root),
                    stdout=log, stderr=subprocess.STDOUT, timeout=timeout_seconds,
                    env={**os.environ, 'PYTHONUTF8': '1'})
                log.write(f'result=finished exit_code={proc.returncode} end_beijing={beijing_now().isoformat()}\n')
                return proc.returncode
            except subprocess.TimeoutExpired:
                log.write(f'result=timeout end_beijing={beijing_now().isoformat()}\n')
                return 124


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=['universe', 'kline', 'quotes'])
    args = parser.parse_args()
    return run_job(args.kind)


if __name__ == '__main__':
    sys.exit(main())
