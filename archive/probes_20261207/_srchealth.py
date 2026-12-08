
import os, sys, time, json, sqlite3, traceback
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault('PYTHONIOENCODING', 'utf-8')
from core.data_engine import DataEngine

def t(label, fn):
    t0 = time.time()
    try:
        v = fn()
        dt = time.time() - t0
        if hasattr(v, 'shape'):
            info = f'{type(v).__name__} rows={v.shape[0]} cols={v.shape[1]}'
        elif isinstance(v, dict):
            info = f'dict keys={list(v.keys())[:6]}'
        elif isinstance(v, (list, tuple)):
            info = f'{type(v).__name__} len={len(v)}'
        else:
            info = repr(v)[:120]
        print(f'[OK] {label:34s} {dt:7.2f}s  {info}')
        return v
    except Exception as e:
        print(f'[ERR] {label:34s} {time.time()-t0:7.2f}s  {type(e).__name__}: {str(e)[:150]}')
        return None

eng = DataEngine(initialize_legacy=False)
print('=== 1. 源状态登记表（初始）===')
print(json.dumps(eng.get_data_source_summary(), ensure_ascii=False, indent=1)[:2000])

print('\n=== 2. 实时行情（全市场，尾盘选股的唯一必需源）===')
q = t('get_all_quotes()', lambda: eng.get_all_quotes())
if q is not None and hasattr(q, 'attrs'):
    print('   attrs:', {k: (str(v)[:60] if not isinstance(v, (list, tuple)) else f'tuple[{len(v)}]') for k, v in q.attrs.items()})
    if 'quote_time' in q.columns:
        print('   quote_time 范围:', q['quote_time'].min(), '->', q['quote_time'].max())

print('\n=== 3. K线（策略 95.5% 权重来源）===')
t('get_kline(600519, cache_only)', lambda: eng.get_kline('600519', require_provenance=True, cache_only=True))
t('get_kline(600519, live)', lambda: eng.get_kline('600519'))

print('\n=== 4. 因子辅助源（合计权重 4.52%）===')
t('get_dragon_tiger(600519)', lambda: eng.get_dragon_tiger('600519'))
t('fund flow', lambda: eng.get_fund_flow('600519') if hasattr(eng, 'get_fund_flow') else 'no method')
print('   has get_capital_flow:', hasattr(eng, 'get_capital_flow'))
for m in ['get_capital_flow', 'get_money_flow', 'get_ths_hot_stocks', 'get_concept_blocks', 'get_north_flow_accumulated']:
    print('  ', m, hasattr(eng, m))

print('\n=== 5. 零权重源（不影响选股，仅影响展示/报告）===')
t('get_financial_snapshot(600519)', lambda: eng.get_financial_snapshot('600519'))
t('get_north_flow_summary()', lambda: eng.get_north_flow_summary())

print('\n=== 6. 源状态登记表（跑完）===')
s = eng.get_data_source_summary()
print(json.dumps(s, ensure_ascii=False, indent=1)[:3000])
