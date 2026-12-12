"""A model's answer to one frozen question-tree leaf."""
from typing import Annotated, Literal

from pydantic import StringConstraints, model_validator

from .quality_v1 import MaterialNeedQuality
from .research_v2 import Identifier, V2Model, VersionRef


NODE_POSTORDER = "NODE_POSTORDER_1"
LOCAL_REFINEMENT = "node-local-refinement-1"
TABLE_VALUES_ONLY = 'TABLE_VALUES_ONLY_TEXT_NOT_ADOPTED'
UNVERIFIED_NODE_QUANTITY = '本问分析文字中的数字尚未逐项核对，定量结论以已绑定的原表数值和公式为准。'
LOCAL_READ_SCHEMAS = {"node-local-gap-1", LOCAL_REFINEMENT}


class LeafAnswer(V2Model):
    leaf_id: Identifier
    status: Literal["ANSWERED", "LIMITED", "OPEN"]
    conclusion: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    evidence_ids: tuple[Identifier, ...]
    limitation: Annotated[str, StringConstraints(strip_whitespace=True)]

    @model_validator(mode="after")
    def check_claim(self):
        if len(self.evidence_ids) != len(set(self.evidence_ids)):
            raise ValueError("叶节点证据编号重复")
        if self.status == "ANSWERED" and not self.evidence_ids:
            raise ValueError("完整叶节点回答须引用证据")
        if self.status != "ANSWERED" and not self.limitation:
            raise ValueError("受限或未解决的叶节点须说明限制")
        return self


class GapLeafAnswer(LeafAnswer):
    material_need: MaterialNeedQuality | None = None


class RefinementQuestions(V2Model):
    """One question for the authorized read, one for the already adopted basis."""
    read_question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=300)]
    basis_question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=300)]


class RefiningLeafAnswer(GapLeafAnswer):
    refinement: RefinementQuestions | None = None

    @model_validator(mode="after")
    def requires_open_need(self):
        if self.refinement is not None and (
                self.status != "OPEN" or self.material_need is None
                or self.refinement.read_question == self.refinement.basis_question):
            raise ValueError("A local split needs an OPEN material need and two distinct questions")
        return self


def leaf_answer_type(schema):
    if schema == LOCAL_REFINEMENT:
        return RefiningLeafAnswer
    return GapLeafAnswer if schema in LOCAL_READ_SCHEMAS else LeafAnswer


class BranchAnswer(V2Model):
    node_id: Identifier
    status: Literal["ANSWERED", "LIMITED", "OPEN"]
    conclusion: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    limitation: Annotated[str, StringConstraints(strip_whitespace=True)]
    evidence_refs: tuple[VersionRef, ...]

    @model_validator(mode="after")
    def check_claim(self):
        if len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ValueError("Repeated branch evidence reference")
        if self.status == "ANSWERED" and not self.evidence_refs or self.status != "ANSWERED" and not self.limitation:
            raise ValueError("Branch answer must retain its basis or limitation")
        return self


def node_answer_schema(scope, *, local_gap=False, schema_version=None):
    if "children" in scope:
        schema = BranchAnswer.model_json_schema()
        schema["properties"]["node_id"]["const"] = scope["node_id"]
        basis = []
        for child in scope["children"]:
            for ref in child["evidence_refs"]:
                if ref not in basis:
                    basis.append(ref)
        field = schema["properties"]["evidence_refs"]
        if any(child["status"] != "ANSWERED" for child in scope["children"]):
            schema["properties"]["status"]["enum"] = ["LIMITED", "OPEN"]
    else:
        schema = leaf_answer_type(schema_version or ('node-local-gap-1' if local_gap else None)).model_json_schema()
        schema["properties"]["leaf_id"]["const"] = scope["node_id"]
        field = schema["properties"]["evidence_ids"]
        basis = [row["evidence_id"] for row in scope["evidence"] if row["state"] == "DELIVERED"]
    if basis:
        field["items"]["enum"] = basis
    else:
        field["maxItems"] = 0
    schema["x-node-ingress"] = NODE_POSTORDER
    return schema
