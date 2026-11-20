"""Explicit shared-batch CLI. No implicit grants, batch reset, or HTTP route."""
from finresearch.contracts.experiment import BatchAuthorization
from finresearch.contracts.live_v2 import LiveModelConfig
from finresearch.contracts.metrics import stable_sha256
from finresearch.model.experiment_budget import ExperimentBudget
from .shared_provider import SharedDeepSeekProvider, open_existing_batch, task_identity
from .pipeline import ResearchPipeline

COMMANDS = {'shared-batch-create', 'shared-batch-status', 'shared-info', 'bind-shared',
            'status-shared', 'preflight-shared', 'cancel-shared', 'advance-shared-fixture', 'advance-shared-live'}


def add_commands(subs):
    for name in ('shared-batch-create', 'shared-batch-status'):
        item = subs.add_parser(name, help='显式政策新建/打开原批次；不生成模型响应')
        item.add_argument('--policy', required=True)
    for name in sorted(COMMANDS - {'shared-batch-create', 'shared-batch-status'}):
        item = subs.add_parser(name, help='显式共享供应商边界；离线和P8授权模式严格分开')
        item.add_argument('--run', required=True)
        if name in {'shared-info', 'bind-shared'}:
            item.add_argument('--provider', required=True)
            item.add_argument('--policy', required=True)
        if name == 'bind-shared':
            item.add_argument('--authorization', required=True)
            item.add_argument('--admission')
        if name == 'advance-shared-fixture':
            item.add_argument('--file', required=True, help='JSON含wire_sha256和provider_response；不读取密钥')
        if name == 'advance-shared-live':
            item.add_argument('--env-file')


def dispatch(root, args, load):
    if args.command in {'shared-batch-create', 'shared-batch-status'}:
        policy = BatchAuthorization.model_validate(load(args.policy))
        path = ExperimentBudget.canonical_path(policy)
        if args.command == 'shared-batch-create':
            # Once any original authority exists, this command cannot initialize
            # missing core tables via ExperimentBudget.open.
            if path.exists() or path.with_suffix('.policy.json').exists():
                raise ValueError('Batch already exists or is incomplete; use its original status, never recreate it')
            batch = ExperimentBudget.open(policy)
        else:
            batch = open_existing_batch(policy)
        return {'purpose': 'EXPLICIT_SHARED_BATCH_NO_SEND', 'batch_policy_sha256': batch.policy_sha256,
                'budget': batch.snapshot(), 'send_permission': False}
    from .http import run_path
    pipeline = ResearchPipeline.open(run_path(root, args.run))
    if args.command in {'shared-info', 'bind-shared'}:
        config = LiveModelConfig.model_validate(load(args.provider))
        policy = BatchAuthorization.model_validate(load(args.policy))
        open_existing_batch(policy)
        if args.command == 'shared-info':
            return {'purpose': 'HASHES_FOR_REVIEW_NOT_AUTHORIZATION',
                'pipeline_sha256': stable_sha256(pipeline.config),
                'task_identity_sha256': stable_sha256(task_identity(pipeline)),
                'profile_sha256': pipeline.profile.digest,
                'model_config_sha256': stable_sha256(config.model_dump(mode='json')),
                'batch_policy_sha256': stable_sha256(policy.model_dump(mode='json')),
                'send_permission': False, 'authorization_generated': False}
        provider = SharedDeepSeekProvider.create(pipeline, config, policy, load(args.authorization),
            admission=load(args.admission) if args.admission else None)
        return provider.status()
    provider = SharedDeepSeekProvider.open(pipeline)
    if args.command == 'status-shared':
        return provider.status()
    if args.command == 'preflight-shared':
        return provider.resource_preflight()
    if args.command == 'cancel-shared':
        return provider.cancel()
    if args.command == 'advance-shared-fixture':
        fixture = load(args.file)
        if not isinstance(fixture, dict) or set(fixture) != {'wire_sha256', 'provider_response'}:
            raise ValueError('Expected wire_sha256/provider_response fixture only')
        if not isinstance(fixture['provider_response'], dict):
            raise ValueError('Fixture provider_response must be a JSON object')
        # The digest is checked under the original provider lock before reserve
        # and send intent, so an outdated fixture leaves no UNKNOWN occupancy.
        return provider.advance(fixture_sender=lambda body: fixture['provider_response'],
                                fixture_request_sha256=fixture['wire_sha256'])
    if provider.grant.execution_mode != 'P8_LIVE_EXPLICIT':
        raise ValueError('LIVE command requires a new exact P8 LIVE binding and final offline admission')
    return provider.advance(env_file=args.env_file)
