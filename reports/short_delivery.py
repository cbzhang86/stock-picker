"""Resolve the brief advertised by one short-picker subprocess."""
import hashlib
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path


CHILD_RESULT_PREFIX = 'V5_SHORT_RESULT '
HOST_BRIEFING_PREFIX = 'V5_HOST_BRIEFING '


def read_current_briefing(records, reports_dir, *, started_at, finished_at):
    """Validate origin, date, contents and the formal publication deadline."""
    if len(records) != 1:
        raise ValueError('本次选股进程须输出一条结果记录')
    record = json.loads(records[0])
    if not isinstance(record, dict) or type(record.get('version')) is not int or record['version'] != 1:
        raise ValueError('本次选股结果版本无效')
    completed = datetime.fromisoformat(record.get('completed_at_beijing', ''))
    day = started_at.date()
    if (completed.tzinfo is not None or not started_at <= completed <= finished_at or
            completed.date() != day or finished_at.date() != day or record.get('date') != day.isoformat()):
        raise ValueError('结果与本次北京时间运行区间不相符')
    status = record.get('status')
    result = {'version': 1, 'date': day.isoformat(), 'status': status, 'checked_at_beijing': finished_at.isoformat(),
              'evidence_status': record.get('evidence_status'),
              'briefing_path': None, 'briefing_sha256': None, 'briefing_text': None, 'valid_until_beijing': None}
    if status == 'no_new_report':
        if any(record.get(key) is not None for key in ('briefing_path', 'report_path', 'briefing_sha256', 'quote_cutoff')):
            raise ValueError('无本次产物的运行不得引用文件')
        return result
    if status not in ('formal', 'reference'):
        raise ValueError('本次简报状态无效')
    stem = f'short_{day:%Y%m%d}'
    if status == 'reference':
        stem += r'_attempt_([0-9]{12})'
        if record.get('quote_cutoff') is not None:
            raise ValueError('参考简报不得声明正式推荐截止时间')
    directory = Path(reports_dir).resolve()
    briefing = Path(record.get('briefing_path') or '')
    name = re.fullmatch(stem + r'_briefing\.md', briefing.name)
    if not briefing.is_absolute() or name is None:
        raise ValueError('简报路径与本次产物命名或输出目录不一致')
    path = briefing.resolve(strict=True)
    if path != directory / briefing.name:
        raise ValueError('简报不在本次输出目录')
    if status == 'reference':
        attempt = datetime.strptime(f'{day:%Y%m%d}{name[1]}', '%Y%m%d%H%M%S%f')
        if not started_at <= attempt <= completed:
            raise ValueError('参考简报尝试时点不在本次运行内')
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not raw or digest != record.get('briefing_sha256'):
        raise ValueError('本次简报内容与结果摘要不一致')
    if status == 'formal':
        cutoff = datetime.strptime(record.get('quote_cutoff') or '', '%Y%m%d%H%M%S')
        opening = datetime.combine(day, time(14, 45))
        valid_until = min(datetime.combine(day, time(14, 57)), cutoff + timedelta(seconds=120))
        if cutoff.date() != day or not cutoff <= completed or not opening <= completed < valid_until:
            raise ValueError('正式简报生成时点或行情截止时间无效')
        if finished_at >= valid_until:
            result['status'] = 'formal_expired'
            return result
        result['valid_until_beijing'] = valid_until.isoformat()
    result.update(briefing_path=str(path), briefing_sha256=digest, briefing_text=raw.decode('utf-8'))
    return result


def save_expired_reference(result, directory, at):
    """Write a new reference when a formal result expires during handoff."""
    from reports.short_reference import short_reference_briefing

    text = short_reference_briefing(at, '本次正式简报在调度交付前已过有效期。')
    path = Path(directory).resolve() / f'short_{at:%Y%m%d}_attempt_{at:%H%M%S%f}_briefing.md'
    raw = text.encode('utf-8')
    with path.open('xb') as stream:
        stream.write(raw)
    return {**result, 'status': 'reference', 'briefing_path': str(path),
            'briefing_sha256': hashlib.sha256(raw).hexdigest(), 'briefing_text': text,
            'checked_at_beijing': at.isoformat(), 'valid_until_beijing': None}
