
"""昨日热榜 → 今日可成交介入：直接用日线库做事件研究（无前视）。"""
import sqlite3, os, sys
import numpy as np
import pandas as pd

KC = os.path.join('data','cache','kline_cache.db')
FD = os.path.join('data','cache','factor_daily.db')

def load_kline():
    con = sqlite3.connect('file:%s?mode=ro' % KC, uri=True)
    df = pd.read_sql_query('SELECT code,date,open,high,low,close,volume,amount FROM kline_cache', con)
    con.close()
    df['date'] = df['date'].astype(str).str[:10]
    df = df.sort_values(['code','date']).reset_index(drop=True)
    return df

def main():
    df = load_kline()
    print('rows', len(df), 'codes', df.code.nunique(), 'dates', df.date.nunique(), flush=True)
    g = df.groupby('code', sort=False)
    df['pre_close'] = g['close'].shift(1)
    df['dret'] = df['close'] / df['pre_close'] - 1
    # 板宽：每只票自己历史的 0.999 分位
    q = df.groupby('code')['dret'].quantile(0.999).rename('q999')
    df = df.merge(q, on='code', how='left')
    def width(x):
        if pd.isna(x): return 0.10
        if x < 0.07: return 0.05
        if x < 0.15: return 0.10
        return 0.20
    df['limit_w'] = df['q999'].map(width)
    df['limit_price'] = (df['pre_close'] * (1 + df['limit_w'])).round(2)
    df['touched'] = df['high'] >= df['limit_price'] * 0.9995
    print('widths', df.limit_w.value_counts().to_dict(), flush=True)

    # 未来收益：T 日收盘买入，持有到 T+n 收盘
    for n in (1, 3, 5):
        df['fwd%d' % n] = g['close'].shift(-n) / df['close'] - 1
    # 注意 shift 必须在同一 g 上，且 df 已按 code/date 排序（上面已做）

    con = sqlite3.connect('file:%s?mode=ro' % FD, uri=True)
    hot = pd.read_sql_query('SELECT date,code FROM hot_stocks', con)
    con.close()
    hot['date'] = hot['date'].astype(str).str[:10]
    hot['code'] = hot['code'].astype(str).str.zfill(6)
    hot = hot.drop_duplicates()
    print('hot rows', len(hot), 'dates', hot.date.nunique(), flush=True)

    cal = sorted(df.date.unique())
    # 关键：榜单 D 日生成，只能在 D 之后的交易日动手 → 用 next 映射。
    # 早前用 prev 映射等于拿「明天的榜」买「今天的收盘」，多出 10 个点的前视。
    nxt = {cal[i]: cal[i+1] for i in range(len(cal)-1)}
    hot['trade_date'] = hot['date'].map(nxt)
    yest = hot.dropna(subset=['trade_date'])[['trade_date','code']].rename(columns={'trade_date':'date'})
    yest = yest.drop_duplicates()
    print('昨日榜配对行(指向次日)', len(yest), '覆盖交易日', yest.date.nunique(), flush=True)

    m = df.merge(yest.assign(in_hot=True), on=['date','code'], how='left')
    m['in_hot'] = m['in_hot'].fillna(False).astype(bool)
    m = m[m.pre_close.notna() & m.fwd5.notna()]
    print('样本', len(m), '其中昨日在榜', int(m.in_hot.sum()), flush=True)

    def stats(sub, label):
        out = [label, len(sub)]
        for n in (1,3,5):
            col = 'fwd%d' % n
            s = sub[col].dropna()
            out.append(round(s.mean()*100, 4) if len(s) else None)
            out.append(round((s>0).mean()*100, 2) if len(s) else None)
        print(' | '.join(str(x) for x in out), flush=True)

    print('--- 口径: label | n | r1均值% | r1胜率% | r3均值% | r3胜率% | r5均值% | r5胜率%', flush=True)
    stats(m[~m.in_hot], '全宇宙(不在昨日榜)')
    stats(m[m.in_hot], '昨日在榜(全部)')
    a1 = m[m.in_hot & (~m.touched) & (m.dret <= 0.07)]
    stats(a1, 'A1:昨日榜+今日未触板+涨幅<=7%')
    a0 = m[m.in_hot & (~m.touched)]
    stats(a0, '昨日榜+今日未触板')
    # 同形态对照：不在榜但同样未触板且涨幅<=7%
    c = m[(~m.in_hot) & (~m.touched) & (m.dret <= 0.07)]
    stats(c, '对照:不在榜+未触板+涨幅<=7%')
    print('A1 日均只数', round(len(a1)/a1.date.nunique(), 2), '交易日', a1.date.nunique(), flush=True)
    # 分年
    for y in ('2024','2025','2026'):
        sub = a1[a1.date.str.startswith(y)]
        if len(sub): stats(sub, 'A1 %s' % y)
        sub2 = c[c.date.str.startswith(y)]
        if len(sub2): stats(sub2, '对照 %s' % y)

main()
