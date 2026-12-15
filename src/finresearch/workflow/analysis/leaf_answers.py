"""Contract and acceptance of per-leaf conclusions in a single company reply."""
from finresearch.contracts.leaf_analysis import LeafAnswer
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import SourceLocator
from finresearch.workflow.evidence.context_evidence import records_by_ref, ref_key


def _mapped_row_range(packet, record, proof):
    """Narrow the already verified numeric ancestry to the registered table row."""
    from finresearch.workflow.analysis.context_attribution import numeric_source_slices

    row = proof["row"]
    for source in numeric_source_slices(packet, record):
        origin = source.origin
        if (origin.document_id, origin.document_sha256, origin.snapshot_id, origin.pdf_page) != (
                row["document_id"], row["document_sha256"], row["snapshot_id"], row["pdf_page"]):
            continue
        lines = source.text.splitlines(keepends=True)
        first = row["line_start"] - source.line_start
        last = row["line_end"] - source.line_start
        if not 0 <= first <= last < len(lines):
            continue
        if "".join(lines[first:last + 1]).rstrip("\r\n") == row["text"]:
            start = origin.start + sum(map(len, lines[:first]))
            return origin.model_copy(update={"start": start, "end": start + len(row["text"])})
    raise ValueError("已核指标的原表行与当前观察来源不一致")


def project_single_observation(response, context, requirements, leaves):
    """Attach exactly one registered cell to a source-limited parent; retain its evaluation."""
    from finresearch.contracts.quality_v1 import AnalysisResponseQuality

    if len(response.answer_item_evaluations) != 1 or len(leaves["leaves"]) != 1 or len(leaves["roots"]) != 1:
        return None
    evaluation = response.answer_item_evaluations[0]
    leaf_id, leaf = next(iter(leaves["leaves"].items()))
    root = leaves["roots"].get(leaf_id)
    answer = leaf["answer"]
    local = [r for r in leaf["evidence"] if r["delivery_state"] != "OTHER_COMPANY"]
    used = [r for r in local if r["used_refs"]]
    partial = (answer["status"] == "LIMITED" and bool(answer["limitation"])
               and any(r["mandatory"] and r["delivery_state"] == "MISSING" for r in local))
    parents = requirements.compiled.parent_resolutions
    if len(parents) != 1 or not partial and parents[0].selected_template != "SINGLE_VALUE":
        return None
    if (not root or root["answer_item_id"] != evaluation.item_id
            or not (partial or answer["status"] == "ANSWERED" and root["required_evidence_state"] == "USED")
            or evaluation.status != "LIMITED"
            or evaluation.finding_refs or evaluation.gap_refs or response.proposal.needs
            or response.proposal.mutations or response.proposal.stop_reason != "NO_ACTIONABLE_GAP"
            or any(q.reason_code not in {"SOURCE_BOUNDARY", "MISSING_EVIDENCE"} for q in evaluation.limitation_requirements)):
        return None
    if len(used) != 1 or any(not r["used_refs"] and r["delivery_state"] != "MISSING" for r in local):
        return None
    evidence, = used
    if not evidence["mandatory"] or evidence["delivery_state"] != "DELIVERED" or len(evidence["used_refs"]) != 1:
        return None
    ref = evidence["used_refs"][0]
    if ref["kind"] != "OBSERVATION":
        return None
    packet = context["canonical_packet"]
    item = evaluation.item_id
    matches = [m for m in packet["material_results"] if m["status"] == "FOUND" and m["refs"] == [ref]
               and m["actual_need"]["local_id"] == evidence["evidence_id"]
               and m["actual_need"]["answer_item_ids"] == [item]]
    if len(matches) != 1 or (proof := matches[0].get("source_verification") or {}).get("kind") not in {
            "MAPPED_METRIC", "STATEMENT_FIELD"}:
        return None
    record = next(r for r in packet["records"] if r["ref"] == ref)
    if any(r.model_dump(mode="json") not in [ref, *record["payload"]["dependencies"]]
           for q in evaluation.limitation_requirements for r in q.refs):
        return None
    mutation, boundary = observation_finding(context, evaluation.company_id, item, leaf_id, evidence["evidence_id"],
                                             ref, matches[0], [answer["limitation"]] if answer["limitation"] else [])
    finding = boundary.finding_ref.model_dump(mode="json")
    statement, = boundary.known_facts
    ceiling = boundary.assertion_ceiling
    data = response.model_dump(mode="json")
    data["proposal"]["mutations"].append(mutation)
    parent = data["answer_item_evaluations"][0]
    # The leaf and its parent can describe the same gap in different words.
    # Carry the original, validated limitation along with its own observation.
    if partial and not any(q["detail"] == answer["limitation"] for q in parent["limitation_requirements"]):
        parent["limitation_requirements"].append(dict(
            reason_code="MISSING_EVIDENCE", detail=answer["limitation"], refs=[ref]))
    parent.update(finding_refs=[finding], basis_refs=[ref], finding_reviews=[{"finding_ref": finding,
        "basis_refs": [ref], "observation": statement, "contribution": "DESCRIBE",
        "effect": "程序仅交接已核验的原表单值。", "boundary": ceiling}])
    return AnalysisResponseQuality.model_validate(data), boundary


def observation_finding(context, company, item, leaf_id, evidence_id, ref, result, unknowns):
    """Recheck the registered observation and original field before creating a numeric finding."""
    from finresearch.contracts.context_analysis import ObservationFindingBoundary
    from finresearch.workflow.analysis.context_attribution import numeric_source_attribution
    packet = context["canonical_packet"]
    proof = result["source_verification"]
    record = next(r for r in packet["records"] if r["ref"] == ref)
    obs = record["payload"]["observation"]
    need = result["actual_need"]
    if proof["kind"] == "STATEMENT_FIELD":
        source_ref, = record["payload"]["dependencies"]
        source = next(r for r in packet["records"] if r["ref"] == source_ref)
        field = source["payload"]["statement"]
        if (source["lifecycle"] != "CURRENT" or source["validation"] == "REJECTED"
                or field != {k: v for k, v in proof.items() if k not in {"kind", "source_sha256"}}
                or len(obs["evidence_refs"]) != 1 or obs["evidence_refs"][0]["evidence_id"] != source_ref["record_id"]
                or obs["evidence_refs"][0]["json_pointer"] != field["json_pointer"]
                or obs["document_sha256"] != field["response_sha256"]
                or obs["standard_value"] != field["value"] or obs["standard_unit"] != field["unit"]
                or obs["document_published_on"] != field["version_date"]
                or any(obs[k] != field[k] for k in ("period_start", "period_end", "statement_scope"))):
            raise ValueError("单值观察与已核报表字段不一致")
        location = field
        origin = {"statement_ref": source_ref}
        statement = f'{obs["fiscal_year"]}年度{obs["evidence_refs"][0]["source_label"]}取该年度的登记金额。'
    else:
        location = proof["location"]
        if ((obs["observation_id"], obs["standard_value"], obs["standard_unit"]) !=
                (proof["observation_id"], proof["value"], proof["unit"])
                or obs["document_id"] != location["document_id"]
                or obs["document_sha256"] != proof["row"]["document_sha256"]):
            raise ValueError("单值观察与登记原表不一致")
        origin = {"row_range": _mapped_row_range(packet, record, proof)}
        statement = f'{obs["fiscal_year"]}年度{location["table"]}“{location["row_prefix"]}”取该年度列的登记金额。'
    if (record["lifecycle"] != "CURRENT" or record["validation"] == "REJECTED"
            or obs["review_status"] not in {"SOURCE_CHECKED", "HUMAN_VERIFIED"} or obs["value_status"] != "OBSERVED"
            or obs["currency"] != "CNY" or obs["standard_unit"] != "CNY_YUAN" or obs["statement_scope"] != "CONSOLIDATED"
            or any(obs[k] != need[k] or obs[k] != location[k] for k in ("company_id", "metric_id", "fiscal_year"))
            or obs["company_id"] != company or obs["observation_id"] != ref["record_id"]
            or obs["document_published_on"] > packet["spec"]["scope"]["as_of"]):
        raise ValueError("单值观察与已核文档、年度、指标或来源版本不一致")
    finding = {"record_id": "leaf-observation-" + stable_sha256([leaf_id, item, ref])[:24],
               "version": 1, "kind": "PHENOMENON"}
    ceiling = next(r["assertion_ceiling"] for r in context["registry"]["requirements"]
                   if (r["company_id"], r["item_id"]) == (company, item))
    boundary = ObservationFindingBoundary(company_id=company, item_id=item, finding_ref=finding,
        observation_ref=ref, leaf_id=leaf_id, evidence_id=evidence_id, known_facts=[statement],
        unknowns=list(unknowns), assertion_ceiling=ceiling,
        number_source=numeric_source_attribution(packet, record), **origin)
    mutation = {"operation": "CREATE", "local_id": finding["record_id"],
        "reason": "程序按已采纳的叶节点登记原表观察。",
        "payload": {"kind": "PHENOMENON", "phenomenon_type": "NUMERIC", "company_id": company,
                    "fiscal_year": obs["fiscal_year"], "statement": statement, "relevance": ceiling,
                    "limitations": list(boundary.unknowns), "dependencies": [ref]}}
    return mutation, boundary


def require_leaf_schema(schema):
    field = "items" if "items" in schema["properties"] else "answer_item_evaluations"
    item_type = schema["properties"][field]["items"]["$ref"].rsplit("/", 1)[-1]
    item = schema["$defs"][item_type]
    item["properties"]["leaf_answers"] = {"type": "array", "items": LeafAnswer.model_json_schema()}
    item["required"].append("leaf_answers")
    schema["x-planning-leaf-answers"] = 1


def read_leaf_answers(data, workset, *, choices, scoped_items=None):
    items = data.get("items" if choices else "answer_item_evaluations", ()) if isinstance(data, dict) else ()
    if not workset:
        if isinstance(items, list) and any(isinstance(i, dict) and "leaf_answers" in i for i in items):
            raise ValueError("普通问项不能提交问题树叶节点")
        return None
    expected = {tree["answer_item_id"]: {node["id"] for node in tree["nodes"] if node["kind"] == "LEAF"}
                for tree in workset["trees"] if scoped_items is None or tree["answer_item_id"] in scoped_items}
    if not isinstance(items, list):
        raise ValueError("问题树分析回复须包含逐问项的叶节点数组")
    retained = workset.get("retained_answers", {})
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("leaf_answers"), list):
            raise ValueError("每个问项须提供叶节点答案数组")
        owner = item.get("item_id")
        rows = [LeafAnswer.model_validate(row) for row in item["leaf_answers"]]
        by_leaf = {row.leaf_id: row.model_dump(mode="json") for row in rows}
        if owner not in expected or owner in result or len(by_leaf) != len(rows):
            raise ValueError("叶节点重复或问项与原规划不符")
        for leaf in expected[owner] & retained.keys():
            if leaf in by_leaf and by_leaf[leaf] != retained[leaf]:
                raise ValueError("补查不能覆写保留的独立叶节点")
            by_leaf[leaf] = retained[leaf]
        if set(by_leaf) != expected[owner]:
            raise ValueError("叶节点缺失、重复或属于其他问项")
        result[owner] = by_leaf
        if not choices:
            # This extension is accepted separately from the strict parent wire.
            del item["leaf_answers"]
    if set(result) != set(expected):
        raise ValueError("逐叶回复缺少所属问项")
    return result


def _calculation_input_uses(evidence, material, declared, records):
    """Index exact observation versions reached from this leaf's adopted calculations."""
    from finresearch.workflow.analysis.context_fulfillment import accepted_closure

    uses = {}
    for row in evidence:
        key = row["evidence_id"]
        entry = material[key]
        if key not in declared or entry["kind"] != "CALCULATION" or entry["state"] != "DELIVERED":
            continue
        for ref in row["used_refs"]:
            if ref["kind"] != "CALCULATION" or ref not in entry["refs"]:
                continue
            reached = accepted_closure((ref,), records)
            numbers = [r for r in reached.values() if r["ref"]["kind"] in {"CALCULATION", "OBSERVATION"}]
            if any(r["validation"] != "MECHANICALLY_VALIDATED" or
                   (r["ref"]["kind"] == "CALCULATION" and r["payload"]["calculation"]["status"] != "VALID")
                   for r in numbers):
                continue
            for record in numbers:
                observation = record["ref"]
                if observation["kind"] == "OBSERVATION":
                    uses.setdefault(ref_key(observation), []).append({
                        "observation_ref": observation, "calculation_evidence_id": key, "calculation_ref": ref})
    return uses


def bind_leaf_answers(proof, workset, answers, packet):
    from finresearch.workflow.analysis.analysis_validation import is_qualitative_judgment, metadata_spacing, screen_source_labels

    records = records_by_ref(packet)
    company = workset["company_id"]
    for tree in workset["trees"]:
        item = tree["answer_item_id"]
        root = proof["roots"][tree["root_id"]]
        pending = []
        for node in tree["nodes"]:
            if node["kind"] != "LEAF":
                continue
            leaf = node["id"]
            answer = answers[item][leaf]
            result = proof["leaves"][leaf]
            declared = set(answer["evidence_ids"])
            material = {row["evidence_id"]: row for row in workset["leaf_evidence"][leaf]}
            if declared - material.keys():
                raise ValueError(f"{leaf} 引用了其他叶节点的证据")
            inputs = _calculation_input_uses(result["evidence"], material, declared, records)
            for row in result["evidence"]:
                key = row["evidence_id"]
                entry = material[key]
                inferred = []
                if key not in declared and entry["kind"] == "METRIC" and entry["state"] == "DELIVERED":
                    inferred = [ref for ref in row["used_refs"] if ref in entry["refs"] and ref_key(ref) in inputs]
                if key not in declared and not inferred:
                    row["used_refs"] = []
                    row.pop("values", None)
                    row.pop("source_ranges", None)
                    continue
                if entry["state"] != "DELIVERED":
                    raise ValueError(f"{leaf} 引用的 {key} 尚未交付")
                if entry["kind"] == "METRIC":
                    # Direct single-value questions can use the verified observation
                    # without constructing an unrelated derived calculation.
                    row["used_refs"] = inferred or [r for r in entry["refs"] if r["kind"] == "OBSERVATION"]
                    if inferred:
                        row["calculation_input_uses"] = [use for ref in inferred for use in inputs[ref_key(ref)]]
                    row["values"] = [{k: records[ref_key(r)]["payload"]["observation"][k]
                                      for k in ("metric_id", "fiscal_year", "standard_value", "standard_unit")}
                                     for r in row["used_refs"]]
                elif entry["kind"] == "CALCULATION":
                    row["values"] = [{k: records[ref_key(r)]["payload"]["calculation"][k]
                                      for k in ("comparison_period", "value", "output_unit")}
                                     for r in row["used_refs"]]
                if not row["used_refs"]:
                    raise ValueError(f"{leaf} 的 {key} 没有通过本问的原文、计算或金额采用核验")
            texts = [metadata_spacing(answer[field]) for field in ("conclusion", "limitation")]
            if any("页" in text for text in texts):
                locations = {k: [SourceLocator.model_validate(loc) for loc in r["payload"]["locators"]]
                             for k, r in records.items()
                             if r["ref"]["kind"] == "EVIDENCE" and r["payload"]["company_id"] == company
                             and r["lifecycle"] == "CURRENT" and r["validation"] == "MECHANICALLY_VALIDATED"}
                from finresearch.workflow.analysis.context_fulfillment import accepted_closure
                used = [ref for row in result["evidence"] if row["evidence_id"] in declared
                        for ref in row["used_refs"]]
                adopted = [loc for key in accepted_closure(used, records) for loc in locations.get(key, ())]
                known = [loc for collection in locations.values() for loc in collection]
                texts = [screen_source_labels(text, adopted, known) for text in texts]
            if not all(is_qualitative_judgment(text, company, packet["spec"]["scope"]["fiscal_years"])
                       for text in texts):
                raise ValueError(f"{leaf} 的数值必须来自核验字段，不能在定性结论或限制中另写")
            missing = any(row["mandatory"] and material[row["evidence_id"]]["state"] != "OTHER_COMPANY"
                          and not row["used_refs"] for row in result["evidence"])
            if missing:
                pending.append(leaf)
            if answer["status"] == "ANSWERED" and missing:
                raise ValueError(f"{leaf} 完整回答缺少必需证据")
            if root["model_answer_status"] == "ANSWERED" and answer["status"] != "ANSWERED":
                raise ValueError(f"{leaf} 仍受限，父问不能标记完整")
            result.update(question=node["question"], answer=answer,
                          evidence_sha256=stable_sha256(workset["leaf_evidence"][leaf]))
        root["pending_required_leaf_ids"] = pending
        root["required_evidence_state"] = "PENDING" if pending else "USED"
