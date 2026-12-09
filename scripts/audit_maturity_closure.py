# -*- coding: utf-8 -*-
"""放行闭环审计（只读）：把「报价代理成熟度」与「账本成交 + 成本证据」严格分开。

设计红线
--------
* 只读取 `data/run_state/v5_acceptance_latest.json`（也兼容旧名
  `v5_production_acceptance.json`），不写、不删、不改任何源文件。
* `shadow_maturity`（报价代理成熟度）是**研究指标**：即使 status=available、
  verified_runs 很多，也**绝不**升级为 production_ready 的放行证据。其 notice
  原文即写明「不参与 production_ready」。
* 真正的放行依据是 `manual_execution_maturity`（人工成交账本）与
  `model_challenger_maturity`（同口径成本证据 / 独立样本外验证）中的
  status / verified_runs / costs_applied / notice，外加 `production_ready` 顶层开关。
* 样本不足（verified_runs 缺失或低于阈值、账本未配置、模型证据 unavailable）
  一律明说 insufficient，不做任何「默认通过」推断。

异常不得阻断：任何读取/解析异常都转成报告中的一行说明，返回码仍为 0。

用法：
    python -X utf8 scripts/audit_maturity_closure.py
    python -X utf8 scripts/audit_maturity_closure.py --input <path.json>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_INPUTS = (
    ROOT / 'data' / 'run_state' / 'v5_acceptance_latest.json',
    ROOT / 'data' / 'run_state' / 'v5_production_acceptance.json',
)
# 放行所需的样本下限：少于该值一律 insufficient（研究样本不算放行样本）。
MIN_RELEASE_VERIFIED_RUNS = 3

MUTURITY_KEYS = (
    'shadow_maturity',
    'model_challenger_maturity',
    'manual_execution_maturity',
    'production_ready',
)


def resolve_input(explicit=None):
    """按显式路径 -> 当前文件名 -> 旧文件名的顺序找第一个存在的只读输入。"""
    if explicit:
        candidate = Path(explicit)
        if not candidate.is_file():
            raise FileNotFoundError(f'验收文件不存在: {candidate}')
        return candidate
    for candidate in DEFAULT_INPUTS:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError('未找到验收文件: ' + ' / '.join(str(p) for p in DEFAULT_INPUTS))


def load_acceptance(path):
    """只读打开并解析 JSON；任何异常原样抛出，由调用方降级处理。"""
    with open(path, 'r', encoding='utf-8') as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError('验收文件顶层必须是 JSON 对象')
    return data


def _verified_runs(value):
    """返回 (显示值, 是否为可用整数样本数)。bool/脏值不算。"""
    if isinstance(value, bool) or value is None:
        return ('缺失', False)
    if isinstance(value, int):
        return (value, value >= 0)
    if isinstance(value, float) and value.is_integer():
        return (int(value), True)
    return (str(value), False)


def _costs_label(value):
    if isinstance(value, bool):
        return '已应用' if value else '未应用'
    return str(value)


def _notice(value):
    text = str(value).strip() if value is not None else ''
    return text if text else '（无）'


def verdict_for(data):
    """计算放行结论。代理数据只参与展示，不参与 verdict。

    返回 (verdict, reasons)；verdict ∈ insufficient / research_only / execution_verified。
    """
    reasons = []
    if data.get('production_ready') is not True:
        reasons.append('production_ready 顶层开关未开启')

    manual = data.get('manual_execution_maturity')
    if not isinstance(manual, dict) or manual.get('status') != 'configured':
        reasons.append('人工成交账本未配置或状态非 configured')

    model = data.get('model_challenger_maturity')
    if not isinstance(model, dict) or model.get('status') != 'verified':
        reasons.append('模型挑战者证据状态非 verified（独立样本外验证缺失）')
    else:
        if model.get('costs_applied') is not True:
            reasons.append('模型挑战者未应用统一成交成本口径')
        runs, usable = _verified_runs(model.get('verified_runs'))
        if not usable or runs < MIN_RELEASE_VERIFIED_RUNS:
            reasons.append(f'放行样本不足：模型挑战者 verified_runs={runs} < {MIN_RELEASE_VERIFIED_RUNS}')

    if reasons:
        return ('insufficient', reasons)

    shadow = data.get('shadow_maturity')
    if isinstance(shadow, dict) and shadow.get('status') == 'available':
        # 只有账本 + 成本证据齐全时才可能打这个 verdict；代理数据本身仍非依据。
        return ('execution_verified', ['账本成交与成本证据齐全；报价代理数据仅作研究参考'])
    return ('research_only', ['账本与成本证据齐全，但无可用报价代理研究数据'])


def _render_block(title, block, *, include_verified_runs=True, include_costs=True):
    lines = ['', f'[{title}]']
    if not isinstance(block, dict):
        lines.append('  数据缺失或格式异常: ' + repr(block))
        return lines
    status = block.get('status')
    lines.append('  status: ' + (str(status) if status is not None else '（缺失）'))
    if include_verified_runs:
        runs, usable = _verified_runs(block.get('verified_runs'))
        suffix = '' if usable else '  <脏值/缺失>'
        lines.append(f'  verified_runs: {runs}{suffix}')
    if include_costs:
        lines.append('  costs_applied: ' + _costs_label(block.get('costs_applied')))
    lines.append('  notice: ' + _notice(block.get('notice')))
    return lines


def build_report(data, source=None):
    """把验收 JSON 渲染成「放行闭环审计」文本。"""
    lines = [
        '放行闭环审计（只读）',
        '=' * 40,
        '数据源: ' + (str(source) if source else '（由调用方提供）'),
        '生产放行开关 production_ready: ' + str(data.get('production_ready')),
        '',
        '一、报价代理成熟度（研究，不参与放行）',
        '  说明: shadow_maturity 是冻结报价代理的研究指标；即使样本充足、',
        '  status=available，也绝不升级为放行证据。',
    ]
    lines.extend(_render_block('shadow_maturity', data.get('shadow_maturity')))
    lines.extend([
        '',
        '二、账本成交 + 成本证据（真正的放行依据）',
        '  说明: 人工成交账本（manual_execution_maturity）与同口径成本/独立',
        '  样本外证据（model_challenger_maturity）才参与放行判定。',
    ])
    lines.extend(_render_block('manual_execution_maturity', data.get('manual_execution_maturity'), include_costs=False))
    lines.extend(_render_block('model_challenger_maturity', data.get('model_challenger_maturity')))

    verdict, reasons = verdict_for(data)
    lines.extend(['', f'放行结论 (maturity verdict): {verdict}'])
    for reason in reasons:
        lines.append('  - ' + reason)
    if verdict == 'insufficient':
        lines.append('  - 样本不足已明示：不以代理样本或默认零值冒充放行证据。')
    return '\n'.join(lines)


def audit(path=None, data=None):
    """主入口：返回 (report_text, verdict)。异常不抛出，降级为文本报告。"""
    try:
        if data is None:
            source = resolve_input(path)
            data = load_acceptance(source)
        else:
            source = path or '（内存输入）'
        return build_report(data, source), verdict_for(data)[0]
    except Exception as exc:  # 异常不得阻断
        message = f'{type(exc).__name__}: {exc}'
        report = '\n'.join([
            '放行闭环审计（只读）', '=' * 40,
            '读取验收数据失败: ' + message,
            '放行结论 (maturity verdict): insufficient',
            '  - 样本不足/数据不可读：不做任何默认放行推断。',
        ])
        return report, 'insufficient'


def main(argv=None):
    parser = argparse.ArgumentParser(description='只读放行闭环审计')
    parser.add_argument('--input', dest='input_path', default=None, help='验收 JSON 路径（默认自动发现）')
    args = parser.parse_args(argv)
    report, _ = audit(args.input_path)
    print(report)
    return 0


if __name__ == '__main__':
    sys.exit(main())
