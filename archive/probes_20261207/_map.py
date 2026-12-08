
import os, sys, sqlite3, json
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
c = sqlite3.connect(os.path.join(ROOT, 'data', 'cache', 'universe_v5.db'))
print('universe_snapshot_v5 全部行:', c.execute('select observed_at, source, count from universe_snapshot_v5 order by observed_at').fetchall())
print('codes 行数:', c.execute('select count(*) from universe_codes_v5').fetchone()[0])
c.close()

print()
print('=== 权重 → 数据源 依赖映射 ===')
w = json.load(open(os.path.join(ROOT, 'data', 'weights', 'v1.json'), encoding='utf-8'))['short']
kline = ['liq_dev','vol_dev','reversal_20d','volatility','momentum','technical','volume_price']
flow = ['capital_flow']
dt = ['dragon_tiger']
zero = [k for k, v in w.items() if not v]
print('日线派生合计 %.4f ->' % sum(w[k] for k in kline), kline)
print('资金流合计 %.4f ->' % sum(w[k] for k in flow), flow)
print('龙虎榜合计 %.4f ->' % sum(w[k] for k in dt), dt)
print('零权重:', zero)
