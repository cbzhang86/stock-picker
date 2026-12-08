import os, sys, logging
ROOT = os.path.abspath(os.path.dirname(__file__) + '/../..')
sys.path.insert(0, ROOT)
os.chdir(ROOT)
records = []
class Cap(logging.Handler):
    def emit(self, rec):
        records.append((rec.levelname, rec.getMessage()))
logging.getLogger().addHandler(Cap())
logging.getLogger().setLevel(logging.DEBUG)
import yaml
from strategies.short_term import ShortTermStrategy
from strategies.long_term import LongTermStrategy
cfg = yaml.safe_load(open('config.yml', encoding='utf-8'))
st = ShortTermStrategy(cfg['short_term'])
lt = LongTermStrategy(cfg['long_term'])
print('--- short-term records containing 权重 ---')
for lvl, msg in records:
    if '权重' in msg: print(lvl, msg[:160])
print('effective short sum', round(sum(st.scoring_model.get_weights('short').values()), 9))
print('effective long sum', round(sum(lt.scoring_model.get_weights('long').values()), 9))
print('short top_n', st.top_n, 'min_score', st.min_score, 'gate', st._gate_enabled)