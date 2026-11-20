"""Company-scoped current material prerequisites, separate from read history."""
from collections.abc import Iterable
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import CoverageItem, MaterialNeed, MaterialResult, TaskSpecV2, RecordVersion


def owner(record: RecordVersion) -> str | None:
    payload = record.payload
    return getattr(payload.observation if payload.kind == "OBSERVATION" else
                   payload.calculation if payload.kind == "CALCULATION" else payload, "company_id", None)


def build_coverage(spec: TaskSpecV2, acquisitions: dict[str, dict], current: Iterable[RecordVersion],
                   protocol: dict, *, calculation_slots=None) -> tuple[CoverageItem, ...]:
    """Project locked requirements/current refs; never certify semantic sufficiency.

    Inputs are accepted acquisitions and CURRENT task records at this revision.
    Failed optional reads remain in acquisitions, not in blocking prerequisites.
    Exact executable-read successors can satisfy earlier bindings; different
    queries never stand in for one another merely because both returned FOUND.
    """
    from finresearch.contracts.codec import ContractCodec
    codec = ContractCodec(getattr(spec, "contract_revision", "u5_1"))
    if calculation_slots is not None:
        expected = {(c, i.parent_requirement_id) for i in spec.answer_items for c in i.company_ids}
        if set(calculation_slots) != expected:
            raise ValueError('Material calculation requirements must cover the exact company/parent scope')
    current_refs = {r.ref.model_dump_json(): r for r in current if r.lifecycle == "CURRENT"}
    rows = []
    for company in spec.scope.companies:
        for requirement in spec.answer_requirements:
            if codec.quality and not any(i.parent_requirement_id == requirement.requirement_id and company in i.company_ids for i in spec.answer_items):
                continue
            items = [v for v in acquisitions.values() if v["company_id"] == company
                     and v["requirement_id"] == requirement.requirement_id]
            refs, blockers, prerequisite_keys, failed = {}, set(), set(), []
            successful = set()
            for value in items:
                result = codec.material_result.model_validate(value["result"])
                if result.status == "FOUND" and result.refs and all(
                        ref.model_dump_json() in current_refs and owner(current_refs[ref.model_dump_json()]) == company
                        for ref in result.refs):
                    successful.add(value["request_key"])
                    refs.update((ref.model_dump_json(), ref) for ref in result.refs)
            for value in items:
                result = codec.material_result.model_validate(value["result"])
                for binding in value["bindings"]:
                    need = codec.need.model_validate(binding["need"])
                    if need.mandatory and value["request_key"] not in successful:
                        blockers.add(binding["binding_id"])
                        prerequisite_keys.add(stable_sha256([company, requirement.requirement_id, value["request_key"]]))
                        failed.append(result)
            slots = {r.payload.slot for r in current_refs.values() if owner(r) == company
                     and r.payload.kind == "CALCULATION" and r.payload.calculation.status == "VALID"}
            required_slots = (calculation_slots[company, requirement.requirement_id] if calculation_slots is not None
                              else protocol["question_calculation_slots"][requirement.kind])
            for slot in required_slots:
                if slot not in slots:
                    slot_key = stable_sha256([company, requirement.requirement_id,
                        "compiled-slot" if calculation_slots is not None else "protocol-slot", slot])
                    blockers.add("slot-" + slot_key[:32])
                    prerequisite_keys.add(slot_key)
            state = "ACQUIRED_NOT_DELIVERED"
            if blockers:
                state = ("TOOL_FAILURE" if any(x.status in {"TRANSIENT_FAILURE", "REQUIRES_NEW_SNAPSHOT"} for x in failed)
                         else "NO_HIT" if any(x.status == "NO_HIT" for x in failed) else "MISSING")
            elif not refs:
                state = "MISSING"
            rows.append(CoverageItem(company_id=company, requirement_id=requirement.requirement_id,
                state=state, refs=tuple(refs[k] for k in sorted(refs)), blocking_need_ids=tuple(sorted(blockers)),
                blocking_prerequisite_keys=tuple(sorted(prerequisite_keys)),
                reason="本公司当前材料前提；读取历史另存，不认证回答或解释充分性"))
    return tuple(rows)
