"""Compare saved Tencent five-minute records with aggregated Sina observations."""
import argparse
import json
import math
import sys
from datetime import datetime, time
from pathlib import Path
from statistics import median

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.five_minute_coverage_v5 import EARLY_EXIT_LABEL, TAIL_LABELS
from core.pit_minute_store_v5 import minutes_as_of


def compare_minute_labels(sina, tencent_rows):
    """Compare presumed window endings at -1, 0 and +1 minute using exact labels."""
    fields = ['open', 'close', 'high', 'low', 'volume']
    minute = sina.set_index(pd.to_datetime(sina['market_time']))[fields]
    if minute.index.has_duplicates:
        raise ValueError('新浪分钟标签重复')
    source_rows = {}
    for row in tencent_rows:
        at = datetime.strptime(row[0], '%Y%m%d%H%M')
        if at in source_rows:
            raise ValueError('腾讯五分钟标签重复')
        op, cl, hi, lo, volume = map(float, row[1:6])
        if (not all(math.isfinite(v) for v in (op, cl, hi, lo, volume)) or
                not 0 < lo <= min(op, cl) <= max(op, cl) <= hi or volume < 0):
            raise ValueError('腾讯五分钟记录的价量无效')
        source_rows[at] = (op, cl, hi, lo, volume)

    comparisons = []
    for group, clocks in (('tail', TAIL_LABELS), ('entry_label', (time(14, 50),)),
                          ('early_exit_label', (EARLY_EXIT_LABEL,))):
        selected = {at: values for at, values in source_rows.items() if at.time() in clocks}
        for offset in (-1, 0, 1):
            matches, close_matches, pairs = 0, 0, 0
            ratios = []
            for at, (op, cl, hi, lo, volume) in selected.items():
                end = at + pd.Timedelta(minutes=offset)
                five = minute.reindex(pd.date_range(end=end, periods=5, freq='min'))
                if five.isna().to_numpy().any():
                    continue
                pairs += 1
                observed = (five['open'].iloc[0], five['close'].iloc[-1], five['high'].max(), five['low'].min())
                aligned = [abs(a - b) < 0.005 for a, b in zip(observed, (op, cl, hi, lo))]
                close_matches += aligned[1]
                matches += all(aligned)
                if volume > 0:
                    ratios.append(float(five['volume'].sum() / volume))
            comparisons.append({'group': group, 'offset_minutes': offset, 'tencent_rows': len(selected),
                                'pairs': pairs, 'close_matches': int(close_matches), 'ohlc_matches': matches,
                                'raw_volume_ratio_count': len(ratios), 'raw_volume_ratio_min': min(ratios, default=None),
                                'raw_volume_ratio_median': median(ratios) if ratios else None,
                                'raw_volume_ratio_max': max(ratios, default=None)})
    return comparisons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True, help='保存新浪样本的独立分钟库，只读')
    parser.add_argument('--symbol', required=True, help='腾讯响应中的沪深证券代码，例如 sh600000')
    parser.add_argument('--tencent', type=Path, required=True, help='带实际获取时间的原始腾讯响应 JSON')
    parser.add_argument('--as-of', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    snapshot = json.loads(args.tencent.read_text(encoding='utf-8'))
    at = datetime.fromisoformat(snapshot['retrieved_at'])
    if at.tzinfo is not None or args.as_of.tzinfo is not None or at > args.as_of:
        parser.error('需使用无时区北京时间，且审计时间不得早于数据获取时间')
    rows = snapshot['raw']['data'][args.symbol]['m5']
    if not rows or any(datetime.strptime(row[0], '%Y%m%d%H%M') > at for row in rows):
        parser.error('腾讯响应为空或包含晚于实际获取时刻的标签')
    sina = minutes_as_of(args.db, args.symbol[2:], as_of=args.as_of, source='sina_minute')
    if sina.empty:
        parser.error('新浪分钟快照不可用')
    report = {'symbol': args.symbol, 'sina_retrieved_at': sina.iloc[0]['retrieved_at'],
              'tencent_retrieved_at': at.isoformat(), 'tencent_url': snapshot.get('url'),
              'comparisons': compare_minute_labels(sina, rows),
              'notice': '按源标签比较事后样本。价格和量的相似性不能证明时标、单位、决策可用性或可成交性。'}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
