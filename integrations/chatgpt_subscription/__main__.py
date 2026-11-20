"""Explicit optional entry; the original agent and CLI are not imported by it."""
import argparse
from importlib.metadata import version as package_version
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'src'))

from .contracts import IntegrationError, SubscriptionConfig, SubscriptionPolicy, read_json, digest


def output(value):
    print(json.dumps(value,ensure_ascii=False,indent=2),flush=True)


def main(argv=None):
    parser=argparse.ArgumentParser(description='可选ChatGPT订阅入口；原DeepSeek和离线入口不变')
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('doctor');commands.add_parser('schemas')
    login=commands.add_parser('login');login.add_argument('--account',default='main');login.add_argument('--timeout',type=int,default=600)
    for name in ('models','logout'):
        item=commands.add_parser(name);item.add_argument('--account',default='main')
    for name in ('create','probe'):
        item=commands.add_parser(name)
        item.add_argument('--run',required=True);item.add_argument('--account',required=True)
        item.add_argument('--config',default='configs/providers/chatgpt_subscription.json')
        item.add_argument('--policy',required=True)
        if name=='create':
            item.add_argument('--request',required=True);item.add_argument('--envelope',required=True)
            item.add_argument('--fixture-catalog',help='仅离线替身模式；不得用作真实账号目录')
    for name in ('status','preflight','advance','run','cancel','recover-init','review-templates','requirements','reply'):
        item=commands.add_parser(name);item.add_argument('--run',required=True)
        if name in ('advance','run'):item.add_argument('--fixture-events',help='仅离线模式的本次明确SSE文件')
        if name in ('review-templates','requirements','reply'):item.add_argument('--file',required=True)
        if name=='requirements':item.add_argument('--company',required=True)
        if name=='reply':item.add_argument('--research',action='store_true')
    args=parser.parse_args(argv)
    if args.command=='schemas':
        output({'config':SubscriptionConfig.model_json_schema(),'policy':SubscriptionPolicy.model_json_schema()});return
    if args.command=='doctor':
        from .account import AccountStore
        output({'status':'LOCAL_ONLY','python':sys.version.split()[0],
            'dependencies':{n:package_version(n) for n in ('openai','httpx','cryptography','pydantic','portalocker')},
            'accounts':AccountStore().accounts(),'config_present':(ROOT/'configs/providers/chatgpt_subscription.json').is_file(),
            'generation_calls':0,'server_output_token_limit':None});return
    if args.command in ('login','models','logout'):
        from .account import AccountStore
        store=AccountStore()
        if args.command=='login':
            if not 0<args.timeout<=3600:raise IntegrationError('LOGIN_TIMEOUT_OUT_OF_RANGE')
            output(store.login(args.account,timeout_seconds=args.timeout,on_wait=output))
        else:output(getattr(store,args.command)(args.account))
        return
    from finresearch.interface.http import run_path
    from .provider import ChatGPTSubscriptionProvider,probe
    directory=run_path(ROOT,args.run)
    if args.command=='status' and (directory/'subscription_probe.json').is_file():
        from .ledger import Ledger
        binding=read_json(directory/'subscription/binding.json')
        output({'status':'PROBE_RECORD','not_financial_research':True,
            'subscription':Ledger(directory/'subscription',binding).snapshot()});return
    if args.command in ('create','probe'):
        config=SubscriptionConfig.model_validate(read_json(args.config))
        policy=SubscriptionPolicy.model_validate(read_json(args.policy))
        if policy.execution_mode=='SUBSCRIPTION_FIXTURE':
            if args.command=='probe' or not args.fixture_catalog:raise IntegrationError('EXPLICIT_OFFLINE_CATALOG_REQUIRED')
            catalog=read_json(args.fixture_catalog)
        else:
            if getattr(args,'fixture_catalog',None):raise IntegrationError('LIVE_CANNOT_BORROW_FIXTURE_CATALOG')
            from .account import AccountStore
            catalog=AccountStore().cached_models(args.account)
        if args.command=='probe':
            output(probe(ROOT,directory,config,policy,account_alias=args.account,model_catalog=catalog));return
        provider=ChatGPTSubscriptionProvider.create(ROOT,directory,read_json(args.request),read_json(args.envelope),
            config,policy,account_alias=args.account,model_catalog=catalog)
        output(provider.status());return
    if args.command=='recover-init':
        output(ChatGPTSubscriptionProvider.recover_initialization(ROOT,directory).status());return
    provider=ChatGPTSubscriptionProvider.open(directory)
    if args.command in ('status','preflight','cancel'):
        output(getattr(provider,args.command)());return
    if args.command in ('review-templates','requirements','reply'):
        data=read_json(args.file)
        if args.command=='review-templates':
            result=provider.pipeline.review_templates(data['profiles'],expected_state_sha256=data['expected_state_sha256'])
        elif args.command=='requirements':result=provider.pipeline.register_requirements(args.company,data)
        else:result=provider.pipeline.reply(data,research=args.research)
        output(result);return
    sender=None
    if args.fixture_events:
        if provider.policy.execution_mode!='SUBSCRIPTION_FIXTURE':raise IntegrationError('LIVE_MODE_FORBIDS_FIXTURE_EVENTS')
        from .transport import consume_sse
        events=Path(args.fixture_events).read_bytes()
        def sender(body):
            return consume_sse([events],maximum_bytes=provider.policy.maximum_response_utf8_bytes,
                deadline=time.monotonic()+provider.config.single_call_timeout_seconds)
    limit=1 if args.command=='advance' else provider.policy.maximum_calls+1
    result=provider.status()
    for _ in range(limit):
        result=provider.advance(fixture_sender=sender)
        if result['engine']['status']!='AWAITING_RESPONSE' or result['subscription']['stop']:break
    output(result)


if __name__=='__main__':
    try:main()
    except IntegrationError as exc:
        output({'status':'STOPPED','error_code':str(exc)});sys.exit(2)
    except (ValueError,KeyError,FileNotFoundError):
        output({'status':'STOPPED','error_code':'INVALID_LOCAL_INPUT_OR_CONFIGURATION'});sys.exit(2)
    except KeyboardInterrupt:
        output({'status':'INTERRUPTED','note':'Do not resend a call without a reliable receipt.'});sys.exit(130)
