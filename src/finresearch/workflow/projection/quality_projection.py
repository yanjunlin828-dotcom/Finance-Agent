"""Rebuild mandatory qualifier and item projections from one accepted commit."""
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import Qualifier, QualifierRequirement
from finresearch.workflow.projection.analysis_packets import ref_key


WRITING_POLICY = 'context-writing-policy-2'


def project_qualifiers(response, view, current_relations=(), *, writing_policy=None,
                       finding_boundaries=()):
    """Program assigns IDs only after local references have been remapped."""
    if writing_policy not in (None, WRITING_POLICY):
        raise ValueError('Unknown frozen writing policy')
    result = {}
    company = response['answer_item_evaluations'][0]['company_id']
    def add(requirement, refs=(), items=(), companies=()):
        requirement = QualifierRequirement.model_validate(requirement)
        data = {'requirement': requirement.model_dump(mode='json'),
                'applies_to_refs': list(refs), 'item_ids': list(items), 'mandatory': True, 'company_ids': list(companies)}
        identity = 'qual-' + stable_sha256(data)[:32]
        result[identity] = Qualifier(qualifier_id=identity, **data).model_dump(mode='json')
    add({'reason_code': 'SOURCE_BOUNDARY', 'detail': '仅冻结快照与截止日；AI自评未经独立语义审核'})
    for e in response['answer_item_evaluations']:
        for requirement in e['limitation_requirements']:
            add(requirement, e['finding_refs'], (e['item_id'],), (e['company_id'],))
        if e['status'] != 'ANSWERED':
            add({'reason_code': 'MISSING_EVIDENCE', 'detail': e['explanation'], 'refs': e['gap_refs']},
                e['finding_refs'], (e['item_id'],), (e['company_id'],))
    for record in view.values():
        p = record.payload
        if p.kind == 'JUDGMENT' and record.lifecycle == 'CURRENT' and p.company_id == company:
            for q in p.qualifier_requirements:
                add(q, (record.ref.model_dump(mode='json'),), p.answer_item_ids, (p.company_id,))
            # These are AI-authored inference limits, not program conclusions.
            # Keep their exact text and scope in the mandatory author handoff.
            boundary = '；'.join(dict.fromkeys((p.assertion_ceiling, *p.limitations)))
            add({'reason_code': 'SOURCE_BOUNDARY', 'detail': boundary},
                (record.ref.model_dump(mode='json'),), p.answer_item_ids, (p.company_id,))
    disclosures = {stable_sha256(claim['phenomenon_ref']): claim for claim in response['disclosure_claims']}
    # KEEP/no-op normalization removes repeated anchors, not the issuer scope.
    # Rebuild only from current previously validated immutable disclosure text.
    from finresearch.workflow.evidence.evidence_units import issuer_prefix
    for record in view.values():
        if record.lifecycle == 'CURRENT' and record.payload.kind == 'PHENOMENON' and record.payload.phenomenon_type == 'DISCLOSURE' and record.payload.company_id == company:
            issuer = next((i for i in ('COMPANY', 'AUDITOR', 'UNKNOWN') if record.payload.statement.startswith(issuer_prefix(i))), None)
            if issuer:
                ref = record.ref.model_dump(mode='json')
                disclosures[stable_sha256(ref)] = {'phenomenon_ref': ref, 'issuer': issuer}
    if writing_policy == WRITING_POLICY:
        # These are accepted, remapped C4 declarations with program-resolved
        # provenance, not publisher-prefix guesses or fresh model judgements.
        by_ref = {}
        for boundary in finding_boundaries:
            by_ref.setdefault(stable_sha256(boundary['finding_ref']), []).append(boundary)
        intrinsic = {
            'COMPANY_EXPLANATION': ('COMPANY_ATTRIBUTION', '公司解释不证明独立机制'),
            'PERIOD_FLOW': ('SOURCE_BOUNDARY', '期间现金流量不等于采购确认额、收入确认额或期末余额'),
            'PERIOD_END_BALANCE': ('SOURCE_BOUNDARY', '期末余额及其变动不等于当期现金收支或逐笔结算'),
            'AGE_DISTRIBUTION': ('SOURCE_BOUNDARY', '账龄及集中度只反映披露范围，不能据此识别全部交易的现金支付机制'),
            'AUDIT_BACKGROUND': ('AUDITOR_SCOPE', '关键审计事项背景不构成对单项经营机制的独立意见'),
            'AUDIT_PROCEDURE': ('AUDITOR_SCOPE', '审计程序及整份报表意见不等于单项经营机制证明'),
            'AUDIT_OPINION': ('AUDITOR_SCOPE', '整份报表的审计意见不等于对单项经营机制的独立意见'),
        }
        for key, claim in disclosures.items():
            bounds = by_ref.get(key, ())
            types = {b.get('attribution', {}).get('fact_type') for b in bounds}
            issuers = {b.get('attribution', {}).get('source_issuer') for b in bounds}
            if len(types) == 1 and types <= {'DISCLOSURE', *intrinsic} and issuers and issuers <= {'COMPANY', 'AUDITOR'}:
                kind = next(iter(types))
                if kind in intrinsic:
                    code, detail = intrinsic[kind]
                    # No item owner: this restriction belongs to the source
                    # fact itself and follows its actual dependency closure.
                    add({'reason_code': code, 'detail': detail}, (claim['phenomenon_ref'],), companies=(company,))
            else:
                # Missing/conflicting classifications keep the old protection.
                issuer = claim['issuer']
                add({'reason_code': 'SOURCE_BOUNDARY', 'detail':
                    '公司解释不证明独立机制' if issuer == 'COMPANY' else
                    '审计程序/整份报表意见不等于单项机制证明' if issuer == 'AUDITOR' else
                    '原文发言主体尚未明确'}, (claim['phenomenon_ref'],),
                    tuple(sorted({b['item_id'] for b in bounds})), (company,))
        disclosures = {}
    for claim in disclosures.values():
        issuer = claim['issuer']
        add({'reason_code': 'COMPANY_ATTRIBUTION' if issuer == 'COMPANY' else 'AUDITOR_SCOPE' if issuer == 'AUDITOR' else 'SOURCE_BOUNDARY',
             'detail': '公司解释不证明独立机制' if issuer == 'COMPANY' else '审计程序/整份报表意见不等于单项机制证明' if issuer == 'AUDITOR' else '原文发言主体尚未明确'},
            (claim['phenomenon_ref'],), companies=(company,))
    for relation in (*current_relations, *response['proposal']['relations']):
        judgment = view.get(relation['judgment_ref']['record_id'])
        if relation['relation'] in {'WEAKEN', 'CONTRADICT'} and judgment and judgment.payload.company_id == company:
            add({'reason_code': 'COUNTEREVIDENCE', 'detail': relation['explanation'] + '；' + relation['assertion_ceiling'],
                 'refs': [relation['source_ref']]}, (relation['judgment_ref'],), companies=(company,))
    return [result[k] for k in sorted(result)]


def answer_projection(spec, commit, current):
    """Invalidate precise refs or changed company material, including zero findings.

    The accepted commit pins its actual input content. Overlapping locators,
    rankings and need IDs alone cannot produce a material change.
    """
    from finresearch.storage.research_store_v2 import references
    from finresearch.workflow.orchestration.material_executor import content_fingerprint
    from finresearch.workflow.orchestration.material_coverage import owner
    current = tuple(current)
    evaluations = {(e['company_id'], e['item_id']): e for e in commit['evaluations']['answer_item_evaluations']} if commit else {}
    changed = commit is not None and commit.get('evaluated_material_sha256') != content_fingerprint(
        r for r in current if owner(r) == commit['company_id'])
    heads = {ref_key(r.ref): r for r in current if r.lifecycle == 'CURRENT'}
    rows = []
    for item in spec.answer_items:
        for company in item.company_ids:
            e = evaluations.get((company, item.item_id))
            pending = e is not None and (changed or any(ref_key(ref) not in heads for ref in references(e)))
            rows.append({'company_id': company, 'item_id': item.item_id,
                'status': 'PENDING_RECHECK' if pending else e['status'] if e else 'UNEVALUATED',
                'model_evaluation': e, 'commit_id': commit['result']['operation_id'] if e else None})
    return rows


def prepare_author_input(session, sources):
    """Actual quote/qualifier handoff for the Q6 frozen writer.

    This read-only projection keeps the same raw units. The final assembler
    separately measures and freezes the complete messages before the call.
    """
    from finresearch.contracts.quality_v1 import AuthorInputQuality
    from finresearch.workflow.evidence.evidence_units import build_units, register_sections
    if not session.codec.quality:
        raise ValueError('作者质量投影仅适用于显式新合同')
    spec = sources.validate_session(session)
    for company in spec.scope.companies:
        commit = session.store.latest_quality_commit(company)
        if commit and commit['accepted_analysis'].get('contract_revision') == 'context_analysis_1':
            raise ValueError('C4成果须显式prepare_context_handoff准备C5交接；禁止回退旧作者输入，实际作者执行等待C6')
    records = session.store.current_view()
    commits = [session.store.latest_quality_commit(c) for c in spec.scope.companies]
    sections = register_sections(sources)
    counts = {f'{loc.document_id}:{loc.pdf_page}': len(sources.by_page[(loc.document_id, loc.pdf_page)].normalized_text.splitlines())
        for record in records if record.payload.kind == 'EVIDENCE' for loc in record.payload.locators}
    qualifiers = {q['qualifier_id']: q for commit in commits if commit for q in commit['qualifiers']}
    return AuthorInputQuality(spec=spec, accepted_commit_ids=tuple(commit['result']['operation_id'] for commit in commits if commit),
        quote_units=build_units(records, sections=sections, page_line_counts=counts),
        qualifiers=tuple(Qualifier.model_validate(q) for q in qualifiers.values()))
