"""采集沪深 5 分钟线到独立分钟研究库（minute_history_v5.db）。

为什么需要这个库
----------------
日线只能回答「这只票今天涨了多少」，回答不了「14:46 那一刻它到底能不能
按看到的价格买进去」。可执行性问题（买卖价差、尾盘拉升、报价与成交的
时间差）必须用分钟级轨迹才能量化。库本身（core/pit_minute_store_v5.py）
和下游分析（core/five_minute_coverage_v5.py 等）早就写好了，缺的只是数据：
2026-12-08 实测 minute_bars_v5 只有 3,940 根、停在 2026-11-16。

口径
----
- 只采 5 分钟线（scale=5，单次 48 根 = 一个完整交易日）。1 分钟线请求量
  是它的 5 倍，对「能不能成交」这个问题没有额外信息，暂不采。
- 未完成的最后一根 bar 会被丢掉：新浪把 bar 标注在区间右端点，盘中请求
  会出现 market_time 晚于下载时刻的 bar（实测 10:23 请求返回 10:30:00
  的 bar），而库的契约是「只能写下载时刻之前已经结束的记录」。
- 不复权、不校验复权口径：源端就是原始价，库里的
  adjustment_recorded 记为 source_unverified，绝不假装是复权价。
- 抓取失败只跳过并计数，不写任何填充值。

成本（2026-12-08 实测，腾讯云主机）
- 单只约 1.2~1.9 秒；16 并发时 40 只 46 秒。
- --scope pool（候选池 + 当日热榜，约 200~250 只）：5 分钟左右，约 0.2MB/日。
- --scope market（全市场 5000 只）：约 90~100 分钟，约 14MB/日、3.4GB/年。
默认走 pool：可执行性研究关心的是「今天真的考虑过的票」，全市场采集的
边际信息很低而成本高 20 倍。需要时显式传 --scope market。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

URL = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}
FIELDS = ('open', 'high', 'low', 'close', 'volume', 'amount')


def _symbol(code):
    code = str(code).strip()
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError('证券代码必须是六位数字')
    # 只认沪深 A 股：6 打头走沪市（含 688/689），0/3 打头走深市（302 以 3 开头，
    # 因此也落在 sz 分支）。920xxx 是北交所、900xxx 是沪 B、200xxx 是深 B，
    # 都不在候选池口径内；拼错市场会拿到空数组而被误记成「该票今天没数据」。
    if code.startswith('6'):
        return 'sh' + code
    if code.startswith(('0', '3')):
        return 'sz' + code
    raise ValueError('不支持的证券代码前两位: ' + code)


def fetch_bars(code, *, scale=5, datalen=48, get=None, timeout=12):
    """返回该股票最近 datalen 根 5 分钟 bar 的原始 dict 列表。"""
    import requests
    get = get or requests.get
    response = get(URL, params={'symbol': _symbol(code), 'scale': str(scale),
                                'ma': 'no', 'datalen': str(datalen)},
                   headers=HEADERS, timeout=timeout)
    response.raise_for_status()
    rows = json.loads(response.text)
    if not isinstance(rows, list) or not rows:
        raise ValueError('分钟接口没有返回数据')
    return rows


def build_frame(rows, retrieved_at):
    """把原始响应转成库里要求的形态；丢弃未完成（晚于下载时刻）的 bar。"""
    import pandas as pd
    frame = pd.DataFrame(rows)
    if 'day' not in frame.columns:
        raise ValueError('分钟接口响应缺少 day 字段')
    frame = frame.rename(columns={'day': 'market_time'})
    missing = [f for f in FIELDS if f not in frame.columns]
    if missing:
        raise ValueError('分钟接口响应缺少字段: %s' % ','.join(missing))
    frame = frame[['market_time', *FIELDS]].copy()
    frame['market_time'] = pd.to_datetime(frame['market_time'], errors='coerce')
    frame = frame.dropna(subset=['market_time'])
    # 右端点标注：晚于下载时刻的那一根还没走完，不能当已成交记录写进去。
    frame = frame[frame['market_time'] <= pd.Timestamp(retrieved_at)]
    for field in FIELDS:
        frame[field] = pd.to_numeric(frame[field], errors='coerce')
    frame = frame.dropna(subset=list(FIELDS))
    frame = frame.drop_duplicates(subset=['market_time']).sort_values('market_time')
    return frame.reset_index(drop=True)


def pool_codes(db_path=None, as_of=None):
    """候选池 + 当日热榜：今天真正被考虑过的票。"""
    db_path = db_path or os.path.join(ROOT, 'data', 'cache', 'factor_daily.db')
    codes = []
    with sqlite3.connect('file:%s?mode=ro' % db_path, uri=True) as conn:
        for table in ('candidate_daily', 'hot_stocks'):
            try:
                if as_of:
                    row = conn.execute('SELECT MAX(date) FROM %s WHERE date<=?' % table, (as_of,)).fetchone()
                else:
                    row = conn.execute('SELECT MAX(date) FROM %s' % table).fetchone()
            except sqlite3.OperationalError:
                continue
            day = row[0] if row else None
            if not day:
                continue
            rows = conn.execute('SELECT DISTINCT code FROM %s WHERE date=?' % table, (day,)).fetchall()
            codes.extend(str(r[0]).strip() for r in rows)
    return sorted({c for c in codes if len(c) == 6 and c.isdigit()})


def market_codes(limit=None):
    """全市场：用当日股票池缓存里的代码清单。"""
    path = os.path.join(ROOT, 'data', 'cache', 'codes_cache.json')
    with open(path, 'r', encoding='utf-8') as handle:
        payload = json.load(handle)
    codes = [str(c).strip() for c in payload.get('codes') or []]
    codes = sorted({c for c in codes if len(c) == 6 and c.isdigit()})
    return codes[:limit] if limit else codes


def collect(codes, *, db_path, retrieved_at=None, workers=12, scale=5, datalen=48,
            retries=2, get=None, verbose=False):
    """并发采集并落库，返回统计字典（不抛，逐只失败只计数）。"""
    from core.pit_minute_store_v5 import append_minutes
    # 2026-12-08：build_frame 用这个时刻裁掉「还没走完」的最后一根 bar，
    # 用主机本地钟在非 UTC+8 时会多裁或少裁一根。
    from core.trading_calendar import beijing_now
    retrieved_at = retrieved_at or beijing_now().replace(tzinfo=None)
    stats = {'requested': len(codes), 'stored': 0, 'empty': 0, 'failed': 0,
             'bars': 0, 'errors': []}

    def one(code):
        last = None
        for attempt in range(retries + 1):
            try:
                rows = fetch_bars(code, scale=scale, datalen=datalen, get=get)
                return code, rows, None
            except Exception as exc:  # 网络抖动逐只重试，不放大成整体失败
                last = exc
                if attempt < retries:
                    time.sleep(0.5)
        return code, None, last

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        results = list(pool.map(one, codes))

    for code, rows, error in results:
        if error is not None or rows is None:
            stats['failed'] += 1
            if len(stats['errors']) < 20:
                stats['errors'].append('%s: %s' % (code, error))
            continue
        try:
            frame = build_frame(rows, retrieved_at)
            if frame.empty:
                stats['empty'] += 1
                continue
            append_minutes(db_path, code, frame, source='sina_minute_5m',
                           retrieved_at=retrieved_at, frequency='5m_requested')
            stats['stored'] += 1
            stats['bars'] += len(frame)
        except Exception as exc:
            stats['failed'] += 1
            if len(stats['errors']) < 20:
                stats['errors'].append('%s: %s' % (code, exc))
        if verbose and stats['stored'] % 50 == 0:
            print('  已写入 %d 只 / %d 根' % (stats['stored'], stats['bars']), flush=True)
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description='采集 5 分钟线到 minute_history_v5.db')
    parser.add_argument('--scope', choices=('pool', 'market'), default='pool',
                        help='pool=候选池+当日热榜（默认，约 250 只）；market=全市场（约 90 分钟）')
    parser.add_argument('--codes', default=None, help='逗号分隔的六位代码，覆盖 --scope')
    parser.add_argument('--limit', type=int, default=None)
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--datalen', type=int, default=48)
    parser.add_argument('--db', default=os.path.join(ROOT, 'data', 'cache', 'minute_history_v5.db'))
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)

    if args.codes:
        codes = [c.strip() for c in args.codes.split(',') if c.strip()]
    elif args.scope == 'market':
        codes = market_codes(args.limit)
    else:
        codes = pool_codes()
        if args.limit:
            codes = codes[:args.limit]
    if not codes:
        print('没有可采集的代码清单（候选池与热榜均为空？）')
        return 1

    print('采集范围: %s，共 %d 只，%d 并发' % (args.scope if not args.codes else 'codes', len(codes), args.workers))
    if args.dry_run:
        print('试运行，不写库。前 10 只: %s' % ','.join(codes[:10]))
        return 0

    started = time.time()
    stats = collect(codes, db_path=args.db, workers=args.workers, datalen=args.datalen,
                    verbose=True)
    elapsed = time.time() - started
    print('完成: 请求 %d / 写入 %d 只 %d 根 / 空 %d / 失败 %d / 耗时 %.1fs'
          % (stats['requested'], stats['stored'], stats['bars'], stats['empty'],
             stats['failed'], elapsed))
    if stats['errors']:
        print('失败样例: %s' % '；'.join(stats['errors'][:5]))
    return 0 if stats['stored'] else 1


if __name__ == '__main__':
    sys.exit(main())
