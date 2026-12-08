import os, sys, yaml, logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
from core.scoring_model import ScoringModel
cfg = yaml.safe_load(open(os.path.join(ROOT,'config.yml'), encoding='utf-8'))
st = cfg['short_term']
sm = ScoringModel(weights=st.get('weights'), sell_config=st.get('sell'))
w = sm.get_weights('short')
print('SUM %.12f' % sum(w.values()))
print('n', len(w), 'hot', w.get('hot_theme'), 'liq', round(w.get('liq_dev'),6))
print('src', 'v1.json' if sm.weights is not None else '?')