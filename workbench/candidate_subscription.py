"""Explicit one-run bridge for the isolated research page."""
from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.contracts.study import VERSION, company_study
from finresearch.workflow.orchestration.input_check_scope import static_input_scope
from finresearch.workflow.orchestration.public_filings import PublicFilingPolicy
from finresearch.workflow.orchestration.context_profiles import CANDIDATE_TREE_ANALYSIS, REVIEWED_CONTEXT_PROFILE
from integrations.chatgpt_subscription.account import AccountStore
from integrations.chatgpt_subscription.contracts import IntegrationError, SubscriptionConfig, digest
from integrations.chatgpt_subscription.provider import ChatGPTSubscriptionProvider
from integrations.chatgpt_subscription.ledger import Ledger
from .archive import read
from .research_review import advance_review

SCOPE = ('question', 'companies', 'years', 'asOf', 'sourceMode')
CONFIG = SubscriptionConfig(model='gpt-6.2-sol', reasoning_effort='medium', single_call_timeout_seconds=600,
                            maximum_wire_utf8_bytes=850000)
FAST_CONFIG = SubscriptionConfig(**{**CONFIG.model_dump(), 'model':'gpt-6.1-terra', 'service_tier':'priority'})
LIMITS = dict(model=CONFIG.model, reasoningEffort=CONFIG.reasoning_effort, maximumCalls=14, writerReserved=1,
              singleCallSeconds=CONFIG.single_call_timeout_seconds, totalSeconds=3600,
              maximumWireBytes=CONFIG.maximum_wire_utf8_bytes, maximumResponseBytes=1000000,
              creditsPermission='USER_CONFIRMED_PLAN_ONLY', automaticRetry=False)


class CandidateSubscription:
    def __init__(self, *, fixture_catalog=None, fixture_sender=None):
        if (fixture_catalog is None) != (fixture_sender is None) or (fixture_sender is not None and not callable(fixture_sender)):
            raise ValueError('INCOMPLETE_TEST_RESPONSE_PROVIDER')
        self.catalog = fixture_catalog
        self.sender = fixture_sender
        self.mode = 'SUBSCRIPTION_FIXTURE' if fixture_sender is not None else 'CHATGPT_SUBSCRIPTION_LIVE'

    def offer(self):
        terms = dict(LIMITS, executionMode=self.mode, automaticReview=True, scopeVersion=VERSION)
        offer = {'terms': terms}
        try:
            catalog = self.catalog if self.catalog is not None else AccountStore().cached_models('main')
        except (IntegrationError, OSError):
            return offer
        if any(row.get('slug') == FAST_CONFIG.model for row in catalog.get('models', ())):
            offer['fastTerms'] = dict(terms, model=FAST_CONFIG.model, serviceTier=FAST_CONFIG.service_tier)
        return offer

    def validate(self, record):
        if (record.get('mode') != 'candidate-subscription'
                or set(record) - {*SCOPE, 'submissionId', 'mode', 'grant', 'study'}
                or not isinstance(record.get('grant'), dict)
                or ('study' in record and record['study'] != company_study(record))):
            raise ValueError('FRESH_CANDIDATE_SUBSCRIPTION_AUTHORIZATION_REQUIRED')
        scope = {key: record.get(key) for key in SCOPE}
        for name, terms in self.offer().items():
            expected = dict(terms, scope=scope, submissionId=record.get('submissionId'), confirmed=True)
            if 'study' not in record and 'scopeVersion' not in record['grant']:
                expected.pop('scopeVersion')  # Pre-v2 saved tasks retain their original grant.
            if expected['submissionId'] and digest(record.get('grant')) == digest(expected):
                return FAST_CONFIG if name == 'fastTerms' else CONFIG
        raise ValueError('FRESH_CANDIDATE_SUBSCRIPTION_AUTHORIZATION_REQUIRED')

    @staticmethod
    def reference(record):
        return 'candidate-research:' + record['submissionId'] + ':' + digest(record)

    @classmethod
    def policy_terms(cls, record, scope):
        terms = record['grant']
        return dict(execution_mode=terms['executionMode'], purpose='RESEARCH', authorization_reference=cls.reference(record),
                    scope_sha256=digest(scope), maximum_calls=terms['maximumCalls'], maximum_elapsed_seconds=terms['totalSeconds'],
                    maximum_response_utf8_bytes=terms['maximumResponseBytes'], credits_permission=terms['creditsPermission'],
                    automatic_generation_retry=terms['automaticRetry'])

    @static_input_scope()
    def create_or_recover(self, root, directory, record, request, envelope, *, public_filing_policy=None):
        selected = self.validate(record)
        if (record['sourceMode'] == 'public') != (public_filing_policy is not None):
            raise ValueError('CANDIDATE_SOURCE_POLICY_MISMATCH')
        if public_filing_policy is not None:
            public_filing_policy = PublicFilingPolicy.model_validate(public_filing_policy).model_dump(mode='json')
        init = root/'storage/subscription_initializations'/(digest(str(directory))+'.json')
        policy = self.policy_terms(record, request['explicit_scope'])
        if init.is_file():
            intent = read(init)
            if (any(intent['policy'].get(k) != v for k, v in policy.items()) or intent['config'] != selected.model_dump(mode='json')
                    or intent['request'] != request or intent['envelope'] != envelope
                    or intent['context_profile'] != REVIEWED_CONTEXT_PROFILE or intent['analysis_ingress'] != CANDIDATE_TREE_ANALYSIS
                    or intent.get('public_filing_policy') != public_filing_policy
                    or intent.get('planning_ingress') != QUESTION_TREE_V1):
                raise ValueError('CANDIDATE_CREATION_INTENT_CHANGED')
            bridge = ChatGPTSubscriptionProvider.recover_initialization(root, directory)
        else:
            if directory.exists():
                raise ValueError('NEW_SUBSCRIPTION_TASK_REQUIRED_NO_RETROFIT')
            catalog = self.catalog if self.catalog is not None else AccountStore().cached_models('main')
            policy['account_registration_sha256'] = catalog['registration_sha256']
            bridge = ChatGPTSubscriptionProvider.create(root, directory, request, envelope, selected, policy,
                account_alias='main',model_catalog=catalog, context_profile=REVIEWED_CONTEXT_PROFILE,
                analysis_ingress=CANDIDATE_TREE_ANALYSIS, planning_ingress=QUESTION_TREE_V1,
                public_filing_policy=public_filing_policy)
        self.validate_binding(bridge.binding, bridge.pipeline.config, directory, record)
        if bridge.pipeline.status()['status'] == 'CREATED':
            bridge.pipeline.advance()

    @classmethod
    def validate_binding(cls, binding, config, directory, record):
        expected = cls.policy_terms(record, config['request']['explicit_scope'])
        if (binding['config']['model'] != record['grant']['model']
                or binding['config'].get('service_tier') != record['grant'].get('serviceTier')
                or binding['pipeline_sha256'] != digest(config) or binding['directory'] != str(directory) or
                any(binding['policy'].get(k) != v for k, v in expected.items()) or
                config['request']['request_id'] != 'research-' + record['submissionId']):
            raise ValueError('CANDIDATE_SUBSCRIPTION_BINDING_CHANGED')

    @classmethod
    def inspect(cls, directory, record, config):
        binding = read(directory/'subscription/binding.json')
        cls.validate_binding(binding, config, directory, record)
        ledger = Ledger(directory/'subscription', binding).snapshot()
        recovery = next((r for r in ledger['calls_by_state'] if r['state'] in (
            'SEND_INTENT','RECEIPT_COMPLETE','SUBMITTED','FAILED_RESPONSE','UNKNOWN')), None)
        result = dict(terms=record['grant'], calls=ledger['calls'], writerReserved=ledger['writer_reserved_calls'],
                      stop=ledger['stop'], recovery=recovery)
        if record['grant'].get('serviceTier'):
            result['lastResponseTier'] = next((r['response_tier'] for r in reversed(ledger['calls_by_state'])
                                               if 'response_tier' in r), None)
        return result

    @static_input_scope()
    def advance(self, directory, record, request_id, *, observe_output=None):
        self.validate(record)
        bridge = ChatGPTSubscriptionProvider.open(directory)
        self.validate_binding(bridge.binding, bridge.pipeline.config, directory, record)
        bridge.advance(expected_request_id=request_id, fixture_sender=self.sender, observe_output=observe_output)

    @static_input_scope()
    def review(self, directory, record):
        self.validate(record)
        bridge = ChatGPTSubscriptionProvider.open(directory)
        self.validate_binding(bridge.binding, bridge.pipeline.config, directory, record)
        advance_review(bridge.pipeline)
