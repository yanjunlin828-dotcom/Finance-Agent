"""Explicit model selections -> exact registered content; no output repair.

Only this tagged wire format omits mechanical fields. Legacy complete responses
are parsed unchanged. The canonical response still passes every business gate.
"""
import copy
import json
from finresearch.contracts.quality_v1 import AnalysisResponseQuality
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import VersionRef
from finresearch.storage.research_store_v2 import references

LEGACY_WIRE = 'QUALITY_ANALYSIS_SELECTION_1'
EMBEDDED_WIRE = 'QUALITY_ANALYSIS_SELECTION_2'
WIRE = 'QUALITY_ANALYSIS_SELECTION_3'
PROMPT = """
严格输出JSON对象。当前输出传输合同为QUALITY_ANALYSIS_SELECTION_3，顶层必须带wire_contract。
AI只做内容选择与分析，程序确定性派生机械字段；以本传输schema为准。
PHENOMENON写kind/company_id/fiscal_year/phenomenon_type/relevance/limitations及anchor，
不写statement/dependencies，不输出顶层numeric_claims/disclosure_claims。
NUMERIC的anchor只写calculation_ref；DISCLOSURE的anchor只写quote_handle，
逐字选择已交付单元的model_handle。一个现象仅绑定一个计算或一个引文；不同计算或引文须
创建不同现象，再由JUDGMENT关联综合。主体匹配性须选择所需全部登记计算，不漏年度比率。
同公司/年度的同一calculation_ref或quote_handle只创建一张PHENOMENON卡片；多个问项需要
同一事实时，让各JUDGMENT.phenomenon_refs复用它，不因relevance或问项名称不同重复CREATE。
公司说明与采购支付可能共用同一原文；报表实际支付与公司说明是不同事实，须分别选择相应完整单元。
程序从登记计算生成数值句和锚点，从所选引文生成精确原文、主体前缀及依赖。
JUDGMENT和GAP保留完整字段，判断与关系的原始证据引用由你选择，不会自动补充。
每项answer_item_evaluations保留finding_reviews的发现引用、观察、作用和边界，不写任何basis_refs。
程序从所选发现的实际依赖闭包派生逐成果及问项依据、完整引文身份，不输出quote_handles/quote_ids。
分析问项原文在披露现象anchor中选择。要标ANSWERED必须选择完整COMPLETE单元，
不能只用PARTIAL/AMBIGUOUS支撑完整回答；部分单元可用于明确有边界的LIMITED发现及补查。
本轮生成目录packet.quote_units仅列COMPLETE，新披露anchor从此目录选择。
packet.limited_quote_units保存全部部分或不确定原文供阅读及提出补查，不冒充完整发现。
有限单元没有model_handle，不能据其原文猜写可选择句柄；只从quote_units选择anchor。
纯BACKGROUND问项可用background_quote_handles选择完整原文；ANALYSIS问项此字段只能为空。
判断仍须显式选择phenomenon_refs/dependencies及证据关系，程序不新增你没选的发现或原文。
relations.judgment_ref.kind只能为JUDGMENT；source_ref.kind只能为EVIDENCE/OBSERVATION/CALCULATION。
PHENOMENON在判断phenomenon_refs中关联，证据关系须回到该现象的实际计算或原文，不能以发现代原始依据。
最低计算覆盖看的是answer_item_evaluations.finding_refs的实际依赖闭包，不是本次创建了多少现象。
逐项对照minimum_calculation_refs_by_requirement：若父要求将由全部ANSWERED汇总为MET，
所选实质成果的phenomenon_refs/dependencies必须实际到达该要求的每一个必要计算。
例如创建了两个年度现金流/收入比率现象，却没有接入所评价的判断或finding_refs，仍算遗漏，
不能只引用营收增长、现金流增长和差值便自评充分。用真实相关依赖表达支持关系，不机械挂无关依据。
mutations只更新update_targets中的PHENOMENON/JUDGMENT/GAP卡片；来源、观测、计算及程序比较
是只读资料，仅在reviewed_refs审阅，不能对它们提交KEEP/REVISE/WITHDRAW。
不输出requirement_evaluations或proposal.stop_reason；程序按你的逐问项自评和needs汇总。
父要求有必答OPEN子项则OPEN，有LIMITED子项则LIMITED；全部ANSWERED才MET。
父要求最低计算覆盖、未决缺口、原文完整性、判断限定仍由完整业务校验拒绝不一致。
GAP.status必须显式选择。保留OPEN/WAITING缺口就必须同时提出绑定它的合法needs，
不能把问项写LIMITED而把其缺口留OPEN并省略needs。当前有检索能力时先定向补查；
只有无合法动作才能明确LIMITED缺口及问项。程序不会替你决定缺口已关闭。
不能把未知引文、错误金额或未交付依据交给程序猜测。没有新分析对象的列表显式[]。
"""


def handles(packet):
    """Packet-scoped stable short names; never a cross-task quote identifier."""
    return {f'q{index:04d}': unit for index, unit in
            enumerate(sorted(packet.quote_units, key=lambda q: q.quote_id), 1)}


def wire_schema(schema, packet):
    """Remove only derived fields from a copy of the complete business schema."""
    result = copy.deepcopy(schema)
    result.pop('allOf', None)  # Parent evaluations are deterministically derived.
    def omit(node, fields):
        for field in fields:
            node['properties'].pop(field, None)
        node['required'] = [field for field in node.get('required', []) if field not in fields]
    omit(result, ('requirement_evaluations',))
    result['properties']['wire_contract'] = {'const': WIRE, 'type': 'string'}
    omit(result, ('numeric_claims','disclosure_claims'))
    result['required'] = list(dict.fromkeys([*result['required'], 'wire_contract','need_evaluations']))
    defs = result['$defs']
    relation = defs['EvidenceRelation']['properties']
    # Expose the existing cross-field validator to generation. Do not coerce a
    # finding into evidence or guess which of its sources the model meant.
    for field, kinds in [('judgment_ref',['JUDGMENT']),
                         ('source_ref',['EVIDENCE','OBSERVATION','CALCULATION'])]:
        relation[field] = {'allOf':[relation[field],{'properties':{'kind':{'enum':kinds}}}]}
    targets=[record.ref.model_dump(mode='json') for record in packet.records
        if record.ref.kind in {'PHENOMENON','JUDGMENT','GAP'}]
    defs['RecordMutationQuality']['properties']['target'] = ({'anyOf':[{'type':'null'},
        {'allOf':[{'$ref':'#/$defs/VersionRef'},{'enum':targets}]}]} if targets else {'type':'null'})
    defs['GapRecord']['required'] = list(dict.fromkeys([*defs['GapRecord']['required'],'status']))
    result['allOf'] = [{
        'if': {'properties': {'proposal': {'properties': {'mutations': {'contains': {
            'required':['payload'], 'properties': {'payload': {'type':'object','required':['kind','status'],
                'properties': {'kind': {'const':'GAP'}, 'status': {'enum':['OPEN','WAITING']}}}}}}}}}},
        'then': {'properties': {'proposal': {'required':['needs'],
            'properties': {'needs': {'minItems':1}}}}}}]
    omit(defs['AnalysisProposalQuality'], ('stop_reason',))
    omit(defs['PhenomenonRecord'], ('statement', 'dependencies'))
    defs['PhenomenonRecord']['properties']['phenomenon_type']['enum'] = ['NUMERIC','DISCLOSURE']
    omit(defs['NumericClaim'], ('comparison_period','value','output_unit','status','direction'))
    omit(defs['DisclosureClaimQuality'], ('quote_id','quote','issuer'))
    catalog = handles(packet)
    calc_refs = [r.ref.model_dump(mode='json') for r in packet.records
        if r.lifecycle=='CURRENT' and r.payload.kind=='CALCULATION']
    calc_anchor = {'type':'object','additionalProperties':False,'required':['calculation_ref'],
        'properties':{'calculation_ref':{'allOf':[{'$ref':'#/$defs/VersionRef'},
            {'enum':calc_refs} if calc_refs else {'not':{}}]}}}
    complete = [key for key, unit in catalog.items() if unit.completeness == 'COMPLETE']
    quote_anchor = {'type':'object','additionalProperties':False,'required':['quote_handle'],
        'properties':{'quote_handle':{'type':'string','enum':complete} if complete else {'not':{}}}}
    phenomenon = defs['PhenomenonRecord']
    phenomenon['properties']['anchor'] = {'oneOf':[calc_anchor,quote_anchor]}
    phenomenon['required'].append('anchor')
    phenomenon['allOf'] = [
        {'if':{'properties':{'phenomenon_type':{'const':kind}}},
         'then':{'properties':{'anchor':choice}}}
        for kind,choice in (('NUMERIC',calc_anchor),('DISCLOSURE',quote_anchor))]
    defs['DisclosureClaimQuality']['properties']['quote_handle'] = (
        {'type':'string','enum':list(catalog)} if catalog else {'not':{}})
    defs['DisclosureClaimQuality']['required'].append('quote_handle')
    evaluation = defs['AnswerItemEvaluation']
    omit(evaluation, ('basis_refs','quote_ids'))
    omit(defs['FindingReview'], ('basis_refs',))
    evaluation['properties']['background_quote_handles'] = {'type':'array', 'items':
        {'type':'string','enum':complete} if complete else {'not':{}}}
    background_ids = [item.item_id for item in packet.spec.answer_items if item.answer_mode=='BACKGROUND' and packet.company_id in item.company_ids]
    evaluation['allOf'] = [{'if': {'required':['item_id'], 'properties':{'item_id':
        {'enum':background_ids} if background_ids else {'not':{}}}}, 'else':{
            'properties':{'background_quote_handles':{'maxItems':0}}}}]
    for name in ('NumericClaim','DisclosureClaimQuality','RequirementEvaluation'):
        defs.pop(name, None)  # Unused mechanical shapes are not generation choices.
    return result


def model_packet(packet):
    data = packet.model_dump(mode='json')
    lookup = {unit.quote_id: key for key, unit in handles(packet).items()}
    for unit in data['quote_units']:
        if unit['completeness']=='COMPLETE':
            unit['model_handle'] = lookup[unit['quote_id']]
    sources={(r.ref.record_id,r.ref.version):r.payload for r in packet.records if r.ref.kind=='EVIDENCE'}
    def source_order(unit):
        span=unit['ordered_ranges'][0];ref=span['source_ref']
        loc=sources[(ref['record_id'],ref['version'])].locators[span['locator_index']]
        return (loc.document_id,loc.pdf_page,loc.line_start,span['start'],-span['end'])
    data['quote_units'].sort(key=source_order)
    data['limited_quote_units'] = [unit for unit in data['quote_units'] if unit['completeness']!='COMPLETE']
    data['quote_units'] = [unit for unit in data['quote_units'] if unit['completeness']=='COMPLETE']
    return data


def decode(packet, raw_text, *, observations=()):
    return _decode(packet, raw_text, finding_scope=False, observations=observations)


def decode_finding_view(packet, raw_text):
    """Internal derived view: no item sufficiency or stop decision is inferred."""
    return _decode(packet, raw_text, finding_scope=True)


def decode_item_view(packet, raw_text, item_keys):
    """Internal exact item scope; no parent or global stop decision is inferred."""
    return _decode(packet, raw_text, finding_scope=False, item_scope=tuple(tuple(k) for k in item_keys))


def _decode(packet, raw_text, *, finding_scope, item_scope=None, observations=()):
    """Return canonical pre-normalization response and reproducible projection.

    Current packet contents alone provide templates. Model choices, company,
    fiscal year, judgments, reviews and needs are not corrected or inferred.
    """
    from finresearch.contracts.execution import artifact_capabilities
    artifact_capabilities(packet, 'ANALYSIS')
    data = json.loads(raw_text)
    if item_scope is not None and 'wire_contract' not in data:
        raise ValueError('Derived item checks require an explicit view wire')
    if finding_scope and ('wire_contract' not in data or any(data.get(key) for key in
            ('answer_item_evaluations', 'need_evaluations')) or data['proposal'].get('needs')):
        raise ValueError('Derived finding view cannot contain item or need decisions')
    if 'wire_contract' not in data:
        return AnalysisResponseQuality.model_validate(data), ()
    wire_contract = data.pop('wire_contract')
    if wire_contract not in {WIRE,EMBEDDED_WIRE,LEGACY_WIRE}:
        raise ValueError('未知模型选择合同')
    if 'requirement_evaluations' in data or 'stop_reason' in data['proposal']:
        raise ValueError('选择合同禁止模型提供程序汇总字段')
    from finresearch.workflow.projection.analysis_packets import ref_key, numeric_statement, direction
    from finresearch.workflow.evidence.evidence_units import issuer_prefix
    catalog = handles(packet)
    if wire_contract in {WIRE,EMBEDDED_WIRE}:
        if 'numeric_claims' in data or 'disclosure_claims' in data:
            raise ValueError('第二版选择合同禁止并行锚点表')
        data.update(numeric_claims=[],disclosure_claims=[])
        for mutation in data['proposal'].get('mutations', []):
            payload = mutation.get('payload')
            if not payload or payload.get('kind') != 'PHENOMENON':
                continue
            anchor = payload.pop('anchor')
            ref = ({'record_id':mutation['local_id'],'version':1,'kind':'PHENOMENON'}
                if mutation['operation']=='CREATE' else
                {**mutation['target'],'version':mutation['target']['version']+1})
            if payload['phenomenon_type']=='NUMERIC' and set(anchor)=={'calculation_ref'}:
                data['numeric_claims'].append({'phenomenon_ref':ref,**anchor})
            elif payload['phenomenon_type']=='DISCLOSURE' and set(anchor)=={'quote_handle'}:
                data['disclosure_claims'].append({'phenomenon_ref':ref,**anchor})
            else:
                raise ValueError('每个现象必须恰好选择一个同类型锚点')
    current = {ref_key(record.ref): record for record in packet.records if record.lifecycle == 'CURRENT'}
    def key(ref):
        return ref_key(VersionRef.model_validate(ref))
    def select(handle):
        if handle not in catalog:
            raise ValueError('引文句柄不是本次交付单元：' + str(handle))
        return catalog[handle]
    mutations = {}
    for mutation in data['proposal'].get('mutations', []):
        if mutation['operation'] not in {'CREATE','REVISE'}:
            continue
        payload = mutation['payload']
        target = ({'record_id':mutation['local_id'], 'version':1, 'kind':payload['kind']}
            if mutation['operation'] == 'CREATE' else
            {**mutation['target'], 'version':mutation['target']['version']+1})
        if key(target) in mutations:
            raise ValueError('重复修改对象')
        mutations[key(target)] = payload
        if payload['kind'] == 'PHENOMENON' and ('statement' in payload or 'dependencies' in payload):
            raise ValueError('选择合同禁止模型提供派生现象原文/依赖')
    anchors = set()
    for claim in data['numeric_claims']:
        if set(claim) != {'phenomenon_ref','calculation_ref'}:
            raise ValueError('数值选择只能含现象和登记计算引用')
        record = current.get(key(claim['calculation_ref']))
        payload = mutations.get(key(claim['phenomenon_ref']))
        if record is None or record.payload.kind != 'CALCULATION' or payload is None:
            raise ValueError('数值选择未绑定当前登记计算及本次现象')
        if payload['kind'] != 'PHENOMENON' or payload['phenomenon_type'] != 'NUMERIC':
            raise ValueError('数值选择现象类型错误')
        if key(claim['phenomenon_ref']) in anchors:
            raise ValueError('选择锚点重复')
        anchors.add(key(claim['phenomenon_ref']))
        calc = record.payload.calculation
        claim.update(comparison_period=list(calc.comparison_period), value=None if calc.value is None else str(calc.value),
            output_unit=calc.output_unit, status=calc.status, direction=direction(calc))
        payload.update(statement=numeric_statement(record), dependencies=[claim['calculation_ref']])
    for claim in data['disclosure_claims']:
        if set(claim) != {'phenomenon_ref','quote_handle'}:
            raise ValueError('引文选择只能含现象引用和本次句柄')
        unit = select(claim.pop('quote_handle'))
        payload = mutations.get(key(claim['phenomenon_ref']))
        if payload is None or payload['kind'] != 'PHENOMENON' or payload['phenomenon_type'] != 'DISCLOSURE':
            raise ValueError('引文选择未绑定本次披露现象')
        if key(claim['phenomenon_ref']) in anchors:
            raise ValueError('选择锚点重复')
        anchors.add(key(claim['phenomenon_ref']))
        claim.update(quote_id=unit.quote_id, quote=unit.raw_quote, issuer=unit.issuer)
        payload.update(statement=issuer_prefix(unit.issuer)+unit.raw_quote,
            dependencies=[ref.model_dump(mode='json') for ref in unit.source_refs])
    # Added only after validating the complete wire. Neither raw statements nor
    # observation anchors can be supplied by model selections.
    for mutation, boundary in observations:
        target = boundary.finding_ref.model_dump(mode='json')
        item, = [i for i in data['answer_item_evaluations'] if i['item_id'] == boundary.item_id]
        if key(target) in mutations or item['company_id'] != boundary.company_id:
            raise ValueError('Observation finding has incompatible ownership')
        mutations[key(target)] = mutation['payload']
        data['proposal']['mutations'].append(mutation)
        item['finding_refs'].append(target)
        item['finding_reviews'].append(dict(finding_ref=target, observation=boundary.known_facts[0],
            contribution='DESCRIBE', effect='保留子问题已核对的报表金额。', boundary=boundary.assertion_ceiling))
    combined = {key_: record.payload.model_dump(mode='json') for key_, record in current.items()}
    for mutation in data['proposal'].get('mutations', []):
        if mutation['operation'] in {'REVISE','WITHDRAW'}:
            combined.pop(key(mutation['target']), None)
    combined.update(mutations)
    def source_closure(refs, *, include_findings=False):
        found, seen, pending = {}, set(), list(refs)
        while pending:
            ref = pending.pop(); ref = ref.model_dump(mode='json') if isinstance(ref, VersionRef) else ref
            ref_key_ = key(ref)
            if ref_key_ in seen:
                continue
            seen.add(ref_key_)
            payload = combined.get(ref_key_)
            if payload is None:
                raise ValueError('汇总发现含未知/过期引用：' + ref['record_id'])
            if include_findings or ref['kind'] in {'EVIDENCE','OBSERVATION','CALCULATION'}:
                found[ref_key_] = ref
            pending.extend(references(payload))
        return [found[k] for k in sorted(found)]
    evaluations = data['answer_item_evaluations']
    item_defs = {item.item_id:item for item in packet.spec.answer_items if packet.company_id in item.company_ids}
    for evaluation in evaluations:
        if 'basis_refs' in evaluation or 'quote_ids' in evaluation:
            raise ValueError('选择合同禁止重复提供问项汇总依据/旧引文ID')
        if wire_contract == WIRE:
            if 'quote_handles' in evaluation:
                raise ValueError('第三版分析问项引文由发现派生，禁止重复选择')
            item = item_defs.get(evaluation['item_id'])
            background = evaluation.pop('background_quote_handles', [])
            if background and (item is None or item.answer_mode!='BACKGROUND'):
                raise ValueError('背景引文选择不能替代分析发现')
            units = [select(handle) for handle in background]
            reached = source_closure(evaluation.get('finding_refs', []), include_findings=True)
            for unit in packet.quote_units:
                if unit.completeness != 'COMPLETE':
                    continue
                for ref in reached:
                    payload = combined[key(ref)]
                    if (payload.get('kind')=='PHENOMENON' and payload.get('phenomenon_type')=='DISCLOSURE'
                            and payload.get('statement')==issuer_prefix(unit.issuer)+unit.raw_quote
                            and {key(r) for r in unit.source_refs}<={key(r) for r in payload['dependencies']}):
                        if unit not in units:units.append(unit)
                        break
            for review in evaluation.get('finding_reviews', []):
                if 'basis_refs' in review:
                    raise ValueError('第三版逐成果依据由所选发现派生，禁止重复提供')
                review['basis_refs'] = source_closure([review['finding_ref']])
        else:
            units = [select(handle) for handle in evaluation.pop('quote_handles')]
        evaluation['quote_ids'] = [unit.quote_id for unit in units]
        # Reviews remain the AI's explicit source choices; no sources from a
        # different finding or an arbitrary entire packet are supplied here.
        basis = [ref for review in evaluation.get('finding_reviews', []) for ref in review['basis_refs']]
        basis.extend(ref.model_dump(mode='json') for unit in units for ref in unit.source_refs)
        unique = {key(ref): ref for ref in basis}
        evaluation['basis_refs'] = [unique[k] for k in sorted(unique)]
    if finding_scope:
        data['requirement_evaluations'] = []
        data['proposal']['stop_reason'] = None
        response = AnalysisResponseQuality.model_validate(data)
        return response, ({'kind': 'DERIVED_FINDING_PROJECTION', 'wire_contract': wire_contract,
            'selected_view_sha256': stable_sha256(json.loads(raw_text)),
            'projected_response_sha256': stable_sha256(response.model_dump(mode='json')),
            'full_response_accepted': False},)
    by_id = {evaluation['item_id']:evaluation for evaluation in evaluations}
    if item_scope is not None:
        expected = {(packet.company_id, item) for item in item_defs}
        keys = [(e['company_id'], e['item_id']) for e in evaluations]
        if (not item_scope or len(set(item_scope)) != len(item_scope) or not set(item_scope) <= expected
                or len(keys) != len(set(keys)) or set(keys) != set(item_scope)
                or data.get('need_evaluations')):
            raise ValueError('Derived item view requires its exact explicit item scope and no need evaluations')
        data['requirement_evaluations'] = []
        data['proposal']['stop_reason'] = None
        response = AnalysisResponseQuality.model_validate(data)
        return response, ({'kind': 'DERIVED_ITEM_PROJECTION', 'wire_contract': wire_contract,
            'item_keys': item_scope, 'selected_view_sha256': stable_sha256(json.loads(raw_text)),
            'projected_response_sha256': stable_sha256(response.model_dump(mode='json')),
            'full_response_accepted': False},)
    if len(by_id) != len(evaluations) or set(by_id) != set(item_defs):
        raise ValueError('问项自评缺失/重复/越界')
    parents = []
    for identifier in sorted({item.parent_requirement_id for item in item_defs.values()}):
        children = [by_id[item.item_id] for item in item_defs.values() if item.parent_requirement_id == identifier and item.mandatory]
        if not children:
            children = [by_id[item.item_id] for item in item_defs.values() if item.parent_requirement_id == identifier]
        states = {child['status'] for child in children}
        status = 'OPEN' if 'OPEN' in states else 'MET' if states == {'ANSWERED'} else 'LIMITED'
        refs = [ref for child in children for ref in (*child.get('finding_refs', []), *child['basis_refs'])]
        parents.append({'requirement_id':identifier,'status':status, 'basis_refs':source_closure(refs),
            'explanation':'程序按模型逐问项自评汇总，未独立证明充分性。',
            'limitations':['逐问项自评及其限定仍为MODEL_SELF，不是独立语义认证。'], 'evaluation_source':'MODEL_SELF'})
    data['requirement_evaluations'] = parents
    data['proposal']['stop_reason'] = (None if data['proposal'].get('needs', []) else
        'ANSWER_REQUIREMENTS_MET' if all(parent['status']=='MET' for parent in parents) else 'NO_ACTIONABLE_GAP')
    response = AnalysisResponseQuality.model_validate(data)
    projection = ({'kind':'WIRE_PROJECTION','wire_contract':wire_contract,
        'selected_response_sha256':stable_sha256(json.loads(raw_text)),
        'projected_response_sha256':stable_sha256(response.model_dump(mode='json'))},)
    return response, projection
