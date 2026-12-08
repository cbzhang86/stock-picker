import os, sys, sqlite3
import pandas as pd
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from core.backtest_engine import BacktestEngine as BE
from core.data_engine import DataEngine
de = DataEngine()
c = sqlite3.connect("data/cache/backtest_cache.db")
t = pd.read_sql("select date,code,name,score from backtest_trades where run_id=112 order by date, code", c)
c.close()
print("trades", len(t))
rows = []
for _, r in t.iterrows():
    d = str(r["date"]); code = str(r["code"])
    s = (pd.Timestamp(d) - pd.Timedelta(days=40)).strftime("%Y-%m-%d")
    e = (pd.Timestamp(d) + pd.Timedelta(days=60)).strftime("%Y-%m-%d")
    try:
        k = de.get_kline(code, start_date=s, end_date=e)
    except Exception:
        continue
    if k is None or len(k) < 8:
        continue
    k = k.reset_index(drop=True)
    k["date"] = pd.to_datetime(k["date"]).dt.strftime("%Y-%m-%d")
    idx = list(k.index[k["date"] == d])
    if not idx:
        continue
    i0 = int(idx[0])
    if i0 + 1 >= len(k):
        continue
    ct0 = float(k.loc[i0, "close"]); ot1 = float(k.loc[i0 + 1, "open"])
    if ct0 <= 0 or ot1 <= 0:
        continue
    atr = BE._atr_from_kline(k, i0)
    if atr is None:
        continue
    pc, _, rc = BE._simulate_exit_path(k, i0, ct0, take_profit=0.0, stop_loss=-0.02, max_hold_days=5, stop_price_abs=ct0 - 4.0 * atr)
    po, _, ro = BE._simulate_exit_path(k, i0 + 1, ot1, take_profit=0.0, stop_loss=-0.02, max_hold_days=5, stop_price_abs=ot1 - 4.0 * atr)
    if pc is None or po is None:
        continue
    rows.append(dict(date=d, code=code, score=float(r["score"]), gap=ot1 / ct0 - 1.0,
                     r_close=pc / ct0 - 1.0, r_open=po / ot1 - 1.0, why_c=rc, why_o=ro))
df = pd.DataFrame(rows)
print("usable", len(df))
if len(df):
    print()
    print("overnight gap close(T)->open(T+1): mean %+.4f%%  median %+.4f%%  up %.1f%%" % (100 * df.gap.mean(), 100 * df.gap.median(), 100.0 * (df.gap > 0).mean()))
    print()
    print("%-24s %10s %10s %8s" % ("entry", "mean", "median", "win"))
    print("%-24s %+9.4f%% %+9.4f%% %7.1f%%" % ("buy T close (LIVE)", 100 * df.r_close.mean(), 100 * df.r_close.median(), 100.0 * (df.r_close > 0).mean()))
    print("%-24s %+9.4f%% %+9.4f%% %7.1f%%" % ("buy T+1 open (BACKTEST)", 100 * df.r_open.mean(), 100 * df.r_open.median(), 100.0 * (df.r_open > 0).mean()))
    print()
    print("per-trade haircut: %+.4f pp ; total over %d trades: %+.2f pp" % (100 * (df.r_close.mean() - df.r_open.mean()), len(df), 100 * (df.r_close.sum() - df.r_open.sum())))
    print()
    print("exit reasons (T close):", df.why_c.value_counts().to_dict())
    print("exit reasons (T+1 open):", df.why_o.value_counts().to_dict())
    print()
    df["yr"] = df["date"].str[:4]
    for y, g in df.groupby("yr"):
        print("%s n=%d close=%+.4f%% open=%+.4f%%" % (y, len(g), 100 * g.r_close.mean(), 100 * g.r_open.mean()))
