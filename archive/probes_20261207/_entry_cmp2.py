import os, sys, sqlite3
import pandas as pd
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from core.data_engine import DataEngine
de = DataEngine()
c = sqlite3.connect("data/cache/backtest_cache.db")
t = pd.read_sql("select date,code,score,return_t1 from backtest_trades where run_id=112 order by date, code", c)
c.close()
print("stored trades", len(t))
rows = []
miss = 0
for _, r in t.iterrows():
    d = str(r["date"]); code = str(r["code"])
    s = (pd.Timestamp(d) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    e = (pd.Timestamp(d) + pd.Timedelta(days=40)).strftime("%Y-%m-%d")
    try:
        k = de.get_kline(code, start_date=s, end_date=e)
    except Exception:
        miss += 1; continue
    if k is None or len(k) < 12:
        miss += 1; continue
    k = k.reset_index(drop=True)
    k["date"] = pd.to_datetime(k["date"]).dt.strftime("%Y-%m-%d")
    idx = list(k.index[k["date"] == d])
    if not idx:
        miss += 1; continue
    i0 = int(idx[0])
    if i0 + 6 >= len(k):
        miss += 1; continue
    ct0 = float(k.loc[i0, "close"])
    ot1 = float(k.loc[i0 + 1, "open"])
    cexit = float(k.loc[i0 + 5, "close"])
    dret = 0.0
    if i0 >= 1:
        pc = float(k.loc[i0 - 1, "close"])
        if pc > 0:
            dret = ct0 / pc - 1.0
    if min(ct0, ot1, cexit) <= 0:
        miss += 1; continue
    rows.append(dict(date=d, code=code, dret=dret, gap=ot1 / ct0 - 1.0,
                     r_close=cexit / ct0 - 1.0, r_open=cexit / ot1 - 1.0))
df = pd.DataFrame(rows)
print("usable", len(df), "missing", miss)
if not len(df):
    raise SystemExit(0)
print()
print("same exit date (close of T+5); entry differs only")
print("%-24s %10s %10s %8s %8s" % ("entry", "mean", "median", "win", "n"))
print("%-24s %+9.4f%% %+9.4f%% %7.1f%% %8d" % ("buy T close (LIVE)", 100 * df.r_close.mean(), 100 * df.r_close.median(), 100.0 * (df.r_close > 0).mean(), len(df)))
print("%-24s %+9.4f%% %+9.4f%% %7.1f%% %8d" % ("buy T+1 open (BACKTEST)", 100 * df.r_open.mean(), 100 * df.r_open.median(), 100.0 * (df.r_open > 0).mean(), len(df)))
print()
print("entry haircut (close - open): %+.4f pp per trade" % (100 * (df.r_close.mean() - df.r_open.mean())))
print("sum over trades: %+.2f pp" % (100 * (df.r_close.sum() - df.r_open.sum())))
print()
print("overnight gap close(T)->open(T+1): mean %+.4f%%  median %+.4f%%  up %.1f%%" % (100 * df.gap.mean(), 100 * df.gap.median(), 100.0 * (df.gap > 0).mean()))
print("pick-day dret: mean %+.2f%%  median %+.2f%%  p25 %+.2f%%  p75 %+.2f%%" % (100 * df.dret.mean(), 100 * df.dret.median(), 100 * df.dret.quantile(0.25), 100 * df.dret.quantile(0.75)))
print()
df["db"] = pd.cut(df.dret, [-1, 0, 0.03, 0.06, 0.095, 1])
for iv, g in df.groupby("db", observed=True):
    print("  dret %-14s n=%-4d close=%+.4f%% open=%+.4f%% haircut=%+.4f pp" % (str(iv), len(g), 100 * g.r_close.mean(), 100 * g.r_open.mean(), 100 * (g.r_close.mean() - g.r_open.mean())))
