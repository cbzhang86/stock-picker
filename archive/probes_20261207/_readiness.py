# -*- coding: utf-8 -*-
import json, io, os, sqlite3, sys
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

print("=== 1. 交易日历 ===")
cal = json.load(io.open("data/cache/trade_calendar.json", encoding="utf-8"))
years = cal.get("years", {})
d2026 = years.get("2026", [])
print("updated", cal.get("updated"), "2026 days", len(d2026))
for d in ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-31"]:
    print("  ", d, "in calendar:", d in d2026)

print("=== 2. K线缓存最新 ===")
con = sqlite3.connect("data/cache/kline_cache.db")
for row in con.execute("SELECT date, COUNT(*) FROM kline_cache GROUP BY date ORDER BY date DESC LIMIT 4"):
    print("  ", row)
mn, mx, n, c = con.execute("SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT code) FROM kline_cache").fetchone()
print("  范围", mn, "->", mx, "行", n, "只", c)
con.close()

print("=== 3. 宽度闸门 ===")
from core.market_gate import MarketGate
g = MarketGate()
for d in ["2026-12-04", "2026-12-07", "2026-12-08"]:
    r = g.evaluate(d)
    print("  ", d, "open=", r["open"], "breadth=", round(r["breadth"], 4) if r["breadth"] is not None else None, "top_n=", r["top_n"])
print("  配置 breadth_min", g.breadth_min, "tiers", g.top_n_tiers)

print("=== 4. 权重 ===")
from core.scoring_model import ScoringModel
w = ScoringModel().get_weights("short")
print("  sum", round(sum(w.values()), 6), "hot_theme", w.get("hot_theme"))
print("  ", json.dumps({k: round(v, 4) for k, v in sorted(w.items(), key=lambda kv: -kv[1]) if v > 0}, ensure_ascii=False))

print("=== 5. 卖出纪律（config）===")
import yaml
cfg = yaml.safe_load(io.open("config.yml", encoding="utf-8"))
st = cfg["short_term"]
print("  sell", json.dumps(st["sell"], ensure_ascii=False))
print("  buy.max_candidates", st["buy"].get("max_candidates"), "min_score", st["buy"].get("min_score"))
print("  dynamic_min_score", st["buy"].get("dynamic_min_score"))
print("  market_gate", json.dumps(st.get("market_gate", {}), ensure_ascii=False))

print("=== 6. 股票池快照 ===")
con = sqlite3.connect("data/cache/universe_v5.db")
for row in con.execute("SELECT observed_at, source, n FROM universe_snapshot_v5 ORDER BY id DESC LIMIT 3"):
    print("  ", row)
con.close()

print("=== 7. 今日预测 ===")
con = sqlite3.connect("data/db/predictions.db")
for row in con.execute("SELECT date, COUNT(*) FROM predictions GROUP BY date ORDER BY date DESC LIMIT 3"):
    print("  ", row)
con.close()

print("=== 8. 模型口径熔断前置 ===")
from strategies.short_term import ShortTermStrategy
s = ShortTermStrategy(st)
print("  ", s.describe()[:400])