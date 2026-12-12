"""Offline-only durable planner/analysis/writer session for UNIFIED_V2.

No paid transport or web route is installed here. Explicit replay adapters
exercise the durable call/receipt/budget boundaries. Paths are trusted application roots, never model
arguments. Business commits are authoritative; checkpoint.json is a pointer.
"""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Callable

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.article_v2 import WriterPacket
from finresearch.contracts.research_v2 import (AnalysisPacket, AnalysisProposal, CallReceiptV2,
                                             PacketIdentity, PlanningPacket, RuntimePolicy)
from finresearch.model.persistent_budget import PersistentBudgetGuard
from finresearch.model.probe_guard import ProbeBudgetExceeded, redact_sensitive
from finresearch.storage.research_store_v2 import CommitConflict, ResearchStoreV2, encoded, EXECUTION_CONTRACT_REVISION
from finresearch.storage.session_store import Cancelled, UnsafeResume, task_lock
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text, validate_input_lock


class UnifiedSession:
    def __init__(self, directory: Path, source_root: Path, runtime: RuntimePolicy | None = None, *, contract_revision=None):
        self.directory = io_path(directory)
        self.source_root = io_path(source_root)
        self.runtime = runtime or RuntimePolicy()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.store = ResearchStoreV2(self.directory / "session.sqlite", contract_revision=contract_revision)
        self.codec = self.store.codec
        self.lock_path = self.directory / "executor.lock"
        self.research_control = None  # U4 binds before planning; old U1/U3 callers keep their behavior.

    def create(self, spec_or_draft, input_lock):
        with task_lock(self.lock_path):
            validate_input_lock(self.source_root, input_lock)
            return self.store.create_task(spec_or_draft, input_lock, stable_sha256(self.runtime.model_dump(mode="json")))

    def _check_inputs(self, *, allow_planning=False):
        task = self.store.task()
        if task["manifest"].get("execution_contract_revision") != self.codec.revision:
            raise UnsafeResume("旧执行合同仅可读取；恢复须使用原冻结环境，禁止原地升级")
        self.codec.require_known()
        self.codec.require_stage('TASK_CREATE', live=self.runtime.live_enabled)
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self)
        if task["manifest"]["runtime_sha256"] != stable_sha256(self.runtime.model_dump(mode="json")):
            raise UnsafeResume("任务runtime已变化，禁止跨版本恢复")
        validate_input_lock(self.source_root, task["manifest"]["input_lock"])
        self.store.check_cancelled()
        if task["status"] in {"BLOCKED", "FAILED", "CANCELLED", "COMPLETED", "PARTIAL"} or task["status"] == "WAITING_INPUT" and not allow_planning:
            raise UnsafeResume("当前生命周期不允许执行")

    def register_packet(self, packet: AnalysisPacket | PlanningPacket | WriterPacket, *, prompt_sha256, schema_sha256,
                        model_config_sha256, interpretation_sha256, context_binding=None):
        """Persist actual typed content before registration, no context assembly."""
        self.codec.require_stage('REGISTER_RESEARCH_PACKET', live=self.runtime.live_enabled)
        if isinstance(packet, PlanningPacket):
            packet = PlanningPacket.model_validate(packet)
            role = "PLANNER"
            identity_fields = {"company_id": None, "spec_sha256": None,
                               "draft_sha256": stable_sha256(packet.draft.model_dump(mode="json")), "goal_version": packet.draft.goal_version}
        elif isinstance(packet, self.codec.writer_packet):
            packet = self.codec.writer_packet.model_validate(packet)
            role = "WRITER"
            identity_fields = {"company_id": None, "spec_sha256": packet.spec.digest, "goal_version": packet.spec.goal_version}
        else:
            packet = self.codec.packet.model_validate(packet)
            role = "ANALYSIS"
            identity_fields = {"company_id": packet.company_id, "spec_sha256": packet.spec.digest, "goal_version": packet.spec.goal_version}
        content = encoded(packet.model_dump(mode="json"))
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        identity = PacketIdentity(work_item_id=packet.work_item_id, role=role, **identity_fields,
            input_revision=packet.input_revision, packet_sha256=digest,
            prompt_sha256=prompt_sha256, schema_sha256=schema_sha256, model_config_sha256=model_config_sha256,
            interpretation_sha256=interpretation_sha256)
        from finresearch.workflow.writing.context_writer_repair_ingress import WIRE as WRITER_REPAIR_WIRE
        writer_delta = context_binding is not None and context_binding.get('wire') == WRITER_REPAIR_WIRE
        if context_binding is not None and (self.runtime.live_enabled or role != ('WRITER' if writer_delta else 'ANALYSIS') or not self.codec.quality):
            raise ValueError('C4上下文登记仅允许显式离线质量分析')
        with task_lock(self.lock_path):
            self._check_inputs(allow_planning=role == "PLANNER")
            if context_binding is not None:
                if identity.work_item_id in self.store.work_ids():
                    existing = self.store.packet(identity.work_item_id)
                    if (existing.get('context_binding') != context_binding
                            or existing['identity'] != identity.model_dump(mode='json')):
                        raise CommitConflict('C4必须使用新工作项或原C4相同身份，不能覆盖旧协议登记')
                if not writer_delta:
                    from finresearch.workflow.analysis.context_analysis import context_index
                    atomic_artifact(self.directory / 'analysis_context' / f'{digest}.json',
                        encoded(context_index(context_binding['artifact_id'], wire=context_binding['wire'])))
            atomic_artifact(self.directory / "packets" / f"{digest}.json", content)
            self.store.register_packet(identity, relative_path=f"packets/{digest}.json", payload_digest=digest,
                                       context_binding=context_binding)
        return identity

    def _packet(self, work_id):
        if self.store.task()["manifest"].get("execution_contract_revision") != self.codec.revision:
            raise UnsafeResume("旧资料包仅支持原始内容读取，不按新合同补默认字段")
        self.codec.require_stage('RESEARCH_PACKET', live=self.runtime.live_enabled)
        identity, raw = self.read_packet_artifact(work_id)
        packet_class = PlanningPacket if identity.role == "PLANNER" else self.codec.writer_packet if identity.role == "WRITER" else self.codec.packet
        packet = packet_class.model_validate(raw)
        actual = stable_sha256(packet.draft.model_dump(mode="json")) if identity.role == "PLANNER" else packet.spec.digest
        expected = identity.draft_sha256 if identity.role == "PLANNER" else identity.spec_sha256
        if actual != expected or packet.input_revision != identity.input_revision or packet.work_item_id != work_id:
            raise UnsafeResume("资料包与调用身份不一致")
        return identity, packet

    def read_packet_artifact(self, work_id: str) -> tuple[PacketIdentity, dict]:
        """Read original bytes/hash without new-schema normalization or execution.

        Supports historical v2 artifacts; it neither upgrades their identity nor
        approves them under repaired validation rules.
        """
        manifest = self.store.packet(work_id)
        identity = PacketIdentity.model_validate(manifest["identity"])
        path = (self.directory / manifest["relative_path"]).resolve()
        if not path.is_relative_to(self.directory) or not path.is_file():
            raise UnsafeResume("实际资料包缺失或路径越界")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != identity.packet_sha256:
            raise UnsafeResume("实际资料包内容已变化")
        return identity, json.loads(content)

    def call_offline_fixture(self, work_id: str, callback: Callable[[], dict], *,
                             simulation_budget: PersistentBudgetGuard | None = None,
                             estimated_cost: Decimal = Decimal("0"), after_receipt=None, after_journal=None, after_reservation=None):
        """Exercise one persisted simulated response; callback is a trusted test fixture.

        Simulation budgets must declare provider=OFFLINE_FIXTURE. No credentials
        or real provider client are accepted. Unknown effects keep reservations.
        Known receipts reconcile journal and budget without running the fixture.
        """
        if self.runtime.live_enabled:
            raise ValueError('LIVE任务禁止借回放接口调用真实模型')
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self)
        if getattr(self, 'batch_calls', None) is not None:
            return self.batch_calls.call(work_id, callback=callback, simulation_budget=simulation_budget,
                estimated_cost=estimated_cost, after_receipt=after_receipt, after_journal=after_journal,
                after_reservation=after_reservation)
        with task_lock(self.lock_path):
            identity, _ = self._packet(work_id)
            control = self.research_control
            if identity.role == "WRITER" and control is None:
                raise ValueError("作者必须沿用U4全任务预算与停止游标")
            if control is not None:
                if simulation_budget is not None and simulation_budget is not control.budget:
                    raise ValueError("不能替换全任务预算")
                simulation_budget = control.budget
                estimated_cost = control.limits.estimated_cost_per_call
            self._check_inputs(allow_planning=identity.role == "PLANNER")
            if identity.role == "WRITER":
                from finresearch.storage.article_store_v2 import ArticleStoreV2
                author_store = ArticleStoreV2(self)
                if author_store.get('freeze') != identity.model_dump(mode='json'):
                    raise CommitConflict('作者调用尚未绑定唯一冻结身份')
                with self.store.transaction() as conn:
                    author_store.check(conn)
            if identity.input_revision != self.store.revision:
                raise CommitConflict("调用前资料包revision已过期")
            arguments = identity.model_dump(mode="json")
            name = "V2_OFFLINE_FIXTURE"
            if simulation_budget is not None:
                if simulation_budget.config.get("provider") != "OFFLINE_FIXTURE":
                    raise ValueError("U1只接受明确标记的离线模拟预算")
                self.store.bind_budget(simulation_budget.config_sha)
            receipt = self.store.work(work_id)["receipt"]
            if receipt is None and identity.role == "PLANNER" and self.store.task()["manifest"]["spec"] is not None:
                raise CommitConflict("正式范围已冻结，不新执行旧草稿规划")
            if receipt is not None:
                self.store.adopt_receipt(name, arguments, receipt)
                self._settle_known(receipt, simulation_budget)
                return receipt

            def invoke():
                if control is not None:
                    control.check_time()
                if identity.role == "WRITER":
                    with self.store.transaction() as conn:
                        author_store.check(conn)
                        conn.execute("UPDATE stage_status SET article='RUNNING' WHERE id=1")
                reservation = (control.reserve_writer_call(identity.input_revision, estimated_cost) if identity.role == "WRITER"
                               else simulation_budget.reserve_call("offline", estimated_cost) if simulation_budget else None)
                if after_reservation:
                    after_reservation()
                # Receipt first, parsing/business acceptance later in U3.
                raw = callback()
                receipt = {"identity": arguments, "response": redact_sensitive(raw), "reservation": reservation,
                           "actual_cost": str(control.limits.simulated_actual_cost_per_call) if control else "0", "mode": "OFFLINE_FIXTURE"}
                receipt = CallReceiptV2.model_validate(receipt).model_dump(mode="json")
                encoded(receipt)  # Reject non-JSON/nonfinite outputs before saving.
                self.store.record_receipt(work_id, receipt)
                if after_receipt:
                    after_receipt()
                return receipt

            try:
                receipt = self.store.call(name, arguments, invoke, external_model=True, maximum_attempts=1,
                                          after_commit=(lambda _: after_journal()) if after_journal else None)
            except Cancelled:
                # A response arriving after cancellation is retained, never submitted.
                receipt = self.store.work(work_id)["receipt"]
                if receipt is not None:
                    self._settle_known(receipt, simulation_budget)
                raise
            except ProbeBudgetExceeded:
                if identity.role != "WRITER":
                    self.store.set_status("BLOCKED")
                raise
            except Exception as exc:
                if control is not None:
                    from finresearch.workflow.orchestration.research_router import ResearchStop
                    if isinstance(exc, ResearchStop):
                        raise  # Known rejection before send; never label an external effect UNKNOWN.
                if self.store.work(work_id)["receipt"] is None:
                    self.store.block_uncertain(work_id, name, arguments)
                raise
            self._settle_known(receipt, simulation_budget)
            return receipt

    @staticmethod
    def _settle_known(receipt, budget):
        reservation = receipt["reservation"]
        if reservation is None:
            return
        if budget is None:
            raise UnsafeResume("已预留预算的回执必须携原预算恢复")
        # Idempotence under the reused budget DB transaction, including a crash
        # between settlement and the next session write (no distributed commit).
        def settle():
            if reservation["total_calls"] in budget._pending:
                super(PersistentBudgetGuard, budget).settle_call(reservation, Decimal(receipt["actual_cost"]))
        budget._transaction(settle)

    def submit(self, proposal: AnalysisProposal, *, accepted_envelope=None, before_commit=None, after_commit=None, before_checkpoint_replace=None):
        with task_lock(self.lock_path):
            self._check_inputs()
            # Preserve rejected/stale proposals as immutable audit inputs too.
            payload = encoded(proposal.model_dump(mode="json"))
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            atomic_artifact(self.directory / "proposals" / f"{digest}.json", payload)
            result = self.store.commit(proposal, accepted_envelope=accepted_envelope, before_commit=before_commit)
            if after_commit:
                after_commit()
            self._checkpoint(before_replace=before_checkpoint_replace)
            return result

    def _checkpoint(self, *, before_replace=None):
        """Mutable pointer only, atomically replaced; never carries financial facts."""
        from os import replace
        data = {"schema_version": 2, "task_id": self.store.task()["manifest"]["task_id"], "accepted_revision": self.store.revision}
        temporary = self.directory / "checkpoint.tmp"
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(json_text(data))
            stream.flush()
            import os
            os.fsync(stream.fileno())
        if before_replace:
            before_replace()
        replace(temporary, self.directory / "checkpoint.json")
        return data

    def recover(self, *, simulation_budget=None):
        from finresearch.workflow.experiments.experiment_calls import require_batch_attachment
        require_batch_attachment(self)
        if getattr(self, 'batch_calls', None) is not None:
            return self.batch_calls.recover(simulation_budget=simulation_budget)
        with task_lock(self.lock_path):
            if self.research_control is not None:
                simulation_budget = self.research_control.budget
            self._check_inputs(allow_planning=self.store.task()["manifest"]["spec"] is None)
            if simulation_budget is not None:
                if simulation_budget.config.get("provider") != "OFFLINE_FIXTURE":
                    raise ValueError("U1恢复只接受离线模拟预算")
                self.store.bind_budget(simulation_budget.config_sha)
            for work_id in self.store.work_ids():
                identity, _ = self._packet(work_id)
                arguments = identity.model_dump(mode="json")
                state = self.store.action_state("V2_OFFLINE_FIXTURE", arguments)
                receipt = self.store.work(work_id)["receipt"]
                if state in {"RUNNING", "UNKNOWN"} and receipt is None:
                    self.store.block_uncertain(work_id, "V2_OFFLINE_FIXTURE", arguments)
                    raise UnsafeResume("未完成外部动作无可靠回执，受阻且不自动重发")
                if receipt is not None:
                    if state in {"RUNNING", "FAILED"}:
                        self.store.adopt_receipt("V2_OFFLINE_FIXTURE", arguments, receipt)
                    self._settle_known(receipt, simulation_budget)
            path = self.directory / "checkpoint.json"
            if path.is_file():
                checkpoint = json.loads(path.read_text(encoding="utf-8"))
                if checkpoint.get("schema_version") != 2 or checkpoint.get("task_id") != self.store.task()["manifest"]["task_id"]:
                    raise UnsafeResume("检查点任务身份不符")
                if checkpoint["accepted_revision"] > self.store.revision:
                    raise UnsafeResume("检查点领先业务台账，拒绝恢复")
            return self._checkpoint()
