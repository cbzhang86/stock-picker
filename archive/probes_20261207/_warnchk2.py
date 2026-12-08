import os, sys, io, logging, contextlib
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT); os.chdir(ROOT)
import yaml
cfg = yaml.safe_load(open('config.yml', encoding='utf-8'))
st = cfg['short_term']
print('short_term keys', list(st.keys()))
print('weights keys', list((st.get('weights') or {}).keys())[:20])
w = st.get('weights')
print('nested?', any(isinstance(v, dict) for v in (w or {}).values()))
log = io.StringIO(); h = logging.StreamHandler(log); h.setLevel(logging.WARNING)
logging.getLogger().addHandler(h); logging.getLogger().setLevel(logging.WARNING)
from core.scoring_model import ScoringModel
m = ScoringModel(weights=w, sell_config=st.get('sell', {}))
print('warn text:', repr(log.getvalue()[:300]))
print('eff sum', round(sum(m.get_weights('short').values()), 6))
