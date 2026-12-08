import os, sys, json, yaml, datetime
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
cfg = yaml.safe_load(open(os.path.join(ROOT,'config.yml'), encoding='utf-8'))
st = cfg['short_term']
print('buy.max_candidates =', st['buy'].get('max_candidates'))
print('buy.min_score      =', st['buy'].get('min_score'))
print('buy.dyn_min_score  =', st['buy'].get('dynamic_min_score'))
print('buy.market_gate    =', json.dumps(st['buy'].get('market_gate'), ensure_ascii=False, sort_keys=True))
print('sell               =', json.dumps(st.get('sell'), ensure_ascii=False, sort_keys=True))
from core.market_gate import MarketGate
g = MarketGate(st['buy'].get('market_gate') or {})
for d in ('2026-12-07','2026-12-08','2026-12-09','2026-12-10'):
    r = g.evaluate(d)
    print(d, 'open=%s breadth=%.4f top_n=%s' % (r['open'], r['breadth'] if r['breadth'] is not None else -1, r['top_n']))
from core.scoring_model import ScoringModel
w = ScoringModel(cfg).get_weights('short')
print('weights sum =', round(sum(w.values()), 10), 'hot_theme in w:', 'hot_theme' in w)
print('n weights =', len(w), 'max = %.4f' % max(w.values()))
from strategies.short_term import ShortTermStrategy
s = ShortTermStrategy(st)
print('top_n=%s min_score=%s gate_enabled=%s' % (s.top_n, s.min_score, getattr(s,'_gate_enabled',None)))
d = s.describe()
for line in d.split('\n'):
    if any(k in line for k in ('止盈','止损','只数','宽度','权重','因子')):
        print('DESC|', line.strip()[:220])