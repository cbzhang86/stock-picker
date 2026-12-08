import os, sys, json, logging
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
os.chdir(ROOT)
logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
import yaml
from core.scoring_model import ScoringModel
cfg = yaml.safe_load(open('config.yml', encoding='utf-8'))
w = cfg['short_term']['weights']
print('config weights keys', len(w), 'sum', round(sum(float(x or 0) for x in w.values()), 9))
v = json.load(open('data/weights/v1.json', encoding='utf-8'))
print('v1 top keys', list(v.keys()))
for k, d in v.items():
    print('  ', k, 'n=', len(d), 'sum=', round(sum(float(x or 0) for x in d.values()), 6))
short_v = v.get('short') or {}
keys = set(w) | set(short_v)
bad = [(k, float(w.get(k) or 0), float(short_v.get(k) or 0)) for k in sorted(keys) if abs(float(w.get(k) or 0) - float(short_v.get(k) or 0)) > 1e-9]
print('mismatched:', bad)
print('equiv short:', ScoringModel._weights_equivalent(w, short_v))
print('equiv any:', any(ScoringModel._weights_equivalent(w, d) for d in v.values() if isinstance(d, dict)))
sm = ScoringModel(weights=w)
print('effective sum', round(sum(sm.get_weights('short').values()), 9))