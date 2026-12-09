# -*- coding: utf-8 -*-
"""只读审计 config.yml 的键卫生：标注惰性兼容键与可能有生产读取方的键。

本脚本是【标注工具】，不是【激活工具】：它既不修改 config.yml，也不把任何
惰性键变成生产开关；只是用 grep 源码的简单方式提示哪些键在 Python 源码里
另有读取痕迹。输出为稳定文本，可直接重定向/比对。

用法：python -X utf8 scripts/audit_config_hygiene.py
"""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.yml"
SELF = Path(__file__).resolve()
SOURCES = [
    ROOT / "core",
    ROOT / "strategies",
    ROOT / "scripts",
    ROOT / "reports",
    ROOT / "feedback",
]
KEY_RE = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_-]*)\s*:", re.UNICODE)

# 已知惰性键（2026-12-09 全仓走查）：无 Python 生产读取方，仅为外部宿主兼容保留。
INERT_KEYS = {
    "long_term.hold_period": "无 Python 生产读取方；strategies/long_term.py 仅读入属性未用于决策",
    "long_term.hold_period.min_months": "无 Python 生产读取方；保留兼容",
    "long_term.hold_period.max_months": "无 Python 生产读取方；保留兼容",
    "model.version_dir": "无 Python 生产读取方；生产权重目录由 core/scoring_model.py 写死",
    "model.min_records_for_optimize": "无 Python 生产读取方；优化阈值在 feedback/optimizer.py 硬编码",
    "notifications.console": "无 Python 生产读取方；实际推送由外部宿主代管",
}


def load_source_text():
    """把受审生产目录的 .py 拼成一份文本，供简单 grep 使用。"""
    chunks = []
    for folder in SOURCES:
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.py")):
            # 排除自身、归档探针：它们不属于生产读取方，避免污染审计。
            if path.resolve() == SELF:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith("archive/") or path.name.startswith("_probe"):
                continue
            try:
                chunks.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                print("WARN 读取源码失败（忽略）：%s：%s" % (rel, exc))
    return "\n".join(chunks)


def parse_keys(lines):
    """按缩进栈把 YAML 行解析成 full.path -> 行号，忽略注释与列表项。"""
    seen = {}
    stack = []  # [(indent, name), ...]
    for lineno, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = KEY_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        indent = len(line) - len(line.lstrip(" \t"))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        full = ".".join([item[1] for item in stack] + [name])
        stack.append((indent, name))
        seen.setdefault(full, lineno)
    return seen


def main():
    try:
        lines = CONFIG.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        print("ERROR 读取 config.yml 失败：%s" % exc)
        return 2

    src = load_source_text()
    seen = parse_keys(lines)

    print("=== config.yml 配置卫生审计（只读标注，不激活任何键）===")
    print("扫描范围：%s" % "、".join(p.relative_to(ROOT).as_posix() for p in SOURCES))
    print("顶层段：%d；去重键：%d" % (len({k.split(".")[0] for k in seen}), len(seen)))
    print("")
    print("--- 已知惰性键（无 Python 生产读取方；仅为兼容保留）---")
    for name in sorted(INERT_KEYS):
        if name in seen:
            print("[INERT] %-42s 行%-4d %s" % (name, seen[name], INERT_KEYS[name]))
        else:
            print("[INERT] %-42s 未在 config.yml 找到（键可能已迁移）" % name)
    print("")
    print("--- 其他键：源码 grep 提示（仅线索，非结论；不激活任何键）---")
    for name in sorted(seen):
        if name in INERT_KEYS:
            continue
        leaf = name.split(".")[-1]
        # 简单 grep：按完整键名或叶子名在源码中出现次数提示是否可能有读取方。
        full_hits = src.count(name)
        leaf_hits = src.count(leaf)
        verdict = "有源码提及" if (full_hits or leaf_hits) else "未见源码提及"
        print("[%s] %-42s 行%-4d 全键%d次/叶键%d次" % (verdict, name, seen[name], full_hits, leaf_hits))
    print("")
    print("说明：本审计为标注而非激活——不改配置、不改源码、不启用任何惰性键；")
    print("      grep 命中仅提示可能存在读取方，需人工核对确认是否为生产路径。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
