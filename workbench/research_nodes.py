"""Allowlisted node board data from workbench-owned, durable research records."""
import json
import re
import sqlite3
from contextlib import closing
from hashlib import sha256

from finresearch.contracts.leaf_analysis import NODE_POSTORDER
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.sqlite_uri import readonly_uri
from finresearch.workflow.orchestration.planning_tree import effective_question_tree, local_refinement

from .archive import within


def _object(path, folder):
    if not within(folder, path):
        return None
    try:
        blob = path.read_bytes()
        body = json.loads(blob)
    except (OSError, ValueError):
        return None
    return (blob, body) if isinstance(body, dict) else None


def _references(refs):
    return [{'kind': row['kind'], 'recordId': row['record_id'], 'version': row['version']} for row in refs]


def _locations(rows):
    return [{'documentId': row['document_id'], 'page': row['pdf_page'],
             'firstLine': row['start'][0], 'lastLine': row['end'][0]} for row in rows]


def _bound_packet(research, identity, registrations, planning_sha, trees, companies):
    company = identity.get('company_id')
    digest = identity.get('packet_sha256', '')
    if (identity.get('role') != 'ANALYSIS' or not any(company in values for values in companies.values())
            or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest)):
        return None
    reg = registrations.get(identity.get('work_item_id'))
    if (not reg or reg.get('identity') != identity or reg.get('relative_path') != 'packets/' + digest + '.json'
            or (reg.get('context_binding') or {}).get('wire') != NODE_POSTORDER):
        return None
    folder = research / 'packets'
    raw = _object(folder / (digest + '.json'), folder)
    if not raw or sha256(raw[0]).hexdigest() != digest:
        return None
    packet = raw[1]
    workset = packet.get('planning_leaf_workset') or {}
    focus = workset.get('node_scope') or {}
    expected_trees = [tree for tree in trees if company in companies.get(tree['answer_item_id'], ())]
    if (packet.get('company_id') != company or packet.get('work_item_id') != identity['work_item_id']
            or packet.get('input_revision') != identity.get('input_revision')
            or workset.get('planning_sha256') != planning_sha or workset.get('company_id') != company
            or workset.get('trees') != expected_trees or company not in companies.get(focus.get('item_id'), ())):
        return None
    return packet, reg['context_binding']['artifact_id']


def _node_key(packet):
    focus = packet['planning_leaf_workset']['node_scope']
    return {'companyId': packet['company_id'], 'itemId': focus['item_id'], 'nodeId': focus['input']['node_id']}


def _version(proof_id, record, packet):
    proof = record['node_adoption']
    summary = proof['summary']
    return {**_node_key(packet), 'proofId': proof_id, 'inputRevision': packet['input_revision'],
            'workItem': record['work_item_id'],
            'status': summary['status'], 'conclusion': summary['conclusion'], 'limitations': summary['limitations'],
            'sources': _references(summary['evidence_refs'])}


def _effective(packet, proofs):
    workset = packet['planning_leaf_workset']
    key = _node_key(packet)
    if (change := workset.get('local_refinement')) is not None:
        binding = workset.get('node_read') or {}
        original = proofs.get(binding.get('proof'))
        if (original is None or original[0]['node_adoption']['identity']['company_id'] != key['companyId']
                or local_refinement(original[0], workset['trees']) != change):
            return None
    tree = effective_question_tree(workset, key['itemId'])
    return tree if key['nodeId'] in {node.id for node in tree.nodes} else None


def _supplement(packet, tree, proofs):
    workset = packet['planning_leaf_workset']
    binding = workset.get('node_read')
    if not binding or binding.get('proof') not in proofs:
        return None
    original, original_packet = proofs[binding['proof']]
    owner = _node_key(original_packet)
    key = _node_key(packet)
    if ((key['itemId'], key['companyId']) != (owner['itemId'], owner['companyId'])
            or packet['input_revision'] < original_packet['input_revision']
            or (packet['input_revision'] == original_packet['input_revision'] and not binding.get('no_new_evidence'))):
        return None
    proof = original['node_adoption']
    need = proof['answer'].get('material_need')
    if proof['summary']['status'] != 'OPEN' or not need:
        return None
    change = workset.get('local_refinement')
    source_node = change['read_id'] if change else owner['nodeId']
    if binding['node_id'] != source_node:
        return None
    result = next((row for row in packet['material_results'] if row['action_id'] == binding['action_id']), None)
    routed_need = {**need, 'local_id': 'need-' + stable_sha256(need)[:28]}
    if (not result or result['actual_need'] != routed_need
            or result['status'] not in ('FOUND', 'NO_HIT', 'UNAVAILABLE', 'AMBIGUOUS', 'TRANSIENT_FAILURE')
            or result['status'] != 'FOUND' and not binding.get('no_new_evidence')):
        return None
    evidence = workset['leaf_evidence'][source_node]
    ranges = [region for row in evidence if not binding.get('no_new_evidence') and row.get('read_origins')
              and all(ref in result['refs'] for ref in row['refs']) for region in row['required_ranges']]
    parents = {child: node.id for node in tree.nodes for child in getattr(node, 'child_ids', ())}
    ancestors = []
    current = owner['nodeId']
    while current in parents:
        current = parents[current]
        ancestors.append(current)
    children = []
    if change:
        child_ids = {change['read_id'], change['basis_id']}
        children = [{'nodeId': node.id, 'question': node.question, 'check': node.check}
                    for node in tree.nodes if node.id in child_ids]
    return {**owner, 'actionId': binding['action_id'], 'sourceNodeId': source_node,
            'previousProofId': binding['proof'], 'purpose': need['purpose'], 'reason': need['priority_reason'],
            'status': result['status'], 'noNewEvidence': bool(binding.get('no_new_evidence')),
            'sourceRanges': _locations(ranges), 'sourceCount': len(result['refs']),
            'ancestorIds': ancestors, 'children': children}


def node_board(directory, state, pending):
    """Return available validated versions and their exact bindings, without calling an executor."""
    plan = state.get('planning_tree') or {}
    proposal = plan.get('proposal') or {}
    trees = proposal.get('question_trees') or []
    research = directory / 'research'
    database = research / 'session.sqlite'
    if not trees or not database.is_file() or not within(directory, database):
        return None
    companies = {item['item_id']: set(item['company_ids']) for item in proposal['answer_items']}
    try:
        with closing(sqlite3.connect(readonly_uri(database), uri=True, timeout=1)) as conn:
            conn.execute('PRAGMA query_only=ON')
            rows = conn.execute('SELECT work_id, digest, payload FROM packet_manifest').fetchall()
        registrations = {work: value for work, digest, blob in rows if stable_sha256(value := json.loads(blob)) == digest}
    except (sqlite3.Error, ValueError):
        # The snapshot still serves the saved research stage if the optional node view is unavailable.
        return None
    pending_identity = pending.get('identity') or {}
    waiting_for_node = state['status'] == 'AWAITING_RESPONSE' and pending_identity.get('role') == 'ANALYSIS'
    latest_input = pending_identity.get('input_revision') if waiting_for_node else None
    proofs = {}
    validation = research / 'analysis_validation'
    for path in sorted(validation.glob('*.json')):
        data = _object(path, validation)
        if not data:
            continue
        record = data[1]
        proof = record.get('node_adoption')
        if not proof or record.get('report', {}).get('accepted') is not True or stable_sha256(record) != path.stem:
            continue
        identity = proof.get('identity') or {}
        try:
            bound = _bound_packet(research, identity, registrations, plan['planning_sha256'], trees, companies)
            if not bound:
                continue
            packet, artifact_id = bound
            if latest_input is not None and packet['input_revision'] > latest_input:
                continue
            key = _node_key(packet)
            focus = packet['planning_leaf_workset']['node_scope']
            if (proof['wire'] != NODE_POSTORDER or proof['artifact_id'] != artifact_id
                    or record['packet_sha256'] != identity['packet_sha256']
                    or record['work_item_id'] != identity['work_item_id']
                    or proof['planning_sha256'] != plan['planning_sha256'] or proof['item_id'] != key['itemId']
                    or proof['summary']['node_id'] != key['nodeId'] or proof['input_sha256'] != stable_sha256(focus['input'])
                    or proof['summary']['status'] not in {'ANSWERED', 'LIMITED', 'OPEN'}):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        proofs[path.stem] = record, packet

    active_packet = None
    if waiting_for_node:
        try:
            bound = _bound_packet(research, pending_identity, registrations, plan['planning_sha256'], trees, companies)
            if bound:
                active_packet = bound[0]
        except (KeyError, TypeError, ValueError):
            pass

    versions, supplements, active = [], {}, None
    candidates = [(proof_id, record, packet) for proof_id, (record, packet) in proofs.items()]
    if active_packet is not None:
        candidates.append((None, None, active_packet))
    for proof_id, record, packet in candidates:
        try:
            tree = _effective(packet, proofs)
            if tree is None:
                continue
            if proof_id:
                versions.append(_version(proof_id, record, packet))
            else:
                active = _node_key(packet)
            followup = _supplement(packet, tree, proofs)
            if followup:
                key = followup['companyId'], followup['itemId'], followup['actionId']
                supplements[key] = followup
        except (KeyError, TypeError, ValueError):
            # Missing or inconsistent binding buys no added branch or source.
            continue
    if not (active or versions or supplements):
        return None
    versions.sort(key=lambda row: (row['companyId'], row['itemId'], row['nodeId'], row['inputRevision'], row['proofId']))
    result = {'pending': active, 'versions': versions, 'supplements': list(supplements.values())}
    return {**result, 'revision': stable_sha256(result)}
