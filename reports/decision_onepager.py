# -*- coding: utf-8 -*-
"""决策一页纸（2026-12-09 易用性 #3）：把策略已写出的 run_context 压成一屏决策依据。

只读 data/reports/run_context_{YYYYMMDD}.json；不重跑策略、不联网、不改任何上游文件。
与市场简报互补：简报讲"发生了什么"，本页讲"为何这样决策、当时的开关取值"。
任何异常都降级为"未知"文本 + warning 日志，绝不阻断选股或简报交付。
"""
import json
import logging
import os
from typing import Optional, Tuple

from core.numeric import is_finite, opt_float, sanitize_nan
from core.trading_calendar import beijing_now

logger = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_REPORTS_DIR = os.path.join(_ROOT, 'data', 'reports')
_UNKNOWN = '未知'


def _normalize_date(date_str) -> str:
    if date_str:
        raw = str(date_str).strip()
        compact = raw.replace('-', '')
        if compact.isdigit() and len(compact) == 8:
            return compact
        return raw[:32]
    return beijing_now().strftime('%Y%m%d')


def load_run_context(date_str=None, reports_dir=None) -> Optional[dict]:
    """只读读取 run_context JSON；缺失/损坏/非 dict 一律返回 None（只 warning）。"""
    try:
        day = _normalize_date(date_str)
        directory = reports_dir or _DEFAULT_REPORTS_DIR
        path = os.path.join(directory, f'run_context_{day}.json')
        with open(path, 'r', encoding='utf-8') as f:
            ctx = json.load(f)
        return ctx if isinstance(ctx, dict) else None
    except FileNotFoundError:
        logger.warning(f'决策一页纸：run_context 不存在（{_normalize_date(date_str)}）')
    except Exception as e:
        logger.warning(f'决策一页纸：run_context 读取失败（不影响简报）: {str(e)[:100]}')
    return None


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _num(value, digits: int = 2) -> Optional[float]:
    """契约 A/B：非有限值一律 None，绝不伪造 0。"""
    if not is_finite(value):
        return None
    return round(float(value), digits)


def _int(value) -> Optional[int]:
    number = _num(value, 0)
    return int(number) if number is not None else None


def _num_text(value, digits: int = 2, suffix: str = '') -> str:
    number = _num(value, digits)
    if number is None:
        return _UNKNOWN
    text = f'{number:.{digits}f}'
    if digits > 0:
        text = text.rstrip('0').rstrip('.')
    return text + suffix


def _bool_text(value) -> str:
    if value is True:
        return '是'
    if value is False:
        return '否'
    return _UNKNOWN


def _str(value, limit: int = 100) -> Optional[str]:
    return None if value is None else str(value)[:limit]


def _build_payload(ctx: dict, day: str, note: Optional[str]) -> dict:
    market = _as_dict(ctx.get('market'))
    thresholds = _as_dict(ctx.get('thresholds'))
    regime = _as_dict(ctx.get('regime'))
    ensemble = _as_dict(ctx.get('ensemble'))
    gate = _as_dict(regime.get('market_gate'))
    vol_breaker = _as_dict(regime.get('vol_breaker'))
    streak = _as_dict(regime.get('losing_streak'))
    killswitch = _as_dict(regime.get('killswitch'))
    momentum = _as_dict(regime.get('momentum_filter'))
    crowding = _as_dict(regime.get('crowding'))
    src = _as_dict(ctx.get('data_source_status'))

    failed = [_str(_as_dict(v).get('label') or k, 40)
              for k, v in src.items()
              if isinstance(v, dict) and v.get('available') is False]
    degraded = [_str(_as_dict(v).get('label') or k, 40)
                for k, v in src.items()
                if isinstance(v, dict) and v.get('available') is not False
                and v.get('degraded') is True]

    recs = ctx.get('recommended')
    recs_list = [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []
    scores = [s for s in (opt_float(r.get('score')) for r in recs_list)
              if s is not None and is_finite(s)]

    dropped = []
    dropped_raw = ensemble.get('dropped')
    if isinstance(dropped_raw, list):
        for item in dropped_raw[:20]:
            row = _as_dict(item)
            dropped.append({'code': _str(row.get('code'), 20),
                            'score': _num(row.get('score')),
                            'delta': _num(row.get('delta'))})

    status = _str(ctx.get('publication_status'), 40)
    open_flag = gate.get('open')
    policy = ensemble.get('policy_enabled')
    return {
        'date': day,
        'run_id': _str(ctx.get('run_id'), 32),
        'available': bool(ctx),
        'note': note,
        'decision': {'status': status, 'formal': (status == 'formal') if status else None},
        'market': {'level': _str(market.get('level'), 40), 'total': _num(market.get('total'))},
        'thresholds': {
            'effective_min_score': _num(thresholds.get('effective_min_score')),
            'effective_top_n': _int(thresholds.get('effective_top_n')),
            'config_min_score': _num(thresholds.get('config_min_score')),
        },
        'market_gate': {
            'open': open_flag if isinstance(open_flag, bool) else None,
            'breadth': _num(gate.get('breadth')),
            'top_n': _int(gate.get('top_n')),
            'reason': _str(gate.get('reason'), 160),
        },
        'ensemble': {
            'policy_enabled': policy if isinstance(policy, bool) else None,
            'conflict_action': _str(ensemble.get('conflict_action'), 40),
            'dropped': dropped,
            'dropped_count': len(dropped_raw) if isinstance(dropped_raw, list) else None,
        },
        'regime': {
            'skip': regime.get('skip') if isinstance(regime.get('skip'), bool) else None,
            'position_scale': _num(regime.get('position_scale')),
            'vol_breaker': {
                'triggered': vol_breaker.get('triggered')
                             if isinstance(vol_breaker.get('triggered'), bool) else None,
                'median_abs_pct': _num(vol_breaker.get('median_abs_pct')),
            },
            'losing_streak': {
                'triggered': streak.get('triggered')
                             if isinstance(streak.get('triggered'), bool) else None,
                'scale': _num(streak.get('scale')),
            },
            'killswitch': {
                'triggered': killswitch.get('triggered')
                             if isinstance(killswitch.get('triggered'), bool) else None,
                'cum_return': _num(killswitch.get('cum_return')),
                'n_days': _int(killswitch.get('n_days')),
            },
            'momentum_filter': {
                'before': _int(momentum.get('before')),
                'after': _int(momentum.get('after')),
                'removed': _int(momentum.get('removed')),
            },
            'crowding': {
                'breaker': crowding.get('breaker')
                           if isinstance(crowding.get('breaker'), bool) else None,
                'reason': _str(crowding.get('reason'), 120),
                'scale': _num(crowding.get('scale')),
            },
        },
        'source_status': {
            'failed': failed,
            'degraded': degraded,
            'summary': f'失败 {len(failed)} / 受限 {len(degraded)}',
        },
        'recommendations': {
            'count': len(recs_list) if ctx else None,
            'top_score': max(scores) if scores else None,
        },
        'stop_reason': _str(ctx.get('stop_reason'), 200),
    }


def _render(payload: dict) -> str:
    d = payload
    decision = d['decision']
    thresholds = d['thresholds']
    gate = d['market_gate']
    ensemble = d['ensemble']
    regime = d['regime']
    vol = regime['vol_breaker']
    streak = regime['losing_streak']
    killswitch = regime['killswitch']
    momentum = regime['momentum_filter']
    crowd = regime['crowding']
    source = d['source_status']
    recs = d['recommendations']
    status_text = '正式（formal）' if decision['formal'] is True else (
        '候选（candidate_only）' if decision['formal'] is False else _UNKNOWN)
    action = ensemble['conflict_action'] or _UNKNOWN
    dropped_codes = '、'.join(str(x['code'] or _UNKNOWN) for x in ensemble['dropped'][:5])
    dropped_text = f"（{dropped_codes}）" if dropped_codes else ''
    lines = [
        '📋 决策一页纸（决策依据，与简报互补）',
        '─' * 40,
        f"日期 {d['date']} ｜ run_id {d['run_id'] or _UNKNOWN} ｜ 决策状态 {status_text}",
        f"市场 {d['market']['level'] or _UNKNOWN}（总分 {_num_text(d['market']['total'])}） ｜ "
        f"生效门槛 最低分 {_num_text(thresholds['effective_min_score'])} / "
        f"配置 {_num_text(thresholds['config_min_score'])} / "
        f"上限 {_num_text(thresholds['effective_top_n'], 0)} 只",
        f"市场宽度闸门 {_bool_text(gate['open'])} ｜ 宽度 {_num_text(gate['breadth'])} ｜ "
        f"建议只数 {_num_text(gate['top_n'], 0)} ｜ 原因 {gate['reason'] or _UNKNOWN}",
        f"集成策略 {'启用' if ensemble['policy_enabled'] is True else ('未启用' if ensemble['policy_enabled'] is False else _UNKNOWN)} ｜ "
        f"冲突动作 {action} ｜ 被丢弃 {_num_text(ensemble['dropped_count'], 0)} 只{dropped_text}",
        f"风控 killswitch {_bool_text(killswitch['triggered'])}"
        f"（累计 {_num_text(killswitch['cum_return'])}% / {_num_text(killswitch['n_days'], 0)} 日） ｜ "
        f"仓位压缩 {_num_text(regime['position_scale'])} ｜ 跳市 {_bool_text(regime['skip'])}",
        f"regime 波动断路器 {_bool_text(vol['triggered'])}"
        f"（中位绝对涨跌 {_num_text(vol['median_abs_pct'])}%） ｜ "
        f"连亏 {_bool_text(streak['triggered'])}（scale {_num_text(streak['scale'])}）",
        f"        动量过滤 {_num_text(momentum['before'], 0)} → {_num_text(momentum['after'], 0)}"
        f"（移除 {_num_text(momentum['removed'], 0)}） ｜ "
        f"拥挤度 {_bool_text(crowd['breaker'])}（scale {_num_text(crowd['scale'])}，"
        f"原因 {crowd['reason'] or _UNKNOWN}）",
        f"数据源降级摘要 {source['summary']}；明细见简报首屏警示（本页不重复全文）",
        f"推荐 {_num_text(recs['count'], 0)} 只 ｜ 最高分 {_num_text(recs['top_score'])} ｜ "
        f"停推原因 {d['stop_reason'] or '无'}",
    ]
    if d['note']:
        lines.append(f'⚠️ {d["note"]}')
    return '\n'.join(lines)


def build_decision_onepager(date_str=None, reports_dir=None) -> Tuple[str, dict]:
    """返回 (一页纸文本, 同内容结构化 payload)。只从 run_context 抽取，不重跑策略。"""
    day = _normalize_date(date_str)
    ctx = load_run_context(day, reports_dir)
    note = None
    if ctx is None:
        note = 'run_context 缺失或损坏，决策依据无法追溯（仅警告，不影响简报）'
    try:
        payload = _build_payload(ctx or {}, day, note)
        return _render(payload), sanitize_nan(payload)
    except Exception as e:
        logger.warning(f'决策一页纸渲染失败（不影响简报）: {str(e)[:100]}')
        payload = _build_payload({}, day, '决策一页纸渲染异常，详见日志')
        return _render(payload), sanitize_nan(payload)
