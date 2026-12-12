"""Opt-in, lossless sharing of repeated JSON containers and author text.

Only equal structures share a value. Text, numbers, order, identities and
authority labels survive exact round-trip. This is not semantic summarization.
"""
from collections import Counter
import copy
import json

from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded

FORMAT = 'ROLE_CONTEXT_SHARED_1'
REF = '$role_context_ref'
INSTRUCTION = ('\n输入可用ROLE_CONTEXT_SHARED_1：root是完整角色输入，shared是共享值目录；'
    '形如{"$role_context_ref":整数}的对象表示该索引的完整值，按原位置使用。'
    '共享只是相同JSON结构的引用，不改变原文、顺序、来源权限、反证或义务；输出仍严格遵循原schema。')


def pack_user(value, *, share_text=False):
    """Return a self-contained view; shared entries contain no further refs."""
    counts = Counter()

    def scan(node):
        if isinstance(node, (dict, list)):
            if isinstance(node, dict) and REF in node:
                raise ValueError('Reserved role context reference in canonical input')
            key = encoded(node)
            counts[key] += 1
            for child in node.values() if isinstance(node, dict) else node:
                scan(child)
        elif share_text and isinstance(node, str):
            counts[encoded(node)] += 1
    scan(value)
    pool, indexes = [], {}

    def factor(node):
        container = isinstance(node, (dict, list))
        if not container and not (share_text and isinstance(node, str)):
            return node
        key = encoded(node)
        n = counts[key]
        # No arbitrary size threshold: sharing must pay for its own JSON bytes.
        marker_size = len(encoded({REF: len(pool)}).encode('utf-8'))
        size = len(key.encode('utf-8'))
        if n > 1 and (n - 1) * size > n * marker_size + 1:
            if key not in indexes:
                indexes[key] = len(pool)
                pool.append(copy.deepcopy(node))
            return {REF: indexes[key]}
        if not container:
            return node
        return ({k: factor(v) for k, v in node.items()} if isinstance(node, dict)
                else [factor(v) for v in node])
    body = factor(value)
    usages = Counter()

    def refs(node):
        if isinstance(node, dict):
            if set(node) == {REF}:
                usages[node[REF]] += 1
            else:
                for child in node.values():
                    refs(child)
        elif isinstance(node, list):
            for child in node:
                refs(child)
    refs(body)
    # A repeated parent can hide its children. Do not keep now-single-use values.
    kept = [i for i, raw in enumerate(pool) if usages[i] > 1 and
        (usages[i] - 1) * len(encoded(raw).encode('utf-8')) >
        usages[i] * len(encoded({REF: i}).encode('utf-8')) + 1]
    mapping = {old: new for new, old in enumerate(kept)}

    def prune(node):
        if isinstance(node, dict):
            if set(node) == {REF}:
                index = node[REF]
                return {REF: mapping[index]} if index in mapping else copy.deepcopy(pool[index])
            return {k: prune(v) for k, v in node.items()}
        return [prune(v) for v in node] if isinstance(node, list) else node
    return {'wire_contract': FORMAT, 'root': prune(body), 'shared': [pool[i] for i in kept],
            'canonical_sha256': stable_sha256(value)}


def unpack_user(view):
    if not isinstance(view, dict) or view.get('wire_contract') != FORMAT:
        return copy.deepcopy(view)
    if set(view) != {'wire_contract', 'root', 'shared', 'canonical_sha256'} or not isinstance(view['shared'], list):
        raise ValueError('Invalid role context wrapper')

    def original(node):
        if isinstance(node, dict):
            if REF in node:
                raise ValueError('Nested/cyclic role context references are forbidden')
            for child in node.values():
                original(child)
        elif isinstance(node, list):
            for child in node:
                original(child)
    for node in view['shared']:
        original(node)

    def restore(node):
        if isinstance(node, dict):
            if REF in node:
                index = node[REF]
                if (set(node) != {REF} or type(index) is not int or
                        not 0 <= index < len(view['shared'])):
                    raise ValueError('Invalid role context reference')
                return copy.deepcopy(view['shared'][index])
            return {k: restore(v) for k, v in node.items()}
        return [restore(v) for v in node] if isinstance(node, list) else node
    value = restore(view['root'])
    if stable_sha256(value) != view['canonical_sha256']:
        raise ValueError('Role context content digest mismatch')
    return value


def compact_messages(messages, message_format, *, share_text=False):
    """Keep inline input if full wrappers and instructions erase the saving."""
    if message_format is None:
        return messages
    if message_format != FORMAT:
        raise ValueError('Unknown role message format')
    result = copy.deepcopy(list(messages))
    if len(result) != 2 or [m['role'] for m in result] != ['system', 'user']:
        raise ValueError('Role context requires one system and one user message')
    value = unpack_user(json.loads(result[1]['content']))
    packed = pack_user(value, share_text=share_text)
    if unpack_user(packed) != value:
        raise ValueError('Role context sharing failed exact reconstruction')
    system = result[0]['content'].replace(INSTRUCTION, '')
    separators = ('\n输出schema：', '\n严格JSON schema：')
    separator = next((s for s in separators if s in system), None)
    if separator is None:
        raise ValueError('Response schema must remain explicit in the system message')
    prefix, suffix = system.rsplit(separator, 1)
    result[0]['content'] = prefix + INSTRUCTION + separator + suffix
    result[1]['content'] = encoded(packed)
    return result if len(encoded(result).encode('utf-8')) < len(encoded(messages).encode('utf-8')) else messages
