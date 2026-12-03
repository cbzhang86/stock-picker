"""Create a V5 model-release evidence draft without approving or releasing it."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.model_release_package_v5 import create_model_release_draft


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ledger-db', type=Path, required=True,
                        help='含候选和基准运行的研究账本；通过 SQLite backup API 冻结')
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--baseline-id', required=True)
    parser.add_argument('--point-in-time-reviewed', action='store_true',
                        help='确认已人工复核 Point-in-Time、purge/embargo 与样本隔离')
    parser.add_argument('--output-dir', type=Path, required=True,
                        help='必须不存在；工具不会覆盖既有审阅包')
    parser.add_argument('--minimum-oos-days', type=int, default=60)
    args = parser.parse_args()
    if not args.point_in_time_reviewed:
        parser.error('--point-in-time-reviewed 必须由完成时点与样本隔离复核的审阅者显式提供')
    evidence = create_model_release_draft(
        args.ledger_db, args.output_dir,
        candidate_id=args.candidate_id, baseline_id=args.baseline_id,
        point_in_time_verified=args.point_in_time_reviewed,
        minimum_oos_days=args.minimum_oos_days)
    print(f'模型放行证据草案: {evidence}')
    print('年度、市场状态、多重检验和人工批准仍为 false；本工具不会解除模型熔断。')


if __name__ == '__main__':
    main()
