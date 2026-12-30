"""Reviewed local test runners and data-only replay. Never interpret a graph as code."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import subprocess

from . import dedup
from .inputs import load


# Deployment maintainers pin reviewed, isolated commands here, not in input files.
# Each command reads a single request on stdin, resets its sandbox and returns one JSON pair.
LOCAL_ADAPTERS: dict[str, tuple[str, ...]] = {}


@dataclass(frozen=True)
class Adapter:
    name: str
    command: tuple = ()
    records: dict | None = None
    reason: str = ''

    def observe(self, request, timeout):
        if self.reason:
            raise ValueError(self.reason)
        if self.records is not None:
            reply = self.records.get((request['candidate_id'], request['round']))
            if reply is None:
                raise ValueError('离线记录缺少本候选或本轮观测')
        else:
            proc = subprocess.run(self.command, input=dedup.canonical(request), capture_output=True,
                                  text=True, encoding='utf-8', timeout=timeout, check=True, shell=False)
            reply = json.loads(proc.stdout)
        if not isinstance(reply, dict) or dedup.canonical(reply.get('request')) != dedup.canonical(request):
            raise ValueError('适配器返回的候选、输入、规则或版本不匹配')
        json.dumps(reply, allow_nan=False)
        if 'error' in reply:
            raise ValueError('适配器返回错误字段，无法确认执行')
        if reply.get('status') != 'ok':
            raise ValueError(f"执行未完成：{reply.get('status', 'unknown')}，{reply.get('reason', '无原因')}")
        duration = reply.get('duration_ms')
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 <= duration <= timeout * 1000:
            raise ValueError('执行耗时缺失或超过限制')
        if not (type(reply.get('simulated')) is bool and reply.get('reset') is True and
                all(dedup.known(reply.get(k)) for k in ('source', 'environment')) and
                'actual' in reply and 'control_actual' in reply):
            raise ValueError('缺少完整观测、环境复位或模拟标志')
        return {k: v for k, v in reply.items() if k != 'request'}


def resolve(name):
    if not name:
        return Adapter('none', reason='未指定授权测试适配器')
    if name.startswith('offline:'):
        path = Path(name.removeprefix('offline:'))
        try:
            if (path.suffix.lower() != '.json' or path.is_symlink() or not path.is_file()
                    or path.stat().st_size > 16_000_000):
                raise ValueError('无效观测文件')
            rows = load(path)['records']
            if not isinstance(rows, list):
                raise ValueError('无效观测表')
            records = {(r['request']['candidate_id'], r['request']['round']): r for r in rows}
            if len(rows) != len(records):
                raise ValueError('重复观测')
            return Adapter('offline', records=records)
        except (KeyError, TypeError, ValueError, OSError):
            return Adapter('offline', reason='离线观测缺失、重复或格式不合法')
    command = LOCAL_ADAPTERS.get(name)
    if not command or not Path(command[0]).is_absolute():
        return Adapter('unsupported', reason='未注册的适配器，禁止从输入路径加载程序')
    return Adapter(name, command=command)


def examples(finding):
    """Single-factor business examples. Unsupported contracts never borrow seed outputs."""
    rule = finding['rule']
    field, kind, value = rule['field'], rule['kind'], rule['value']
    if kind == 'default':
        expected = value in ('开启', 'true')
        x, y, normal = None, not expected, not expected
    elif kind == 'required':
        x, y, expected, normal = None, 'provided', False, True
    elif kind == 'return':
        if finding['actual'] not in ('返回 true', '返回 false'):
            raise ValueError('缺少明确的单变量返回值对照')
        x = expected = finding['actual'] == '返回 false'
        y = normal = not x
    elif kind == 'limit':
        field = (field or 'collection') + '.size'
        x = int(finding['trigger'].split('=')[-1])
        y = int(finding['control'].split('=')[-1].split('，')[0])
        n = int(value)
        def allowed(size):
            if rule['minimum']:
                return size >= n
            return size <= n if finding['actual'].startswith('新增后') else size < n
        expected, normal = allowed(x), allowed(y)
    else:
        raise ValueError('当前契约缺少可确定的失败输入与正常对照')
    return {field: x}, expected, dict(input={field: y}, expected=normal)


def request_for(row):
    static = row.static_record
    if row.get('discovery', {}).get('grade', 'A') != 'A':
        raise ValueError('未达到明确且适用的主动发现偏差等级')
    findings = dedup.deviations(row)
    if not static or static.static_analysis['gaps'] or len(findings) != 1 or row.evidence_level.value != 'E2':
        raise ValueError('需要无冲突、版本一致、唯一的目标 E2 偏差条款')
    f = findings[0]
    if not dedup.known(row.repository) or any(c['status'] == 'CONFIRMED' for item in static.static_analysis['findings'] for c in item['checks']):
        raise ValueError('目标仓库不明确或存在明确反证')
    if any(item['conclusion'] not in ('CONSISTENT', 'INCONSISTENT') for item in static.static_analysis['findings']):
        raise ValueError('仍有未决的业务条款')
    test, expected, control = examples(f)
    if dedup.canonical(test) == dedup.canonical(control['input']):
        raise ValueError('缺少不同于失败输入的正常对照')
    preconditions = dict(scope=f['scope'], trigger=f['trigger'])
    if 'trigger_condition' in row:
        preconditions['condition'] = row.trigger_condition
    if 'precondition' in f.get('case', {}):
        preconditions['precondition'] = f['case']['precondition']
    return dict(candidate_id=row.candidate_id, repository=row.repository, code_node_id=row.code_node_id,
                snapshot=static.static_analysis['snapshot'], rule_id=f['doc'], rule=f['expected'],
                input=test, expected=expected, control=control, preconditions=preconditions)
