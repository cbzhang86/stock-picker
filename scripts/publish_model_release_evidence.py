"""Publish a human-approved V5 model release evidence package.

The draft produced by core.model_release_package_v5.create_model_release_draft has all
human review flags false. After the four review artifacts are signed, run this script
to freeze them into the production path consumed by the scheduler gate. It never
modifies review flags and never skips the audit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.model_release_evidence_v5 import audit_model_release_evidence

ARTIFACT_PREFIXES = (
    'ledger_snapshot', 'comparison_report',
    'annual_review', 'regime_review', 'multiple_testing_review', 'manual_approval',
)
DEFAULT_OUTPUT = ROOT / 'data' / 'run_state' / 'v5_model_release_evidence.json'


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def publish_model_release_evidence(draft_path, output_path=DEFAULT_OUTPUT, *,
                                   minimum_oos_days=60, replace=False):
    """Audit a reviewed draft, copy its artifacts, and publish the final evidence."""
    draft_path = Path(draft_path).resolve(strict=True)
    output_path = Path(output_path).resolve()
    if output_path == draft_path:
        raise ValueError('定稿证据不能覆盖草稿文件')
    evidence = json.loads(draft_path.read_text(encoding='utf-8'))
    if not isinstance(evidence, dict):
        raise ValueError('模型证据草稿不是 JSON 对象')

    ready, reasons, _ = audit_model_release_evidence(
        draft_path, minimum_oos_days=minimum_oos_days)
    if not ready:
        raise ValueError('模型证据草稿未通过审计，拒绝发布: ' + '; '.join(reasons))

    output_dir = output_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    published = dict(evidence)
    for prefix in ARTIFACT_PREFIXES:
        path_key = prefix + '_path'
        sha_key = prefix + '_sha256'
        declared, expected = evidence.get(path_key), evidence.get(sha_key)
        if not isinstance(declared, str) or not declared.strip() or not isinstance(expected, str):
            raise ValueError(prefix + ' 证据路径或摘要缺失')
        source = Path(declared)
        if not source.is_absolute():
            source = draft_path.parent / source
        source = source.resolve(strict=True)
        actual = _sha256(source)
        if actual != expected:
            raise ValueError(prefix + ' 证据摘要与文件不符: ' + str(source))
        target = output_dir / (prefix + '_' + expected[:16] + source.suffix)
        if target.exists():
            if _sha256(target) != expected and not replace:
                raise FileExistsError('证据文件同名但内容不符，拒绝覆盖: ' + str(target))
            if _sha256(target) != expected:
                shutil.copy2(source, target)
        else:
            shutil.copy2(source, target)
        published[path_key] = str(target.resolve())

    text = json.dumps(published, ensure_ascii=False, sort_keys=True, indent=2) + chr(10)
    if output_path.exists() and not replace:
        raise FileExistsError('定稿模型证据已存在，如需覆盖请显式传 --replace: ' + str(output_path))
    temporary = output_path.with_name(output_path.name + '.publish.tmp')
    try:
        temporary.write_text(text, encoding='utf-8')
        ready, reasons, _ = audit_model_release_evidence(
            temporary, minimum_oos_days=minimum_oos_days)
        if not ready:
            raise ValueError('定稿路径重审计未通过，拒绝发布: ' + '; '.join(reasons))
        os.replace(temporary, output_path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return output_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--draft', type=Path, required=True, help='人工复核后的草稿证据 JSON')
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--minimum-oos-days', type=int, default=60)
    parser.add_argument('--replace', action='store_true', help='允许覆盖已有定稿证据/同名产物')
    args = parser.parse_args(argv)
    try:
        path = publish_model_release_evidence(
            args.draft, args.output, minimum_oos_days=args.minimum_oos_days,
            replace=args.replace)
    except (OSError, ValueError) as exc:
        print('模型证据发布失败: ' + str(exc), file=sys.stderr)
        return 2
    print('已发布定稿模型证据: ' + str(path))
    return 0


if __name__ == '__main__':
    sys.exit(main())
