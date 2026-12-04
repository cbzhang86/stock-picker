"""Refresh the isolated V5 runtime calendar from a free source.

This never overwrites data/cache/trade_calendar.json.  A complete current year
is required before the runtime snapshot is published atomically.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.trading_calendar import refresh_v5_runtime_calendar


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path,
                        default=ROOT / 'data' / 'run_state' / 'v5_trade_calendar.json')
    args = parser.parse_args()
    print(json.dumps(refresh_v5_runtime_calendar(path=args.output),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
