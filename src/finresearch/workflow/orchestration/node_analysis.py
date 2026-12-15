"""Read-only postorder selection for the first analysis pass."""
import hashlib
import json

from finresearch.contracts.leaf_analysis import LOCAL_READ_SCHEMAS, NODE_POSTORDER
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import SplitNode
from finresearch.workflow.orchestration.planning_tree import effective_question_tree, local_refinement
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.projection.analysis_packets import adopted_node_summary, node_analysis_input


def next_analysis_node(store, prepared, item_id):
    """Select one node in a frozen company packet. Does not register, send or commit.

    The caller supplies an assembler-loaded packet. Only store.analysis_result
    supplies adopted answers. An outstanding work item is returned to its
    existing owner until acceptance. OPEN blocks ancestors but not siblings.
    """
    base = prepared.identity.model_dump(mode="json")
    workset = prepared.context["projection"]["payload"]["planning_leaf_workset"]
    return next_workset_node(store, base, workset, item_id)


class LocalGapUnavailable(ValueError):
    """There is no reviewed, fully covered new range for this node."""


def verify_gap_owner(assembler, owner):
    store = assembler.session.store
    prepared = assembler.load(owner['work_item_id'])
    focus = prepared.packet.planning_leaf_workset['node_scope']
    actual = persisted_node_adoption(store, store.packet(owner['work_item_id']), focus['input'],
        owner['planning_sha256'], owner['item_id'], carried_from=owner['input_revision'])
    if (actual is None or actual[1] != owner['proof'] or actual[0]['status'] != 'OPEN'
            or prepared.identity.input_revision != owner['input_revision']
            or prepared.identity.company_id != owner['company_id'] or focus['input']['node_id'] != owner['node_id']
            or focus['base_packet_sha256'] != owner['base_packet_sha256']):
        raise UnsafeResume('Follow-up owner differs from the registered open leaf')
    record = json.loads((store.path.parent/'analysis_validation'/(actual[1]+'.json')).read_bytes())
    if owner.get('local_refinement') != local_refinement(record, prepared.packet.planning_leaf_workset['trees']):
        raise UnsafeResume('Local change differs from the original accepted OPEN proof')
    if record['node_adoption']['answer']['material_need'] != owner['need']:
        raise UnsafeResume('Follow-up need differs from its adopted request')
    if 'read_ranges' in owner and owner['read_ranges'] != [
            r for use in record['node_adoption']['evidence'] for r in use.get('source_ranges', ())]:
        raise UnsafeResume('Follow-up ranges differ from the adopted excerpts')
    refs = owner['need']['target_refs']
    document, = {s['document_id'] for s in actual[0]['source_ranges'] if s['source_ref'] in refs}
    return document


class NodeGapPending(Exception):
    def __init__(self, owner, *, completed=()):
        super().__init__('Registered open leaf requires local material')
        self.owner = owner
        self.completed = completed


def _gap_owner(store, workset, focus, identity, stamp):
    from finresearch.contracts.planning_tree import LeafNode

    node_id = focus['input']['node_id']
    tree = effective_question_tree(workset, focus['item_id'])
    if not any(isinstance(node, LeafNode) and node.id == node_id for node in tree.nodes):
        return None
    artifact = json.loads((store.path.parent / 'analysis_validation' / (stamp + '.json')).read_bytes())
    need = artifact['node_adoption']['answer'].get('material_need')
    if need is None:
        return None
    change = local_refinement(artifact, workset['trees'])
    read_ranges = [r for use in artifact['node_adoption']['evidence']
                   for r in use.get('source_ranges', ())]
    return dict(item_id=focus['item_id'], node_id=node_id, work_item_id=identity['work_item_id'],
                read_ranges=read_ranges,
                proof=stamp, **({'local_refinement': change} if change is not None else {}),
                company_id=identity['company_id'], input_revision=identity['input_revision'],
                base_packet_sha256=focus['base_packet_sha256'], planning_sha256=workset['planning_sha256'],
                need=need)


def final_open_gap(store, prepared):
    """Resolve only the final leaf that already published a valid OPEN proof."""
    ingress = prepared.context.get('analysis_ingress', {}) if prepared.context else {}
    if ingress.get('schema') not in LOCAL_READ_SCHEMAS:
        return None
    workset = prepared.packet.planning_leaf_workset
    focus = workset['node_scope']
    if 'other_item_roots' not in focus or 'children' in focus['input'] or 'node_read' in workset:
        return None
    identity = prepared.identity.model_dump(mode='json')
    registration = store.packet(identity['work_item_id'])
    result = persisted_node_adoption(store, registration, focus['input'], workset['planning_sha256'], focus['item_id'])
    if result is not None and result[0]['status'] == 'OPEN':
        return _gap_owner(store, workset, focus, identity, result[1])
    return None


def company_node_work_id(company, node_read=None):
    work = 'first-analysis-' + company.replace('.', '-')
    if node_read is not None:
        work += '-' + stable_sha256([node_read['proof'], node_read['action_id']])[:24]
    return work


def persisted_node_adoption(store, registration, content, planning_sha, item_id, *, carried_from=None):
    """Reconstruct against the original work. Only a published validation can unblock a parent."""
    from finresearch.contracts.research_v2 import PacketIdentity
    from finresearch.storage.research_store_v2 import encoded
    from finresearch.workflow.analysis.context_analysis import load_context, node_adoption_artifact, verify_task_ingress
    from finresearch.workflow.evidence.context_requirement_store import verify_requirement_binding

    identity = PacketIdentity.model_validate(registration['identity'])
    receipt = store.work(identity.work_item_id)['receipt']
    if receipt is None:
        return None
    directory = store.path.parent
    if registration['relative_path'] != 'packets/' + identity.packet_sha256 + '.json':
        raise UnsafeResume('Node registration has a different packet path')
    raw = (directory / registration['relative_path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != identity.packet_sha256:
        raise UnsafeResume('Node packet bytes changed')
    packet = store.codec.packet.model_validate_json(raw)
    context = load_context(directory, identity, packet)
    if not context or registration['context_binding'] != {'wire': NODE_POSTORDER, 'artifact_id': context['artifact_id']}:
        raise UnsafeResume('Adopted node differs from the registered context')
    focus = packet.planning_leaf_workset['node_scope']
    if (packet.work_item_id != identity.work_item_id or packet.company_id != identity.company_id
            or packet.input_revision != identity.input_revision or packet.spec.digest != identity.spec_sha256
            or focus['input'] != content or focus['item_id'] != item_id
            or packet.planning_leaf_workset['planning_sha256'] != planning_sha):
        raise UnsafeResume('Adopted node does not belong to the current tree and children')
    messages = (directory / 'analysis_messages' / (identity.prompt_sha256 + '.json')).read_bytes()
    if hashlib.sha256(messages).hexdigest() != identity.prompt_sha256 or json.loads(messages) != context['projection']['messages']:
        raise UnsafeResume('Stored node messages differ from the registered request')
    with store.transaction() as conn:
        manifest = store._task(conn)['manifest']
        current_revision = store._revision(conn)
        carry = (carried_from == identity.input_revision and current_revision >= identity.input_revision
                 and context['analysis_ingress']['schema'] in LOCAL_READ_SCHEMAS)
        if (current_revision != identity.input_revision and not carry) or manifest['spec'] != packet.spec.model_dump(mode='json'):
            raise UnsafeResume('Adopted node belongs to an expired revision or goal')
        verify_task_ingress(directory, manifest, context['analysis_ingress'])
        verify_requirement_binding(store, conn, packet, context)
    try:
        artifact = node_adoption_artifact(identity, context, receipt)
    except ValueError:
        # A received invalid answer remains the current work for the formal rejection path.
        return None
    stamp = stable_sha256(artifact)
    path = directory / 'analysis_validation' / (stamp + '.json')
    if not path.is_file():
        return None
    if path.read_bytes() != encoded(artifact).encode('utf-8'):
        raise UnsafeResume('Published node validation differs from its reconstructed proof')
    summary = artifact['node_adoption']['summary']
    if carry:
        from finresearch.workflow.evidence.context_adoption import closure
        from finresearch.workflow.evidence.context_evidence import records_by_ref, ref_key
        archive = context['canonical_packet']
        records = records_by_ref(archive)
        direct = [ref for row in content.get('evidence', ()) for ref in row['refs']] + summary['evidence_refs']
        for key, payload in closure({k: r['payload'] for k, r in records.items()}, direct).items():
            current = store.current(records[key]['ref']['record_id'])
            if (current.lifecycle != 'CURRENT' or ref_key(current.ref.model_dump(mode='json')) != key
                    or current.payload.model_dump(mode='json') != payload):
                raise UnsafeResume('Retained node evidence is stale or its version changed')
    return summary, stamp


def material_limit(workset, item_id, node_id):
    """Close a known gap without asking the model to invent a missing value."""
    reason = workset.get("node_limit_reasons", {}).get(node_id)
    rows = workset.get("leaf_evidence", {}).get(node_id)
    if rows and not reason and all(row['kind'] in {'METRIC', 'CALCULATION'} for row in rows):
        blocked = [r for r in rows if r['kind'] == 'CALCULATION' and r['state'] == 'NOT_COMPARABLE'
                   and r['mandatory'] and r['calculation_limits']]
        # Keep the company root and any text interpretation on their usual path.
        if (blocked and any(t['answer_item_id'] == item_id and t['root_id'] != node_id for t in workset['trees'])
                and all(r['company_id'] == workset['company_id'] and (r in blocked or
                        r['state'] in {'AVAILABLE', 'DELIVERED'} and r['refs']) for r in rows)):
            from finresearch.workflow.analysis.context_analysis import comparison_limit
            detail = comparison_limit(blocked)
            refs = [ref for row in rows if row not in blocked for ref in row['refs']]
            summary = dict(node_id=node_id, status="LIMITED", conclusion=detail,
                           limitations=[detail], evidence_refs=refs, source_ranges=[])
            return summary, stable_sha256(["comparison-limit", workset["company_id"], workset["planning_sha256"],
                                           item_id, summary, blocked])
    if not reason or not rows or any(row.get("refs") for row in rows):
        return None
    from finresearch.workflow.analysis.context_analysis import node_limit_description
    detail = node_limit_description(reason)
    summary = dict(node_id=node_id, status="LIMITED", conclusion=detail,
                   limitations=[detail], evidence_refs=[], source_ranges=[])
    digest = stable_sha256(["material-limit", workset["company_id"], workset["planning_sha256"],
                            item_id, summary, reason, [r["evidence_id"] for r in rows]])
    return summary, digest


def next_workset_node(store, base, workset, item_id, *, local_gaps=False, continuation=None, company_roots=False):
    """Use the same dependency walk before installing any executable company packet."""
    if base["role"] != "ANALYSIS" or workset["company_id"] != base["company_id"]:
        raise UnsafeResume("Frozen analysis workset belongs to another role or company")
    tree = effective_question_tree(workset, item_id)
    nodes = {node.id: node for node in tree.nodes}
    registered = set(store.work_ids())
    accepted = {}
    blocked = []
    affected = set()
    if continuation and item_id == continuation['item_id']:
        affected.add(continuation['node_id'])
        if (revision := continuation.get('local_refinement')) is not None:
            affected.update((revision['read_id'], revision['basis_id']))
        parents = {child: n.id for n in tree.nodes if isinstance(n, SplitNode) for child in n.child_ids}
        ancestor = continuation['node_id']
        while ancestor in parents:
            ancestor = parents[ancestor]
            affected.add(ancestor)

    def postorder(node):
        if isinstance(node, SplitNode):
            for child in node.child_ids:
                yield from postorder(nodes[child])
        yield node

    for node in postorder(nodes[tree.root_id]):
        child_ids = node.child_ids if isinstance(node, SplitNode) else ()
        if any(key not in accepted for key in child_ids):
            continue
        children = [accepted[key] for key in child_ids]
        content = node_analysis_input(node, workset, [summary for summary, _ in children])
        # The parent work also binds the accepted versions of its direct children.
        work = "node-analysis-" + stable_sha256([base["packet_sha256"], workset["planning_sha256"],
            item_id, content, [digest for _, digest in children]])
        carried_from = None
        if continuation and node.id not in affected and work not in registered:
            prior = "node-analysis-" + stable_sha256([continuation['base_packet_sha256'], workset['planning_sha256'],
                item_id, content, [digest for _, digest in children]])
            if prior in registered:
                work, carried_from = prior, continuation['input_revision']
        identity_fields = dict(node_id=node.id, work_item_id=work)
        if work not in registered:
            if local_gaps and (limit := material_limit(workset, item_id, node.id)):
                accepted[node.id] = limit
                continue
            step = dict(state="READY", input=content, **identity_fields)
            if children and node.id == tree.root_id:
                step['child_adoptions'] = [digest for _, digest in children]
            if continuation and children:
                step['direct_child_proofs'] = [digest for _, digest in children]
            return step

        registration = store.packet(work)
        identity = registration["identity"]
        if (identity["work_item_id"] != work or any(identity[k] != base[k]
                for k in ("role", "company_id", "spec_sha256"))
                or identity['input_revision'] != (carried_from if carried_from is not None else base['input_revision'])):
            raise UnsafeResume("Registered node identity differs from its frozen analysis scope")
        if (registration.get('context_binding') or {}).get('wire') == NODE_POSTORDER:
            result = persisted_node_adoption(store, registration, content, workset["planning_sha256"], item_id,
                                             carried_from=carried_from)
            if result is None:
                return dict(state="AWAITING_ACCEPTANCE", **identity_fields)
            if result[0]["status"] == "OPEN":
                blocked.append(node.id)
                if local_gaps and not continuation:
                    owner = _gap_owner(store, workset, dict(item_id=item_id, input=content,
                        base_packet_sha256=base['packet_sha256']), identity, result[1])
                    if owner is not None:
                        raise NodeGapPending(owner)
            else:
                accepted[node.id] = result
            # If interrupted after publishing the last root, recover this exact
            # work to resume the separate company-commit gate.
            if not company_roots and node.id == tree.root_id and item_id == workset['trees'][-1]['answer_item_id'] and node.id in accepted:
                return dict(state="AWAITING_ACCEPTANCE", **identity_fields)
            continue
        commit = store.analysis_result("analysis-" + identity["packet_sha256"][:32])
        if commit is None:
            return dict(state="AWAITING_ACCEPTANCE", **identity_fields)
        envelope = commit.get("accepted_analysis") or {}
        if envelope.get("identity") != identity or "context_acceptance" not in envelope:
            raise UnsafeResume("Node result is not an adoption for this registered identity")
        proof = envelope["context_acceptance"].get("planning_leaf_adoption")
        if not proof or (proof["planning_sha256"], proof["company_id"]) != (workset["planning_sha256"], base["company_id"]):
            raise UnsafeResume("Node adoption belongs to another plan or company")
        summary = adopted_node_summary(node, item_id, content, proof, envelope["response"])
        if summary["status"] == "OPEN":
            blocked.append(node.id)
        else:
            stamp = stable_sha256([identity, envelope["raw_response_sha256"], summary])
            accepted[node.id] = (summary, stamp)
    if tree.root_id in accepted:
        summary, digest = accepted[tree.root_id]
        result = dict(state="COMPLETE", result=summary)
        if company_roots:
            result['root_proof'] = dict(item_id=item_id, validation_sha256=digest, summary=summary)
            if work in registered:
                result['root_proof'].update(work_item_id=work, input_revision=identity['input_revision'])
            else:
                result['root_proof']['material_limit'] = workset['node_limit_reasons'][tree.root_id]
        return result
    return dict(state="BLOCKED", open_node_ids=blocked)


def collect_facts(focus):
    """A pure listing has no new claim. All references come from immediate children."""
    import re
    from finresearch.workflow.analysis.context_company_roots import PROGRAM_ROOTS
    scope = focus['input']
    combine = scope.get('combine', {})
    if (not scope.get('children') or combine.get('direct_route_mode')
            or focus.get('company_decision') and focus.get('company_rollup') != PROGRAM_ROOTS):
        return None
    check = combine.get('check', '')
    if not (combine.get('aggregation') == 'COLLECT_FACTS'
            or re.fullmatch(r'(?:分别|逐项|依次)(?:汇总|列出|罗列)(?:核验|核实|查证|各项|各子问题的)?(?:结果|结论|数据)[。]?', check)):
        return None
    if re.search(r'比较|对比|差异|高低|取舍|趋势|原因|是否|判断|解释|权衡|矛盾|优于|孰|归因|影响|哪[家个]', scope['question'] + check):
        return None
    children = scope['children']
    if any(c['status'] not in {'ANSWERED', 'LIMITED'} for c in children):
        return None
    refs = {stable_sha256(r): r for c in children for r in c['evidence_refs']}
    limited = any(c['status'] == 'LIMITED' for c in children) or not refs
    return dict(node_id=scope['node_id'], status='LIMITED' if limited else 'ANSWERED',
                conclusion=' '.join(dict.fromkeys(c['conclusion'] for c in children)),
                limitation='部分子问题缺少可核实的依据，仅列出已确认的部分。' if limited else '',
                evidence_refs=[refs[k] for k in sorted(refs)])


def collection_response(focus):
    from finresearch.storage.research_store_v2 import encoded
    result = collect_facts(focus)
    if not result:
        raise UnsafeResume('The stored parent cannot be reduced from its accepted children')
    return {'producer': 'COLLECT_FACTS', 'raw_text': encoded(result)}
