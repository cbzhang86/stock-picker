# -*- coding: utf-8 -*-
"""尾盘分钟价格分布研究（不估计真实成交滑点）。

按当日流动性抽样，研究分钟收盘价与连续竞价窗口内量加权分钟收盘价的偏离。
分钟收盘价不是 14:50 可成交快照；代理值不是逐笔 VWAP，也不能校准真实滑点。
历史样本按当前流动性抽样，存在选择偏差。不会自动修改参数。

用法：
  python scripts/calibrate_slippage.py [--days 5] [--per-tier 6]
只读分析，不写任何业务数据。
"""
import argparse
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('calibrate_slippage')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pandas as pd  # noqa: E402


def pick_samples(de, per_tier: int):
    """按当日成交额三档抽样（用已缓存的全市场快照，不耗任何配额）。"""
    quotes = de.get_all_quotes()
    if quotes is None or quotes.empty or 'amount' not in quotes.columns:
        logger.error("全市场快照不可用")
        return []
    q = quotes.dropna(subset=['amount']).sort_values('amount', ascending=False)
    n = len(q)
    tiers = {
        '高流动性(top10%)': q.head(max(n // 10, per_tier)),
        '中流动性(40-60%)': q.iloc[int(n * 0.4):int(n * 0.4) + per_tier * 2],
        '低流动性(80-90%)': q.iloc[int(n * 0.8):int(n * 0.8) + per_tier * 2],
    }
    samples = []
    for tier, sub in tiers.items():
        for _, row in sub.head(per_tier).iterrows():
            samples.append((tier, str(row['code']).zfill(6), float(row['amount'])))
    return samples


def fetch_min1(de, code: str, days: int) -> pd.DataFrame:
    """按服务端最多 800 条/页读取 1 分钟线，返回最近交易日的尾盘窗口。"""
    try:
        if days <= 0:
            return pd.DataFrame()
        client = de._get_mootdx_client()
        code6 = str(code).zfill(6)
        pages = []
        start = 0
        # 限制请求量；服务端可能返回不足请求日数的历史数据。
        max_rows = days * 240 + 800
        while start < max_rows:
            raw = client.bars(symbol=code6, frequency=8, start=start, offset=800)
            if raw is None or len(raw) == 0:
                break
            page = pd.DataFrame(raw)
            pages.append(page)
            start += len(page)
            if len(page) < 800:
                break
        if not pages:
            return pd.DataFrame()
        df = pd.concat(pages, ignore_index=True)
        df['dt'] = pd.to_datetime(df['datetime'].astype(str), errors='coerce')
        df = df.dropna(subset=['dt']).drop_duplicates(subset=['dt']).sort_values('dt')
        for c in ('close', 'open', 'volume', 'amount'):
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors='coerce')
        # 尾盘窗口：14:40 之后（覆盖 14:45-15:00 需求并留余量）
        dates = sorted(df['dt'].dt.date.unique())[-days:]
        return df[(df['dt'].dt.date.isin(dates)) &
                  (df['dt'].dt.time >= pd.Timestamp('14:40').time())]
    except Exception as e:
        logger.warning(f"1分钟线获取失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return pd.DataFrame()


def calibrate_daily_mode(de, days: int, per_tier: int):
    """日线近似校验（分钟数据不可用时的降级模式）。

    只统计收盘至次日开盘跳空；它不是尾盘成交滑点，也不是成交差异下界。
    """
    from core.backtest_engine import BacktestEngine
    be = BacktestEngine.__new__(BacktestEngine)
    be.config = {}
    be.commission = 0.0003
    be.transfer_fee = 0.00001
    be.stamp_duty = 0.0005
    import yaml
    with open(os.path.join(ROOT, 'config.yml'), encoding='utf-8') as f:
        cfg = yaml.safe_load(f) or {}
    be.slippage_tiers = cfg.get('backtest', {}).get('slippage_tiers', [])

    samples = pick_samples(de, per_tier)
    if not samples:
        return
    rows = []
    for tier, code, _ in samples:
        k = de.get_kline(code, start_date=(pd.Timestamp.now() - pd.Timedelta(days=days * 3 + 10)).strftime('%Y-%m-%d'))
        if k is None or len(k) < days + 1:
            continue
        k = k.reset_index(drop=True)
        for i in range(1, len(k)):
            prev, cur = k.iloc[i - 1], k.iloc[i]
            try:
                c0, o1 = float(prev['close']), float(cur['open'])
            except (TypeError, ValueError):
                continue
            if c0 <= 0 or o1 <= 0:
                continue
            rows.append({'tier': tier, 'code': code,
                         'gap_pct': (o1 / c0 - 1) * 100})
    if not rows:
        logger.error("日线近似校验未取得有效样本")
        return
    df = pd.DataFrame(rows)
    print("\n" + "=" * 64)
    print("日线近似校验（分钟数据不可用时的降级口径）")
    print("=" * 64)
    print("  ① 隔夜跳空 |open_t1/close_t0-1| —— 尾盘价与次日可成交价差异量级：")
    g = df['gap_pct'].abs()
    print(f"     全样本 P50={g.quantile(0.5):.3f}%  P90={g.quantile(0.9):.3f}%  "
          f"P99={g.quantile(0.99):.3f}%  max={g.max():.3f}%")
    print(f"  当前回测滑点分档: {be.slippage_tiers}")
    print("  跳空是隔夜风险，不是滑点；日线来源的量额口径未核实，不计算 VWAP。")


def calibrate(de, days: int, per_tier: int):
    samples = pick_samples(de, per_tier)
    if not samples:
        return
    rows = []
    for tier, code, day_amount in samples:
        win = fetch_min1(de, code, days)
        if win.empty:
            continue
        # 按交易日分组，只保留最近 days 个交易日
        win = win.assign(d=win['dt'].dt.date)
        trade_dates = sorted(win['d'].unique())[-days:]
        for d in trade_dates:
            g = win[win['d'] == d]
            if g.empty:
                continue
            # 参考价：14:50 或其后第一分钟的收盘，仅供事后研究。
            ref_row = g[g['dt'].dt.strftime('%H:%M') >= '14:50'].head(1)
            if ref_row.empty:
                continue
            ref_price = float(ref_row.iloc[0]['close'])
            # 仅研究连续竞价，不把收盘集合竞价混入。
            times = g['dt'].dt.strftime('%H:%M')
            tail = g[(times >= '14:50') & (times < '14:57')]
            if tail.empty or float(tail['volume'].sum()) <= 0:
                continue
            # 分钟收盘价按量加权只是代理值，不是逐笔 VWAP 或真实滑点。
            vwap = float((tail['close'] * tail['volume']).sum() / tail['volume'].sum())
            if vwap <= 0 or ref_price <= 0:
                continue
            rows.append({
                'tier': tier, 'code': code, 'date': str(d),
                'ref': ref_price, 'vwap': vwap,
                'bias_pct': (ref_price / vwap - 1) * 100,
                'day_amount': day_amount,
            })

    if not rows:
        logger.error("未取得有效样本（1分钟线可能不可用）")
        return
    df = pd.DataFrame(rows)
    print("\n" + "=" * 64)
    print("连续竞价分钟收盘价量加权代理值偏差（非真实 VWAP 或成交滑点）")
    print("=" * 64)
    for tier, sub in df.groupby('tier'):
        p50 = sub['bias_pct'].quantile(0.5)
        p90 = sub['bias_pct'].quantile(0.9)
        print(f"  {tier}: n={len(sub):3d}  P50={p50:+.3f}%  P90={p90:+.3f}%  "
              f"mean={sub['bias_pct'].mean():+.3f}%")
    overall_p90 = df['bias_pct'].quantile(0.9)
    print(f"  全样本 P90 = {overall_p90:+.3f}%")
    try:
        import yaml
        with open(os.path.join(ROOT, 'config.yml'), encoding='utf-8') as f:
            cfg = yaml.safe_load(f) or {}
        tiers_cfg = cfg.get('backtest', {}).get('slippage_tiers', [])
        print(f"  当前回测滑点分档: {tiers_cfg}")
    except Exception as e:
        print(f"  （滑点配置读取失败: {e}）")
    print("  该偏差无法判断滑点参数高低，需订单和成交数据校准。")


def main():
    ap = argparse.ArgumentParser(description='尾盘分钟价格分布研究（只读分析）')
    ap.add_argument('--days', type=int, default=5, help='回放最近 N 个交易日（默认 5）')
    ap.add_argument('--per-tier', type=int, default=6, help='每流动性档抽样股票数（默认 6）')
    ap.add_argument('--mode', choices=['auto', 'min1', 'day'], default='auto',
                    help='auto=分钟线可用则用，否则自动降级日线近似')
    args = ap.parse_args()

    from core.data_engine import DataEngine, close_thread_conns
    de = DataEngine({})
    try:
        if args.mode in ('auto', 'min1'):
            # 探测分钟线尾盘数据是否完整（免费源可能只有收盘一根）
            probe = fetch_min1(de, '600519', 2)
            usable = not probe.empty and len(probe) >= 3
            if args.mode == 'min1' and not usable:
                logger.error("分钟线尾盘数据不可用且已强制 --mode min1，退出")
                return 1
            if args.mode == 'auto' and not usable:
                logger.warning("分钟线尾盘数据不完整（免费源限制）→ 自动降级日线近似校验")
                calibrate_daily_mode(de, args.days, args.per_tier)
                return 0
            calibrate(de, args.days, args.per_tier)
        else:
            calibrate_daily_mode(de, args.days, args.per_tier)
    finally:
        close_thread_conns()
    return 0


if __name__ == '__main__':
    sys.exit(main())
