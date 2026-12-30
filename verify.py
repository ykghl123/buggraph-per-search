"""第二步：对 skill.py 生成的 plan.json 做大模型复核，输出 RD方案_已验证.md。

  tasks  导出 verify_tasks.json（候选源码、需求原文、判定要求），供 Agent 逐项判定
  llm    直接调用 OpenAI 兼容接口完成判定并生成最终方案
  merge  校验 Agent 写好的 verdicts.json 并生成最终方案

plan.json 与 RD方案.md 不会被修改。
"""
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core import llm, llm_review


def _load(path):
    """Load a JSON file and convert read or parse errors to ValueError."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'无法读取 {path.name}') from exc


def _write(path, text, *, replace=False):
    """Write text without overwriting unless replacement is requested."""
    with path.open('w' if replace else 'x', encoding='utf-8') as stream:
        stream.write(text)


def _dump(value):
    """Serialize a JSON value with stable indentation and a final newline."""
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def _tasks(args, plan):
    """Build review tasks using the selected source root."""
    source_root = args.source_root or (Path(plan['run']['source_root']) if plan['run'].get('source_root') else None)
    return llm_review.build_tasks(plan, tiers=args.tiers, max_tasks=args.max, source_root=source_root)


def _final(args, plan, verdicts, errors, info):
    """Write the reviewed report and print its summary."""
    final = args.run / 'RD方案_已验证.md'
    _write(final, llm_review.merge(plan, verdicts, info, limit=args.limit), replace=args.force)
    tally = {k: sum(v['verdict'] == k for v in verdicts.values()) for k in llm_review.VERDICTS}
    print(json.dumps(dict(report=str(final.resolve()), checked=len(verdicts), failed=len(errors),
                          verdicts=tally, errors=errors), ensure_ascii=False))


def main():
    """Run the requested task export, model verification or verdict merge."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    commands = {name: sub.add_parser(name) for name in ('tasks', 'llm', 'merge')}
    for name, p in commands.items():
        p.add_argument('--run', type=Path, required=True, help='skill.py 的结果目录（含 plan.json）')
        p.add_argument('--force', action='store_true', help='覆盖本命令此前生成的文件')
        if name != 'merge':
            p.add_argument('--source-root', type=Path, help='plan.json 未带源码时用于读取候选方法体')
            p.add_argument('--tiers', type=lambda v: tuple(sorted(set(v.upper().split(',')))), default=('A', 'B'),
                           help='复核层级，默认 A,B')
            p.add_argument('--max', type=int, default=30, help='最多复核候选数，默认 30')
        if name != 'tasks':
            p.add_argument('--limit', type=int, default=10, help='C 级最多展示数，默认 10')
    commands['llm'].add_argument('--llm-config', help='模型配置 TOML；默认读 BUGSEARCH_LLM_CONFIG')
    commands['llm'].add_argument('--workers', type=int, default=4, help='并发请求数，默认 4')
    commands['merge'].add_argument('--verdicts', type=Path, required=True, help='Agent 写好的判定 JSON')
    args = parser.parse_args()
    try:
        if getattr(args, 'tiers', None) and not set(args.tiers) <= {'A', 'B', 'C'}:
            raise ValueError('--tiers 只能包含 A、B、C')
        plan = _load(args.run / 'plan.json')
        if args.command == 'tasks':
            doc = _tasks(args, plan)
            dest = args.run / 'verify_tasks.json'
            _write(dest, _dump(doc), replace=args.force)
            print(json.dumps(dict(tasks=str(dest.resolve()), count=len(doc['tasks']),
                                  without_source=sum(not t['source'] for t in doc['tasks'])), ensure_ascii=False))
        elif args.command == 'llm':
            config = args.llm_config or os.environ.get('BUGSEARCH_LLM_CONFIG')
            if not config:
                raise ValueError('需要 --llm-config 或环境变量 BUGSEARCH_LLM_CONFIG')
            if not 1 <= args.workers <= 16:
                raise ValueError('--workers 需在 1 至 16 之间')
            client = llm.Client(llm.load_config(config), cache=args.run / 'llm_cache')
            doc = _tasks(args, plan)
            _write(args.run / 'verify_tasks.json', _dump(doc), replace=True)
            verdicts, errors, info = llm_review.verify(doc, client, workers=args.workers)
            _write(args.run / 'verdicts.json', _dump(dict(info=info, verdicts=verdicts, errors=errors)), replace=True)
            _final(args, plan, verdicts, errors, info)
        else:
            doc = _load(args.run / 'verify_tasks.json')
            verdicts, errors = llm_review.load_verdicts(doc, _load(args.verdicts))
            info = dict(model='Agent', tiers=doc['tiers'], checked=len(verdicts), failed=len(errors),
                        calls=0, cached=0, source='agent')
            _final(args, plan, verdicts, errors, info)
    except (ValueError, OSError, llm.LLMError) as exc:
        parser.error(str(exc))
    except (KeyError, TypeError):
        parser.error('plan.json 或判定文件结构无效')


if __name__ == '__main__':
    main()
