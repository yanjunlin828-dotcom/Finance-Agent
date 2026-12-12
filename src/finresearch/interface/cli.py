"""CLI for the new pipeline, with no legacy web/runner imports."""
import argparse
import json

from .pipeline import ResearchPipeline
from finresearch.workflow.orchestration.context_profiles import DEFAULT_CONTEXT_PROFILE, PROFILES, profile_matrix


def main(root):
    parser = argparse.ArgumentParser(description='新金融研究流程：离线消息接口；显式DeepSeek模型供应商适配')
    subs = parser.add_subparsers(dest='command', required=True)
    subs.add_parser('profiles', help='只读当前合同组合及离线/供应商能力，不创建任务')
    create = subs.add_parser('create', help='新建任务并输出下一步实际模型消息')
    create.add_argument('--request', type=str, required=True)
    create.add_argument('--envelope', type=str, required=True)
    create.add_argument('--run', required=True, help='storage/pipeline_runs下的新目录名')
    create.add_argument('--profile', choices=tuple(PROFILES), default=DEFAULT_CONTEXT_PROFILE)
    create.add_argument('--analysis-ingress', choices=('CONTEXT_ANALYSIS_CHOICES_1', 'CONTEXT_ANALYSIS_CHOICES_2'),
        help='显式选择候选原始表达；须配合profile 2，发送前冻结，不授权收费')
    create.add_argument('--planning-ingress', choices=('QUESTION_TREE_V1',),
        help='显式选择问项树与证据表，使用 profile 2 的离线入口')
    create.add_argument('--public-filing-policy', help='显式指定任务级公开年报备择配置 JSON')
    for name in ('advance', 'status', 'archive', 'cancel', 'submit', 'requirements', 'reply', 'review-templates'):
        item = subs.add_parser(name)
        item.add_argument('--run', required=True)
        if name in {'submit', 'requirements', 'reply', 'review-templates'}:
            item.add_argument('--file', required=True)
        if name == 'requirements':
            item.add_argument('--company', required=True)
        if name == 'reply':
            item.add_argument('--research', action='store_true')
    demo = subs.add_parser('demo', help='显式工程演示，合成响应不代表研究质量')
    demo.add_argument('--run', required=True)
    demo.add_argument('--incremental', action='store_true')
    serve = subs.add_parser('serve', help='启动本机JSON API，无旧网页')
    serve.add_argument('--port', type=int, default=8766)
    check = subs.add_parser('provider-check', help='认证GET模型列表；不生成答案')
    check.add_argument('--env-file', help='可选本机.env路径，内容不会进入任务')
    live = subs.add_parser('create-live', help='创建新消息任务及显式有限的DeepSeek真实调用预算；本操作不发送')
    live.add_argument('--run', required=True)
    live.add_argument('--request', required=True)
    live.add_argument('--envelope', required=True)
    live.add_argument('--provider', default='configs/providers/deepseek_flash_1017.json')
    live.add_argument('--max-usd', required=True)
    live.add_argument('--max-calls', type=int, required=True)
    live.add_argument('--authorization', required=True)
    for command in ('advance-live', 'status-live'):
        live = subs.add_parser(command, help='真实供应商单步执行/只读状态；每次advance最多一个HTTP生成请求')
        live.add_argument('--run', required=True)
        if command == 'advance-live':
            live.add_argument('--env-file')
    estimate = subs.add_parser('estimate-cost', help='按已有完整消息估算；不联网、不调用模型')
    estimate.add_argument('--run', required=True)
    from .shared_commands import add_commands, dispatch, COMMANDS
    add_commands(subs)
    args = parser.parse_args()
    from pathlib import Path
    from finresearch.storage.local_paths import io_path
    def load(path): return json.loads(io_path(path).read_text(encoding='utf-8'))
    if args.command in COMMANDS:
        result = dispatch(root, args, load)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return
    if args.command == 'profiles':
        print(json.dumps(profile_matrix(), ensure_ascii=False, indent=2))
        return
    if args.command == 'provider-check':
        from .deepseek_provider import check_connection
        try:
            result = check_connection(env_file=args.env_file)
        except ValueError as exc:
            result = {'status': 'NOT_CONNECTED', 'reason': str(exc), 'generation_calls': 0}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == 'serve':
        from .http import serve
        return serve(root, args.port)
    from .http import run_path
    directory = run_path(root, args.run)
    if args.command == 'archive':
        result = ResearchPipeline.read_archive(root, directory)
    elif args.command == 'create-live':
        from .deepseek_provider import DeepSeekProvider
        pipeline = ResearchPipeline.create(root, directory, load(args.request), load(args.envelope))
        provider = DeepSeekProvider.create(pipeline, load(args.provider), maximum_usd=args.max_usd,
            maximum_calls=args.max_calls, authorization=args.authorization)
        result = provider.status()
    elif args.command in {'advance-live', 'status-live'}:
        from .deepseek_provider import DeepSeekProvider
        provider = DeepSeekProvider.open(ResearchPipeline.open(directory))
        result = provider.advance(env_file=args.env_file) if args.command == 'advance-live' else provider.status()
    elif args.command == 'estimate-cost':
        from .cost_estimate import estimate_run
        # Read-only estimator also accepts a historical run whose code lock is
        # deliberately not executable by this modified checkout.
        result = estimate_run(root, directory)
    elif args.command == 'demo':
        # Development fixture is deliberately outside the production package.
        import importlib.util
        path = root / 'examples/context_pipeline/offline_demo.py'
        spec = importlib.util.spec_from_file_location('context_pipeline_demo', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.run(root, directory, incremental=args.incremental)
    elif args.command == 'create':
        pipeline = ResearchPipeline.create(root, directory, load(args.request), load(args.envelope),
            context_profile=args.profile, analysis_ingress=args.analysis_ingress, planning_ingress=args.planning_ingress,
            public_filing_policy=load(args.public_filing_policy) if args.public_filing_policy else None)
        result = pipeline.advance()
    else:
        pipeline = ResearchPipeline.open(directory)
        if args.command in {'advance', 'status', 'cancel'}:
            if args.command == 'cancel' and (directory / 'provider/binding.json').exists():
                from .deepseek_provider import DeepSeekProvider
                from .shared_provider import SharedDeepSeekProvider, BRIDGE
                binding = load(directory / 'provider/binding.json')
                supplier = SharedDeepSeekProvider if binding.get('bridge') == BRIDGE else DeepSeekProvider
                result = supplier.open(pipeline).cancel()
            else:
                result = getattr(pipeline, args.command)()
        elif args.command == 'submit':
            response = load(args.file)
            result = pipeline.submit(response['request_id'], response['raw_text'])
        elif args.command == 'requirements':
            result = pipeline.register_requirements(args.company, load(args.file))
        elif args.command == 'review-templates':
            review = load(args.file)
            if set(review) != {'profiles', 'expected_state_sha256'}:
                raise ValueError('Expected profiles/expected_state_sha256')
            result = pipeline.review_templates(review['profiles'], expected_state_sha256=review['expected_state_sha256'])
        else:
            result = pipeline.reply(load(args.file), research=args.research)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
