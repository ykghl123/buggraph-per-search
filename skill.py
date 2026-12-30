"""基于本地三图分析业务 Bug、冻结盲测预测或回放指定提交。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core import llm, llm_review, pipeline
from core import plan as plan_format


def run(args):
    if args.graphs:
        if any((args.code, args.prd, args.merged)):
            raise ValueError('--graphs 与单独指定的三图不能混用')
        code = args.graphs / 'code_graph.json'
        shards = args.graphs / 'code'
        if code.exists() and shards.is_dir():
            raise ValueError('同时存在两份代码图，请分别指定 --code --prd --merged')
        args.code = shards if shards.is_dir() else code
        args.prd = args.graphs / 'prd_graph.json'
        args.merged = args.graphs / 'merged_graph.json'
    if not all((args.code, args.prd, args.merged)):
        raise ValueError('请提供 --graphs 或完整的 --code --prd --merged')
    if getattr(args, 'issue_card', None) and not (
            (args.code.is_file() or args.code.is_dir()) and args.prd.is_file() and args.merged.is_file()):
        raise ValueError('未找到完整的本地三图；尚未读取卡片')
    client = None
    if args.plan_llm or args.llm_verify:
        if args.format != 'plan':
            raise ValueError('--plan-llm 与 --llm-verify 只用于 --format plan')
        config = args.llm_config or os.environ.get('BUGSEARCH_LLM_CONFIG')
        if not config:
            raise ValueError('使用大模型需要 --llm-config 或环境变量 BUGSEARCH_LLM_CONFIG')
        client = llm_client(Path(config))  # fail before the slow graph load
    content, summary = pipeline.run(args)
    if (args.plan_llm or args.llm_verify) and summary.get('format') != 'plan':
        raise ValueError('本次输入不适用方案格式（主动发现、多轮裂变、动态复验、历史回放或未定位种子），未调用大模型')
    if content is None:
        print(json.dumps({'report': None, **summary}, ensure_ascii=False))
        return
    payload = None
    if summary.get('mode') == 'blind':
        payload = (json.dumps(content, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()
    if args.out:
        folder = args.out
        folder.mkdir(mode=0o700, exist_ok=False)
    else:
        folder = Path(mkdtemp(prefix='bugsearch-', dir=args.workspace or Path.cwd()))
    if payload is not None:
        dest = folder / 'prediction.json'
        with dest.open('xb') as stream:
            stream.write(payload)
        print(json.dumps(dict(report=None, prediction=str(dest.resolve()),
                              prediction_sha256=sha256(payload).hexdigest(), **summary), ensure_ascii=False))
        return
    plan = summary.pop('plan', None)
    extra = {}
    if plan is not None and client is not None:
        if args.plan_llm:
            llm_review.annotate(plan, client(folder))
            content = plan_format.render(plan, limit=args.limit)
            extra['annotate'] = plan['llm']['annotate']
    dest = folder / 'RD方案.md'
    with dest.open('x', encoding='utf-8') as stream:
        stream.write(content)
    if plan is not None:
        write_json(folder / 'plan.json', plan)
        extra['plan'] = str((folder / 'plan.json').resolve())
        if args.llm_verify:
            doc = llm_review.build_tasks(plan, tiers=args.verify_tiers, max_tasks=args.verify_max)
            write_json(folder / 'verify_tasks.json', doc)
            verdicts, errors, info = llm_review.verify(doc, client(folder), workers=args.llm_workers)
            write_json(folder / 'verdicts.json', dict(info=info, verdicts=verdicts, errors=errors))
            final = folder / 'RD方案_已验证.md'
            with final.open('x', encoding='utf-8') as stream:
                stream.write(llm_review.merge(plan, verdicts, info, limit=args.limit))
            extra.update(verified_report=str(final.resolve()), verify=info)
    print(json.dumps({'report': str(dest.resolve()), **extra, **summary}, ensure_ascii=False))


def write_json(path, value):
    """Write a JSON value to a new UTF-8 file."""
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def llm_client(path):
    """Return a factory so the config is only checked when a model step is requested."""
    config = llm.load_config(path)
    cache = {}

    def make(folder):
        if folder not in cache:
            cache[folder] = llm.Client(config, cache=folder / 'llm_cache')
        return cache[folder]
    return make


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        '例：--graphs G --bug B；--graphs G --discover --term 默认关闭 --source-root S。'
        '主动发现默认不扩展；显式裂变参数要求 fusion。'
        '动态复验 1..20 轮，候选 1..500，每轮 1..600 秒；模拟及离线结果不确认 Bug。'))
    entry = parser.add_mutually_exclusive_group(required=True)
    entry.add_argument('--bug', type=Path, help='已知 Bug JSON')
    entry.add_argument('--issue-card', help='使用已授权的 issue-cli 只读查询一张 Issue 卡')
    entry.add_argument('--discover', action='store_true', help='限定范围主动发现；至少一个范围参数，多个取交集')
    parser.add_argument('--seed-supplement', type=Path, help='补充卡片缺失的预期、实际、复现、输入或已确认锚点的 JSON')
    parser.add_argument('--blind', action='store_true', help='只冻结独立预测，不裂变、不复验')
    parser.add_argument('--revision-repo', help='历史回放仓库别名，位于 --source-root 下')
    parser.add_argument('--revision', help='历史回放的完整 Git 提交 ID，不接受 HEAD 或分支')
    scope = parser.add_argument_group('主动发现（节点编号使用融合图 ID）')
    scope.add_argument('--term', help='业务关键词，按字面匹配')
    scope.add_argument('--feature-id', type=int, help='功能节点及下级条款')
    scope.add_argument('--rule-id', type=int, help='指定单条 PRD 或验收节点')
    scope.add_argument('--repo', help='精确匹配 source_project')
    scope.add_argument('--source-path', help='授权文件或目录，相对源码根目录')
    scope.add_argument('--discover-strategies', default=argparse.SUPPRESS,
                       help='逗号分隔，默认全部：A1 逻辑、A2 条款、A3 平行、A4 数据、A5 验收')
    for name, default in [('max-methods', 500), ('max-rules', 200), ('max-findings', 20), ('max-discovery-seeds', 3)]:
        scope.add_argument('--' + name, type=int, default=argparse.SUPPRESS, help=f'正整数，默认 {default}')
    runtime = parser.add_argument_group('动态核对（仅 --verify dynamic）')
    runtime.add_argument('--test-adapter', help='已审核注册名，或 offline:本地观测.json；不加载插件路径')
    for name, default in [('verify-rounds', 1), ('max-verify-candidates', 10), ('verify-timeout', 30)]:
        runtime.add_argument('--' + name, type=int, default=argparse.SUPPRESS,
                             help=f'正整数，默认 {default}' + (' 秒/轮' if name == 'verify-timeout' else ''))
    for name in ('graphs', 'code', 'prd', 'merged'):
        parser.add_argument('--' + name, type=Path)
    out = parser.add_mutually_exclusive_group()
    out.add_argument('--out', type=Path, help='新建目录，不允许复用')
    out.add_argument('--workspace', type=Path, help='在指定目录下创建唯一结果目录')
    parser.add_argument('--limit', type=int, default=10, help='每组最多展示数，默认 10')
    parser.add_argument('--source-root', type=Path, help='对应本批三图的源码根目录；不传时不读取源码')
    parser.add_argument('--strategy', choices=('legacy', 'fusion'), default='legacy',
                        help='默认保留原策略；fusion 在筛选前融合业务、图谱及源码依据')
    parser.add_argument('--verify', choices=('off', 'static', 'dynamic'), default='static',
                        help='默认 static；off 跳过核对；dynamic 在静态核对后使用显式授权适配器')
    parser.add_argument('--fission-rounds', type=int, choices=(1, 2, 3), default=argparse.SUPPRESS,
                        help='fusion 最大轮数，默认 1')
    parser.add_argument('--fission-mode', choices=('confirmed', 'exploratory'), default=argparse.SUPPRESS,
                        help='默认 confirmed；exploratory 仅探索高质量静态线索')
    parser.add_argument('--max-children', type=int, default=argparse.SUPPRESS,
                        help='每轮最多扩展起点数，默认 3')
    parser.add_argument('--max-total-candidates', type=int, default=argparse.SUPPRESS,
                        help='跨轮分析总预算，默认 60')
    plan = parser.add_argument_group('方案格式与大模型（仅已知 Bug 单种子）')
    plan.add_argument('--format', choices=('plan', 'legacy'), default='plan',
                      help='默认 plan：A/B/C 裂变候选表 + plan.json；legacy 为原报告')
    plan.add_argument('--plan-llm', action='store_true', help='第一步用大模型补写相关功能、可能表现并建议分级')
    plan.add_argument('--llm-verify', action='store_true',
                      help='生成后立即执行第二步大模型验证，输出 RD方案_已验证.md')
    plan.add_argument('--llm-config', help='模型配置 TOML（model、url、api_key_env）；默认读 BUGSEARCH_LLM_CONFIG')
    plan.add_argument('--verify-tiers', type=lambda v: tuple(sorted(set(v.upper().split(',')))), default=('A', 'B'),
                      help='第二步复核的层级，默认 A,B')
    plan.add_argument('--verify-max', type=int, default=30, help='第二步最多复核的候选数，默认 30')
    plan.add_argument('--llm-workers', type=int, default=4, help='第二步并发请求数，默认 4')
    limits = {'call-depth': (3, 5), 'feature-depth': (2, 4), 'feature-limit': (10, 100),
              'methods-per-feature': (5, 80), 'top-m': (20, 200)}
    for name, (default, maximum) in limits.items():
        parser.add_argument('--' + name, default=default, type=int,
                            help=f'默认 {default}，最大 {maximum}')
    args = parser.parse_args()
    for name, (_, maximum) in limits.items():
        if not 1 <= getattr(args, name.replace('-', '_')) <= maximum:
            parser.error(f'--{name} 必须在 1 至 {maximum} 之间')
    if not 1 <= args.limit <= 80:
        parser.error('--limit 必须在 1 至 80 之间')
    if not set(args.verify_tiers) <= {'A', 'B', 'C'}:
        parser.error('--verify-tiers 只能包含 A、B、C')
    if not 1 <= args.verify_max <= 200 or not 1 <= args.llm_workers <= 16:
        parser.error('--verify-max 需在 1 至 200，--llm-workers 需在 1 至 16 之间')
    try:
        run(args)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    except (AttributeError, KeyError, TypeError, IndexError, RecursionError):
        parser.error('Bug 或图谱字段结构无效，请检查输入格式')


if __name__ == '__main__':
    main()
