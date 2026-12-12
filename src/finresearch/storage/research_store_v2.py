"""U1 append-only task ledger, CAS commits and transitive invalidation.

SQLite is authoritative; checkpoints are pointers. The S6 action journal is
reused with a v2 identity, not a fake v1 context. No historical DB migration.
Application-trusted verified inputs are registered explicitly. Source/semantic
verification itself belongs to U2/U3; these APIs are not model tools.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import TypeAdapter
from finresearch.contracts.codec import ContractCodec

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import (
    AnalysisProposal, PacketIdentity, RecordPayload, RecordVersion, TaskDraft,
    TaskSpecV2, V2Event, VersionRef, ConfirmedPlanningContext,
)
from .session_store import Cancelled, SessionStore, UnsafeResume

EXECUTION_CONTRACT_REVISION = "u5_1"


class CommitConflict(ValueError):
    """A stale proposal must be revalidated, never silently rebased."""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def relation_key(relation):
    """Old unscoped updates keep their identity; exact facts are independent."""
    parts = [relation['judgment_ref'], relation['source_ref'], relation['locator_indexes']]
    if relation.get('source_fact_ref') is not None:
        parts.append(relation['source_fact_ref'])
    return encoded(parts)


def references(value):
    """Collect typed version refs only, including gaps/phenomena/resolutions."""
    if isinstance(value, dict):
        if set(value) == {"record_id", "version", "kind"}:
            yield VersionRef.model_validate(value)
        else:
            for child in value.values():
                yield from references(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from references(child)


def remap(value, assigned):
    if isinstance(value, dict):
        if set(value) == {"record_id", "version", "kind"} and value["record_id"] in assigned:
            target = assigned[value["record_id"]]
            if value["version"] != 1 or value["kind"] != target["kind"]:
                raise ValueError("局部引用类型/版本不一致")
            return target
        return {key: [assigned[item]["record_id"] if item in assigned else item for item in child]
                if key == "affected_record_ids" else remap(child, assigned) for key, child in value.items()}
    if isinstance(value, list):
        return [remap(child, assigned) for child in value]
    return value


class ResearchStoreV2(SessionStore):
    """Separate schema=2 DB. Callers hold S6 task_lock over whole executions."""
    def __init__(self, path: Path, *, contract_revision=None):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if version not in (0, 2) or version == 0 and tables:
                raise UnsafeResume("新版数据库不兼容；不自动迁移旧任务")
            existing = conn.execute('SELECT manifest FROM task WHERE id=1').fetchone() if ('task',) in tables else None
            saved_revision = json.loads(existing[0]).get('execution_contract_revision') if existing else None
            if contract_revision is not None and saved_revision is not None and contract_revision != saved_revision:
                raise UnsafeResume('不能用另一个合同打开任务执行')
            self.codec = ContractCodec(saved_revision or contract_revision or EXECUTION_CONTRACT_REVISION)
            statements = (
                "CREATE TABLE IF NOT EXISTS task (id INTEGER PRIMARY KEY CHECK(id=1), manifest TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL, cancel INTEGER NOT NULL DEFAULT 0)",
                "CREATE TABLE IF NOT EXISTS action (key TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL, payload TEXT, digest TEXT, failure_type TEXT)",
                "CREATE TABLE IF NOT EXISTS event (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), payload TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS research_head (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, spec_sha256 TEXT, frozen INTEGER NOT NULL DEFAULT 0)",
                "CREATE TABLE IF NOT EXISTS record_version (id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(id,version))",
                "CREATE TABLE IF NOT EXISTS record_head (id TEXT PRIMARY KEY, version INTEGER NOT NULL)",
                "CREATE TABLE IF NOT EXISTS analysis_commit (operation_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS packet_manifest (work_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS work_item (id TEXT PRIMARY KEY, state TEXT NOT NULL, receipt TEXT, digest TEXT, accepted_revision INTEGER)",
                "CREATE TABLE IF NOT EXISTS relation_version (revision INTEGER NOT NULL, ordinal INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(revision,ordinal))",
                "CREATE TABLE IF NOT EXISTS clarification (goal_version INTEGER PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS budget_binding (id INTEGER PRIMARY KEY CHECK(id=1), config_sha256 TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS stage_status (id INTEGER PRIMARY KEY CHECK(id=1), research TEXT NOT NULL, article TEXT NOT NULL, publication TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS planning_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS planning_reply (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS material_meter (signature TEXT PRIMARY KEY, phase TEXT NOT NULL CHECK(phase IN ('INITIAL','INCREMENTAL')), read_bytes INTEGER NOT NULL DEFAULT 0)",
                "CREATE TABLE IF NOT EXISTS material_delivery (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS material_delivery_start (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS material_coverage (id TEXT PRIMARY KEY, payload TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS material_acquisition (id TEXT PRIMARY KEY, payload TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS first_pass_result (id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)",
            )
            for statement in statements:
                conn.execute(statement)
            if version == 0:
                conn.execute("PRAGMA user_version=2")

    @staticmethod
    def read_task_header(path: Path) -> dict:
        """Read original task identity without initialization, migration or DDL.

        mode=ro reads committed WAL state when present. Do not use immutable=1
        to ignore a live WAL when deciding whether execution may be opened.
        """
        from .local_paths import io_path
        from .sqlite_uri import readonly_uri
        path = io_path(path)
        if not path.is_file():
            raise UnsafeResume('Original research database missing; do not reset')
        try:
            with closing(sqlite3.connect(readonly_uri(path), uri=True)) as conn:
                conn.execute('PRAGMA query_only=ON')
                if conn.execute('PRAGMA user_version').fetchone()[0] != 2:
                    raise UnsafeResume('Original database schema is not supported for task identity reading')
                return ResearchStoreV2._task(conn)
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise UnsafeResume('Original task identity cannot be read without initialization') from exc

    @staticmethod
    def _emit(conn, payload):
        payload = V2Event.model_validate(payload).model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        conn.execute("INSERT INTO event(payload) VALUES(?)", (encoded(payload),))

    def event(self, payload):
        """Adapt S6 journal events to the frozen v2 event boundary."""
        with self.transaction() as conn:
            self._emit(conn, payload | {"revision": self._revision(conn)})

    @staticmethod
    def _task(conn):
        row = conn.execute("SELECT manifest,digest,status,cancel FROM task WHERE id=1").fetchone()
        if not row:
            raise ValueError("任务不存在")
        manifest = json.loads(row[0])
        if stable_sha256(manifest) != row[1] or manifest["schema_version"] != 2:
            raise UnsafeResume("新版任务清单损坏")
        return {"manifest": manifest, "status": row[2], "cancel_requested": bool(row[3])}

    def task(self) -> dict:
        with self.transaction() as conn:
            return self._task(conn)

    def create(self, manifest):
        raise ValueError("新版仅用create_task，不接受v1清单")

    def promote_facts(self, *args, **kwargs):
        raise ValueError("新版不写v1长期事实表")

    def read_facts(self, *args, **kwargs):
        raise ValueError("新版使用任务内current_view，不隐式读v1事实")

    def create_task(self, value: TaskSpecV2 | TaskDraft, input_lock: dict[str, str], runtime_sha256: str = "") -> str:
        """Register explicit fixture spec or incomplete draft, idempotently by request.

        input_lock hashes are validated by UnifiedSession before use. A repeated
        request with different contents is a conflict, not a second task.
        """
        self.codec.require_known()
        value = self.codec.spec.model_validate(value) if isinstance(value, TaskSpecV2) else TaskDraft.model_validate(value)
        spec = value if isinstance(value, TaskSpecV2) else None
        task_id = "u2-" + stable_sha256({"request_id": value.request.request_id})[:24]
        manifest = {"schema_version": 2, "task_id": task_id, "draft": None if spec else value.model_dump(mode="json"),
                    "spec": spec.model_dump(mode="json") if spec else None, "input_lock": input_lock,
                    "runtime_sha256": runtime_sha256, "execution_contract_revision": self.codec.revision}
        with self.transaction() as conn:
            row = conn.execute("SELECT digest FROM task WHERE id=1").fetchone()
            if row:
                if row[0] != stable_sha256(manifest):
                    raise CommitConflict("同一请求已有不同任务内容")
                return task_id
            status = "CREATED" if spec else "WAITING_INPUT"
            conn.execute("INSERT INTO task(id,manifest,digest,status) VALUES(1,?,?,?)", (encoded(manifest), stable_sha256(manifest), status))
            conn.execute("INSERT INTO research_head VALUES(1,0,?,0)", (spec.digest if spec else None,))
            conn.execute("INSERT INTO stage_status VALUES(1,'NOT_STARTED','NOT_STARTED','NOT_AVAILABLE')")
            self._emit(conn, {"event": "TASK_CREATED", "revision": 0})
        return task_id

    def clarify(self, reply):
        """Preserve user answers before U2 planning; answers do not auto-freeze scope."""
        from finresearch.contracts.research_v2 import ClarificationReply
        reply = ClarificationReply.model_validate(reply)
        payload = reply.model_dump(mode="json")
        with self.transaction() as conn:
            task = self._task(conn)
            draft = task["manifest"]["draft"]
            if task["cancel_requested"]:
                raise Cancelled("任务已取消")
            if draft is None or task["status"] != "WAITING_INPUT" or reply.request_id != draft["request"]["request_id"]:
                raise CommitConflict("非当前待澄清任务")
            if reply.expected_goal_version != draft["goal_version"]:
                raise CommitConflict("澄清目标版本已变化")
            row = conn.execute("SELECT digest FROM clarification WHERE goal_version=?", (reply.expected_goal_version,)).fetchone()
            if row:
                if row[0] != stable_sha256(payload):
                    raise CommitConflict("同一目标版本的澄清内容冲突")
                return
            conn.execute("INSERT INTO clarification VALUES(?,?,?)", (reply.expected_goal_version, encoded(payload), stable_sha256(payload)))
            self._emit(conn, {"event": "CLARIFICATION_RECEIVED", "revision": 0})

    def freeze_spec(self, spec: TaskSpecV2) -> None:
        """Program-confirmed planner output, before records/packets exist only."""
        spec = self.codec.spec.model_validate(spec)
        with self.transaction() as conn:
            self._freeze_spec(conn, spec)

    def _freeze_spec(self, conn, spec):
        task = self._task(conn)
        self._mutable(conn, allow_draft=True)
        manifest = task["manifest"]
        if manifest["spec"] is not None:
            if manifest["spec"] != spec.model_dump(mode="json"):
                raise CommitConflict("范围已冻结；变更需派生任务")
            return
        draft = TaskDraft.model_validate(manifest["draft"])
        if spec.request != draft.request or spec.goal_version != draft.goal_version:
            raise CommitConflict("规划目标与草稿身份冲突")
        if draft.scope is not None and draft.scope != spec.scope:
            raise CommitConflict("草稿已确认范围冲突")
        manifest["spec"] = spec.model_dump(mode="json")
        conn.execute("UPDATE task SET manifest=?,digest=?,status='CREATED' WHERE id=1", (encoded(manifest), stable_sha256(manifest)))
        conn.execute("UPDATE research_head SET spec_sha256=? WHERE id=1", (spec.digest,))
        self._emit(conn, {"event": "SPEC_FROZEN", "revision": 0})

    def planning(self):
        """U2 planning state shares the task DB; it is not a second fact ledger."""
        from finresearch.contracts.materials_v2 import PlanningState
        with self.transaction() as conn:
            row = conn.execute("SELECT payload,digest FROM planning_state WHERE id=1").fetchone()
            if row is None:
                return None
            value = json.loads(row[0])
            if stable_sha256(value) != row[1]:
                raise UnsafeResume("规划状态指纹损坏")
            return self.codec.planning_state.model_validate(value)

    def planning_tree(self):
        """Read the immutable tree result without creating a table on older tasks."""
        from finresearch.workflow.orchestration.planning_tree import TreePlanningResult
        with self.transaction() as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='planning_tree_result'").fetchone()
            row = conn.execute("SELECT payload,digest FROM planning_tree_result WHERE id=1").fetchone() if exists else None
        if row is None:
            return None
        value = TreePlanningResult.model_validate_json(row[0])
        if value.digest != row[1]:
            raise UnsafeResume("规划树摘要损坏")
        task = self.task()["manifest"]
        draft = TaskDraft.model_validate(task["draft"])
        receipt = self.work(value.work_item_id)["receipt"]
        state = self.planning()
        if (value.request != draft.request or value.source_lock_sha256 != stable_sha256(task["input_lock"])
                or receipt is None or stable_sha256(receipt) != value.receipt_sha256 or state is None
                or value.catalog.scope != state.resolved_scope
                or type(value.proposal).from_receipt(receipt["response"]["raw_text"], draft.request.question)
                != value.proposal):
            raise UnsafeResume("规划树与原任务、范围、来源锁或回执不一致")
        if value.compilation is not None and (value.compilation.catalog_sha256 != value.catalog.digest
                or value.compilation.legacy_proposal(value.proposal) != state.proposal):
            raise UnsafeResume("规划树编译与任务资料目录或已保存提案不一致")
        return value

    def save_planning(self, state, *, expected_digest, reply=None, tree_result=None):
        """CAS slot filling; reply and spec acceptance are committed atomically."""
        from finresearch.contracts.materials_v2 import PlanningState, PlanningReply
        state = self.codec.planning_state.model_validate(state)
        with self.transaction() as conn:
            task = self._mutable(conn, allow_draft=True)
            if reply is not None:
                reply = PlanningReply.model_validate(reply)
                payload = reply.model_dump(mode="json")
                old = conn.execute("SELECT digest FROM planning_reply WHERE id=?", (reply.reply_id,)).fetchone()
                if old is not None:
                    if old[0] != stable_sha256(payload):
                        raise CommitConflict("重复回答ID内容冲突")
                    return False
            row = conn.execute("SELECT digest FROM planning_state WHERE id=1").fetchone()
            if (row[0] if row else None) != expected_digest:
                raise CommitConflict("澄清/规划状态已过期")
            draft = TaskDraft.model_validate(task["manifest"]["draft"])
            if state.goal_version != draft.goal_version:
                raise CommitConflict("规划目标版本已过期")
            if task["manifest"]["spec"] is not None:
                raise CommitConflict("已冻结目标；变更需要派生任务")
            if state.accepted is not None:
                if state.phase != "ACCEPTED":
                    raise ValueError("非接受状态不得冻结计划")
                self._freeze_spec(conn, state.accepted.spec)
            data = state.model_dump(mode="json")
            conn.execute("INSERT INTO planning_state VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,digest=excluded.digest", (encoded(data), stable_sha256(data)))
            if tree_result is not None:
                conn.execute('CREATE TABLE planning_tree_result (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')
                conn.execute('INSERT INTO planning_tree_result VALUES(1,?,?)',
                             (encoded(tree_result.model_dump(mode="json")), tree_result.digest))
            if reply is not None:
                conn.execute("INSERT INTO planning_reply VALUES(?,?,?)", (reply.reply_id, encoded(payload), stable_sha256(payload)))
            self._emit(conn, {"event": "PLANNING_STATE_SAVED", "revision": self._revision(conn), "reason": state.phase})
            return True

    def planning_reply_digest(self, reply_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT digest FROM planning_reply WHERE id=?", (reply_id,)).fetchone()
            return row[0] if row else None

    def get_confirmed_planning_context(self) -> ConfirmedPlanningContext:
        """Read accepted user constraints bound to spec; no new model/DB writes.

        Missing planning is allowed only for tasks explicitly created from a
        complete spec (the U1 fixture path), never for a planned draft.
        """
        from finresearch.contracts.research_v2 import ConfirmedPlanningContext
        task = self.task()
        spec = self.codec.spec.model_validate(task["manifest"]["spec"])
        state = self.planning()
        if state is None:
            if task["manifest"]["draft"] is not None:
                raise UnsafeResume("规划任务缺少冻结上下文")
            answers, origin = (), "DIRECT_SPEC_FIXTURE"
        else:
            if state.phase != "ACCEPTED" or state.accepted is None or state.accepted.spec != spec:
                raise UnsafeResume("规划状态与冻结目标不一致")
            answers, origin = state.answers, "ACCEPTED_PLANNING"
        payload = {"request_id": spec.request.request_id, "goal_version": spec.goal_version,
            "spec_sha256": spec.digest, "planning_answers": list(answers), "origin": origin}
        return ConfirmedPlanningContext(**payload, context_sha256=stable_sha256(payload))

    def reserve_material(self, signature, phase, *, maximum_initial=51, maximum_incremental=6):
        """Count unique attempted reads, including failures, before the journal call."""
        if phase not in {"INITIAL", "INCREMENTAL"}:
            raise ValueError("未知取材阶段")
        with self.transaction() as conn:
            self._mutable(conn)
            old = conn.execute("SELECT phase FROM material_meter WHERE signature=?", (signature,)).fetchone()
            if old:
                return False
            count = conn.execute("SELECT COUNT(*) FROM material_meter WHERE phase=?", (phase,)).fetchone()[0]
            if count >= (maximum_initial if phase == "INITIAL" else maximum_incremental):
                raise CommitConflict("取材动作预算耗尽")
            conn.execute("INSERT INTO material_meter(signature,phase) VALUES(?,?)", (signature, phase))
            return True

    def material_usage(self):
        with self.transaction() as conn:
            counts = dict(conn.execute("SELECT phase,COUNT(*) FROM material_meter GROUP BY phase"))
            attempts = conn.execute("SELECT COALESCE(SUM(attempts),0) FROM action WHERE name='V2_MATERIAL_READ'").fetchone()[0]
            return {"initial": counts.get("INITIAL", 0), "incremental": counts.get("INCREMENTAL", 0),
                    "bytes": conn.execute("SELECT COALESCE(SUM(read_bytes),0) FROM material_meter").fetchone()[0], "attempts": attempts}

    def material_failure_type(self, arguments):
        key = self.action_key("V2_MATERIAL_READ", arguments)
        with self.transaction() as conn:
            row = conn.execute("SELECT failure_type FROM action WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def material_delivery(self, delivery_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT payload,digest FROM material_delivery WHERE id=?", (delivery_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row[0])
            if stable_sha256(data) != row[1]:
                raise UnsafeResume("资料交付指纹损坏")
            return data

    def begin_material_delivery(self, delivery_id, payload):
        """Freeze the pre-read revision/delta base before any fact registration."""
        with self.transaction() as conn:
            self._mutable(conn)
            row = conn.execute("SELECT payload,digest FROM material_delivery_start WHERE id=?", (delivery_id,)).fetchone()
            if row:
                data = json.loads(row[0])
                if stable_sha256(data) != row[1]:
                    raise UnsafeResume("取材起点指纹损坏")
                return data
            pending = conn.execute("SELECT s.id FROM material_delivery_start s LEFT JOIN material_delivery d ON d.id=s.id WHERE d.id IS NULL").fetchone()
            if pending:
                raise CommitConflict("先恢复未完成取材批次，禁止重置其revision/预算")
            conn.execute("INSERT INTO material_delivery_start VALUES(?,?,?)", (delivery_id, encoded(payload), stable_sha256(payload)))
            self._emit(conn, {"event": "MATERIALS_STARTED", "revision": self._revision(conn), "delivery_id": delivery_id})
            return payload

    def save_material_delivery(self, delivery_id, payload, coverage, *, read_sizes, acquisitions):
        """Persist the exact delta once; a crash before here replays verified facts."""
        with self.transaction() as conn:
            self._mutable(conn)
            old = conn.execute("SELECT digest FROM material_delivery WHERE id=?", (delivery_id,)).fetchone()
            digest = stable_sha256(payload)
            if old:
                if old[0] != digest:
                    raise CommitConflict("资料交付身份冲突")
                return
            conn.execute("INSERT INTO material_delivery VALUES(?,?,?)", (delivery_id, encoded(payload), digest))
            for item in coverage:
                conn.execute("INSERT INTO material_coverage VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (item.key, encoded(item.model_dump(mode="json"))))
            for signature, size in read_sizes.items():
                conn.execute("UPDATE material_meter SET read_bytes=MAX(read_bytes,?) WHERE signature=?", (size, signature))
            for key, value in acquisitions.items():
                conn.execute("INSERT INTO material_acquisition VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (key, encoded(value)))
            first = payload["actions"][0] if payload["actions"] else {}
            self._emit(conn, {"event": "MATERIALS_DELIVERED", "revision": self._revision(conn),
                "delivery_id": delivery_id, "work_item_id": first.get("work_item_id"),
                "round": first.get("round"), "batch": first.get("batch")})

    def material_coverage(self):
        with self.transaction() as conn:
            return {r[0]: json.loads(r[1]) for r in conn.execute("SELECT id,payload FROM material_coverage")}

    def material_acquisitions(self):
        with self.transaction() as conn:
            return {r[0]: json.loads(r[1]) for r in conn.execute("SELECT id,payload FROM material_acquisition")}

    @staticmethod
    def _revision(conn):
        row = conn.execute("SELECT revision FROM research_head WHERE id=1").fetchone()
        if row is None:
            raise ValueError("任务不存在")
        return row[0]

    @property
    def revision(self) -> int:
        with self.transaction() as conn:
            return self._revision(conn)

    def _mutable(self, conn, *, allow_draft=False, _writer_delta_registration=False):
        task = self._task(conn)
        if task["manifest"].get("execution_contract_revision") != self.codec.revision:
            raise UnsafeResume("旧执行合同不可原地改写，请使用原冻结环境")
        self.codec.require_known()
        if task["cancel_requested"] or task["status"] == "CANCELLED":
            raise Cancelled("取消后禁止业务提交")
        if task["status"] in {"COMPLETED", "PARTIAL", "FAILED", "BLOCKED"}:
            raise UnsafeResume("任务已终止或受阻，禁止自动提交")
        if not allow_draft and task["manifest"]["spec"] is None:
            raise CommitConflict("范围尚未冻结")
        if not allow_draft and task["status"] == "WAITING_INPUT":
            raise CommitConflict("等待输入时禁止接受业务成果")
        if conn.execute("SELECT frozen FROM research_head WHERE id=1").fetchone()[0] and not _writer_delta_registration:
            raise CommitConflict("最终revision已冻结")
        return task

    def set_status(self, status: str) -> None:
        transitions = {"CREATED": {"RUNNING", "WAITING_INPUT", "CANCELLED", "BLOCKED", "FAILED"},
            "RUNNING": {"WAITING_INPUT", "CANCELLED", "BLOCKED", "FAILED"},
            "WAITING_INPUT": {"RUNNING", "CANCELLED", "BLOCKED", "FAILED"}}
        with self.transaction() as conn:
            task = self._task(conn)
            if status == task["status"]:
                return
            if status not in transitions.get(task["status"], set()):
                raise ValueError("非法生命周期转换；U1不提供文章发布完成入口")
            if task["cancel_requested"] and status != "CANCELLED":
                raise Cancelled("任务已请求取消")
            conn.execute("UPDATE task SET status=? WHERE id=1", (status,))
            conn.execute("UPDATE stage_status SET research=? WHERE id=1", (status,))
            self._emit(conn, {"event": "STATUS_CHANGED", "revision": self._revision(conn), "status": status})

    def cancel(self) -> bool:
        with self.transaction() as conn:
            task = self._task(conn)
            if task["cancel_requested"] or task["status"] in {"COMPLETED", "PARTIAL", "CANCELLED"}:
                return False
            conn.execute("UPDATE task SET cancel=1,status='CANCELLED' WHERE id=1")
            conn.execute("UPDATE stage_status SET research='CANCELLED' WHERE id=1")
            self._emit(conn, {"event": "CANCEL_REQUESTED", "revision": self._revision(conn)})
            return True

    def action_key(self, name, arguments):
        manifest = self.task()["manifest"]
        # PacketIdentity arguments carry immutable spec OR draft identity.
        # Freezing a draft must not rename already journaled planner calls.
        return stable_sha256({"task_id": manifest["task_id"],
                              "input_lock": manifest["input_lock"], "runtime": manifest["runtime_sha256"],
                              "name": name, "arguments": arguments})

    def _load(self, conn, record_id, version=None):
        if version is None:
            row = conn.execute("SELECT version FROM record_head WHERE id=?", (record_id,)).fetchone()
            if not row:
                raise ValueError("未知记录引用")
            version = row[0]
        row = conn.execute("SELECT payload,digest FROM record_version WHERE id=? AND version=?", (record_id, version)).fetchone()
        if not row:
            raise ValueError("未知记录版本")
        payload = json.loads(row[0])
        if stable_sha256(payload) != row[1]:
            raise UnsafeResume("不可变记录指纹损坏")
        return self.codec.record.model_validate(payload)

    def current(self, record_id: str) -> RecordVersion:
        with self.transaction() as conn:
            return self._load(conn, record_id)

    def history(self, record_id: str) -> list[RecordVersion]:
        with self.transaction() as conn:
            return [self._load(conn, record_id, row[0]) for row in conn.execute("SELECT version FROM record_version WHERE id=? ORDER BY version", (record_id,))]

    def _view(self, conn):
        return {row[0]: self._load(conn, row[0]) for row in conn.execute("SELECT id FROM record_head")}

    def current_view(self) -> tuple[RecordVersion, ...]:
        with self.transaction() as conn:
            return tuple(self._view(conn).values())

    def relations(self, *, include_history: bool = False) -> list[dict]:
        """Current relation evaluations; full immutable history stays queryable."""
        with self.transaction() as conn:
            rows = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM relation_version ORDER BY revision,ordinal")]
            if include_history:
                return rows
            view = self._view(conn)
            latest = {}
            for relation in rows:
                refs = tuple(VersionRef.model_validate(relation[k]) for k in
                    ('judgment_ref', 'source_ref', 'source_fact_ref') if relation.get(k) is not None)
                if any(r.record_id not in view or view[r.record_id].ref != r or view[r.record_id].lifecycle != "CURRENT" for r in refs):
                    continue
                key = relation_key(relation)
                latest[key] = relation
            return list(latest.values())

    @staticmethod
    def _append(conn, record: RecordVersion):
        data = record.model_dump(mode="json")
        conn.execute("INSERT INTO record_version VALUES(?,?,?,?)", (record.ref.record_id, record.ref.version, encoded(data), stable_sha256(data)))
        conn.execute("INSERT INTO record_head VALUES(?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version", (record.ref.record_id, record.ref.version))

    @staticmethod
    def _scope(payload, spec):
        obj = payload.observation if payload.kind == "OBSERVATION" else payload.calculation if payload.kind == "CALCULATION" else payload
        companies = obj.companies if payload.kind == "COMPARISON" else (obj.company_id,)
        if any(company not in spec.scope.companies for company in companies):
            raise ValueError("记录超出任务范围")
        if payload.kind == "EVIDENCE":
            if payload.statement and payload.statement.version_date > spec.scope.as_of:
                raise ValueError("结构化来源版本超出研究截止日")
            if any(loc.snapshot_id != spec.source_snapshot_id or loc.document_published_on > spec.scope.as_of for loc in payload.locators):
                raise ValueError("来源快照/截止日不兼容")
        if payload.kind == "OBSERVATION" and obj.document_published_on > spec.scope.as_of:
            raise ValueError("观察超出截止日")

    @staticmethod
    def _check_graph(view, modified):
        graph = {}
        for key, record in view.items():
            if record.lifecycle != "CURRENT":
                continue
            refs = list(references(record.payload.model_dump(mode="json")))
            graph[key] = [r.record_id for r in refs]
            if key in modified:
                for ref in refs:
                    target = view.get(ref.record_id)
                    if target is None:
                        raise ValueError("未知依赖引用")
                    if target.ref != ref or target.lifecycle != "CURRENT":
                        raise CommitConflict("依赖已过期或撤回")
                    owner = record.payload.observation if record.payload.kind == "OBSERVATION" else record.payload.calculation if record.payload.kind == "CALCULATION" else record.payload
                    source = target.payload.observation if target.payload.kind == "OBSERVATION" else target.payload.calculation if target.payload.kind == "CALCULATION" else target.payload
                    if record.payload.kind != "COMPARISON" and target.payload.kind != "COMPARISON" and owner.company_id != source.company_id:
                        raise ValueError("依赖公司不一致")
                    if record.payload.kind == "OBSERVATION" and target.payload.kind != "EVIDENCE":
                        raise ValueError("观察必须追溯到原文")
                    if record.payload.kind == "CALCULATION" and target.payload.kind not in {"OBSERVATION", "CALCULATION"}:
                        raise ValueError("计算必须追溯到观察或已登记计算")
        visiting, visited = set(), set()

        def visit(key):
            if key in visiting:
                raise ValueError("依赖循环")
            if key in visited:
                return
            visiting.add(key)
            for target in graph.get(key, ()):
                visit(target)
            visiting.remove(key)
            visited.add(key)

        for key in graph:
            visit(key)

    @staticmethod
    def _duplicates(view):
        seen = set()
        for record in view.values():
            if record.lifecycle != "CURRENT" or record.payload.kind not in {"PHENOMENON", "JUDGMENT", "GAP"}:
                continue
            data = record.payload.model_dump(mode="json")
            text = data.get("statement", data.get("question"))
            fingerprint = stable_sha256({"kind": data["kind"], "company": data["company_id"], "year": data["fiscal_year"],
                                         "text": " ".join(text.split()), "refs": sorted(r.model_dump_json() for r in references(data))})
            if fingerprint in seen:
                raise ValueError("完全重复命题/依赖，请REVISE既有项")
            seen.add(fingerprint)

    def _invalidate(self, conn, view, changed, explicit, revision):
        affected = set(changed)
        # Historical relation evaluations also depend on their precise sources.
        edges = []
        for row in conn.execute("SELECT payload FROM relation_version"):
            relation = json.loads(row[0])
            edges.append((relation["judgment_ref"], relation["source_ref"]))
        while True:
            found = set()
            for key, record in view.items():
                if key in affected or key in explicit or record.lifecycle != "CURRENT":
                    continue
                dependencies = {r.record_id for r in references(record.payload.model_dump(mode="json"))}
                dependencies.update(s["record_id"] for j, s in edges if j == record.ref.model_dump(mode="json"))
                if dependencies & affected:
                    found.add(key)
            if not found:
                break
            affected.update(found)
        for key in affected - set(explicit):
            record = view[key]
            updated = self.codec.record(ref=record.ref.model_copy(update={"version": record.ref.version + 1}),
                payload=record.payload, lifecycle="STALE", validation=record.validation,
                semantic_evaluation_source=record.semantic_evaluation_source, revision=revision,
                reason="依赖版本变化，需重新分析")
            self._append(conn, updated)
            view[key] = updated
        return sorted(affected - set(explicit))

    def _prepare_verified(self, view: dict[str, RecordVersion], spec: TaskSpecV2, record_id: str,
                          payload: RecordPayload, *, revision: int, expected_version: int | None,
                          same_content_only: bool = False) -> RecordVersion:
        """Pure candidate construction shared by preview and actual registration."""
        if payload.kind not in {"EVIDENCE", "OBSERVATION", "CALCULATION", "COMPARISON"}:
            raise ValueError("资料登记入口不接受AI判断")
        self._scope(payload, spec)
        previous = view.get(record_id)
        if previous and (previous.ref.version != expected_version or previous.ref.kind != payload.kind):
            raise CommitConflict("资料预期版本冲突")
        if not previous and expected_version is not None:
            raise CommitConflict("资料不存在")
        if previous and previous.payload == payload and previous.lifecycle == "CURRENT":
            return previous
        if previous and same_content_only:
            raise CommitConflict("同锁资料已有版本冲突；禁止取材自动修订")
        ref = VersionRef(record_id=record_id, kind=payload.kind, version=1 if not previous else previous.ref.version + 1)
        return self.codec.record(ref=ref, payload=payload, revision=revision, reason="程序核验资料登记",
            validation="MECHANICALLY_VALIDATED", semantic_evaluation_source="PROGRAM")

    def preview_verified_inputs(self, items: list[dict], *, expected_revision: int) -> dict[str, RecordVersion]:
        """Read-only tentative dependency view; nothing here is committed evidence.

        Reuses registration scope/version/graph rules. The U2 caller must still
        verify every source and formula before registering any member.
        """
        with self.transaction() as conn:
            task = self._mutable(conn)
            if self._revision(conn) != expected_revision:
                raise CommitConflict("组预核验revision冲突")
            spec = self.codec.spec.model_validate(task["manifest"]["spec"])
            view, modified = self._view(conn), set()
            revision = expected_revision
            for item in items:
                record_id = item["record_id"]
                payload = self.codec.payload.validate_python(item["payload"])
                previous = view.get(record_id)
                record = self._prepare_verified(view, spec, record_id, payload, revision=revision + 1,
                    expected_version=previous.ref.version if previous else None, same_content_only=True)
                revision += int(record is not previous)
                view[record_id] = record
                modified.add(record_id)
            self._check_graph(view, modified)
            return view

    def register_verified(self, record_id: str, payload: RecordPayload, *, expected_revision: int,
                          expected_version: int | None = None) -> VersionRef:
        """Application-only source/calc registration; corrections append versions.

        No timestamps beyond the task as_of, no implicit cross-company reuse.
        The caller must independently verify sources/calculations in U2b.
        """
        payload = self.codec.payload.validate_python(payload)
        with self.transaction() as conn:
            task = self._mutable(conn)
            if self._revision(conn) != expected_revision:
                raise CommitConflict("资料登记revision冲突")
            spec = self.codec.spec.model_validate(task["manifest"]["spec"])
            view = self._view(conn)
            previous = view.get(record_id)
            revision = expected_revision + 1
            record = self._prepare_verified(view, spec, record_id, payload, revision=revision, expected_version=expected_version)
            ref = record.ref
            if record is previous:
                return ref
            view[record_id] = record
            self._check_graph(view, {record_id})
            self._append(conn, record)
            stale = self._invalidate(conn, view, {record_id} if previous else set(), {record_id}, revision)
            conn.execute("UPDATE research_head SET revision=? WHERE id=1", (revision,))
            self._emit(conn, {"event": "VERIFIED_INPUT_REGISTERED", "revision": revision, "record_ref": ref.model_dump(mode="json"), "stale": stale})
            return ref

    def register_packet(self, identity: PacketIdentity, *, relative_path: str, payload_digest: str, context_binding=None):
        self.codec.require_stage('REGISTER_RESEARCH_PACKET')
        if relative_path != f"packets/{identity.packet_sha256}.json" or payload_digest != identity.packet_sha256:
            raise ValueError("资料包路径/内容指纹不一致")
        data = {"identity": identity.model_dump(mode="json"), "relative_path": relative_path}
        from finresearch.workflow.writing.context_writer_repair_ingress import WIRE as WRITER_REPAIR_WIRE
        writer_delta = context_binding is not None and context_binding.get("wire") == WRITER_REPAIR_WIRE
        if context_binding is not None:
            from finresearch.workflow.analysis.context_analysis import interpretation
            from finresearch.contracts.context_analysis import WIRE
            from finresearch.contracts.context_wire import WIRE as REVIEWED_WIRE
            from finresearch.contracts.context_choices import WIRE as CHOICE_WIRE
            from finresearch.contracts.context_shared_choices import WIRE as SHARED_CHOICE_WIRE
            from finresearch.contracts.leaf_analysis import NODE_POSTORDER
            from finresearch.workflow.candidates.context_repair_ingress import WIRE as REPAIR_WIRE
            identifier = context_binding.get('artifact_id')
            wire = context_binding.get('wire')
            from finresearch.workflow.writing.context_writer_repair_ingress import interpretation as writer_interpretation
            expected_interpretation = writer_interpretation(identifier) if writer_delta else interpretation(identifier, wire=wire)
            if (not isinstance(wire, str) or wire not in {
                    WIRE, REVIEWED_WIRE, CHOICE_WIRE, SHARED_CHOICE_WIRE, REPAIR_WIRE, WRITER_REPAIR_WIRE, NODE_POSTORDER}
                    or context_binding != {'wire': wire, 'artifact_id': identifier}
                    or not isinstance(identifier, str) or len(identifier) != 64
                    or identity.interpretation_sha256 != expected_interpretation
                    or identity.role != ('WRITER' if writer_delta else 'ANALYSIS') or not self.codec.quality):
                raise ValueError('C4登记绑定不合法')
            data['context_binding'] = context_binding
        with self.transaction() as conn:
            task = self._mutable(conn, allow_draft=identity.role == "PLANNER", _writer_delta_registration=writer_delta)
            manifest = task["manifest"]
            if identity.role == "PLANNER":
                if manifest["spec"] is not None or manifest["draft"] is None or identity.draft_sha256 != stable_sha256(manifest["draft"]):
                    raise CommitConflict("规划草稿身份已变化或已冻结")
                goal_version = manifest["draft"]["goal_version"]
            else:
                spec = self.codec.spec.model_validate(manifest["spec"])
                goal_version = spec.goal_version
                if identity.spec_sha256 != spec.digest:
                    raise CommitConflict("资料包任务身份已变化")
                if identity.company_id is not None and identity.company_id not in spec.scope.companies:
                    raise ValueError("资料包公司超出范围")
            if identity.goal_version != goal_version or identity.input_revision != self._revision(conn):
                raise CommitConflict("资料包目标或revision已变化")
            if context_binding is not None and context_binding['wire'] == NODE_POSTORDER:
                from finresearch.workflow.analysis.context_analysis import load_context, verify_task_ingress
                from finresearch.workflow.evidence.context_requirement_store import verify_requirement_binding
                packet = self.codec.packet.model_validate_json((self.path.parent / relative_path).read_bytes())
                if (packet.work_item_id != identity.work_item_id or packet.company_id != identity.company_id
                        or packet.input_revision != identity.input_revision or packet.spec.digest != identity.spec_sha256
                        or stable_sha256(packet.model_dump(mode='json')) != identity.packet_sha256):
                    raise CommitConflict('Node packet differs from its registered identity')
                context = load_context(self.path.parent, identity, packet)
                if not context or context['artifact_id'] != identifier or context['analysis_ingress']['wire'] != wire:
                    raise CommitConflict('Node packet differs from its frozen interpretation')
                verify_task_ingress(self.path.parent, manifest, context['analysis_ingress'])
                verify_requirement_binding(self, conn, packet, context)
            row = conn.execute("SELECT digest FROM packet_manifest WHERE work_id=?", (identity.work_item_id,)).fetchone()
            if row:
                if row[0] != stable_sha256(data):
                    raise CommitConflict("工作项身份冲突")
                if context_binding is not None and context_binding['wire'] == REPAIR_WIRE:
                    from finresearch.workflow.candidates.context_repair_ingress import bind_registration
                    bind_registration(conn, identity, context_binding, self.path.parent)
                if writer_delta:
                    from finresearch.workflow.writing.context_writer_repair_ingress import bind_registration as bind_writer
                    bind_writer(conn, identity, context_binding, self.path.parent)
                return
            conn.execute("INSERT INTO packet_manifest VALUES(?,?,?)", (identity.work_item_id, stable_sha256(data), encoded(data)))
            conn.execute("INSERT INTO work_item(id,state) VALUES(?,'REGISTERED')", (identity.work_item_id,))
            if context_binding is not None and context_binding['wire'] == REPAIR_WIRE:
                from finresearch.workflow.candidates.context_repair_ingress import bind_registration
                bind_registration(conn, identity, context_binding, self.path.parent)
            if writer_delta:
                from finresearch.workflow.writing.context_writer_repair_ingress import bind_registration as bind_writer
                bind_writer(conn, identity, context_binding, self.path.parent)
            self._emit(conn, {"event": "PACKET_REGISTERED", "revision": self._revision(conn),
                "work_item_id": identity.work_item_id})

    def packet(self, work_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT payload,digest FROM packet_manifest WHERE work_id=?", (work_id,)).fetchone()
            if not row:
                raise ValueError("未登记工作项资料包")
            data = json.loads(row[0])
            if stable_sha256(data) != row[1]:
                raise UnsafeResume("资料包清单损坏")
            return data

    def record_receipt(self, work_id, receipt: dict):
        """Late/invalid responses remain auditable; no business acceptance here."""
        from finresearch.model.probe_guard import redact_sensitive
        from finresearch.contracts.research_v2 import CallReceiptV2
        receipt = redact_sensitive(receipt)
        if receipt.get('mode')=='LIVE':
            from finresearch.contracts.live_v2 import LiveCallReceiptV2
            receipt = LiveCallReceiptV2.model_validate(receipt).model_dump(mode='json')
        else:
            receipt = CallReceiptV2.model_validate(receipt).model_dump(mode="json")
        if receipt["identity"] != self.packet(work_id)["identity"]:
            raise CommitConflict("回执未绑定该工作项的实际调用身份")
        with self.transaction() as conn:
            row = conn.execute("SELECT receipt,digest FROM work_item WHERE id=?", (work_id,)).fetchone()
            if not row:
                raise ValueError("未知工作项")
            digest = stable_sha256(receipt)
            if row[0] is not None and row[1] != digest:
                raise CommitConflict("回执不可覆盖")
            if row[0] is None:
                conn.execute("UPDATE work_item SET receipt=?,digest=?,state='RECEIVED' WHERE id=?", (encoded(receipt), digest, work_id))
                self._emit(conn, {"event": "RECEIPT_SAVED", "revision": self._revision(conn), "work_item_id": work_id})

    def bind_budget(self, config_sha256):
        with self.transaction() as conn:
            row = conn.execute("SELECT config_sha256 FROM budget_binding WHERE id=1").fetchone()
            if row and row[0] != config_sha256:
                raise CommitConflict("任务预算配置不可变")
            if row is None:
                conn.execute("INSERT INTO budget_binding VALUES(1,?)", (config_sha256,))

    def adopt_receipt(self, name, arguments, receipt):
        """Bridge crash after durable receipt but before S6 action DONE write."""
        if receipt["identity"] != arguments:
            raise UnsafeResume("回执调用身份不一致")
        key = self.action_key(name, arguments)
        with self.transaction() as conn:
            trusted = conn.execute("SELECT receipt,digest FROM work_item WHERE id=?", (arguments["work_item_id"],)).fetchone()
            if not trusted or trusted[0] is None or json.loads(trusted[0]) != receipt or trusted[1] != stable_sha256(receipt):
                raise UnsafeResume("不能接纳未持久化或被替换的回执")
            row = conn.execute("SELECT status FROM action WHERE key=?", (key,)).fetchone()
            # An exception after receipt persistence can mark the inherited
            # journal FAILED. The known immutable receipt remains authoritative;
            # adopting it never invokes the external callback again.
            if row is None or row[0] not in {"RUNNING", "DONE", "FAILED"}:
                raise UnsafeResume("回执与已登记调用状态不一致")
            conn.execute("UPDATE action SET status='DONE',payload=?,digest=? WHERE key=?", (encoded(receipt), stable_sha256(receipt), key))

    def block_uncertain(self, work_id, name, arguments):
        key = self.action_key(name, arguments)
        with self.transaction() as conn:
            conn.execute("UPDATE action SET status='UNKNOWN' WHERE key=? AND status!='DONE'", (key,))
            conn.execute("UPDATE work_item SET state='UNKNOWN' WHERE id=? AND receipt IS NULL", (work_id,))
            task = self._task(conn)
            if not task["cancel_requested"]:
                conn.execute("UPDATE task SET status='BLOCKED' WHERE id=1")
                if arguments.get("role") == "WRITER":
                    conn.execute("UPDATE stage_status SET article='BLOCKED',publication='NOT_AVAILABLE' WHERE id=1")
                else:
                    conn.execute("UPDATE stage_status SET research='BLOCKED' WHERE id=1")
            self._emit(conn, {"event": "EXTERNAL_RESULT_UNKNOWN", "revision": self._revision(conn), "work_item_id": work_id})

    def stages(self):
        with self.transaction() as conn:
            row = conn.execute("SELECT research,article,publication FROM stage_status WHERE id=1").fetchone()
            return dict(zip(("research", "article", "publication"), row))

    def work(self, work_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT state,receipt,digest,accepted_revision FROM work_item WHERE id=?", (work_id,)).fetchone()
            if not row:
                raise ValueError("未知工作项")
            receipt = json.loads(row[1]) if row[1] is not None else None
            if receipt is not None and stable_sha256(receipt) != row[2]:
                raise UnsafeResume("回执损坏")
            return {"state": row[0], "receipt": receipt, "accepted_revision": row[3]}

    def action_state(self, name, arguments):
        key = self.action_key(name, arguments)
        with self.transaction() as conn:
            row = conn.execute("SELECT status FROM action WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def work_ids(self):
        with self.transaction() as conn:
            return [row[0] for row in conn.execute("SELECT id FROM work_item ORDER BY id")]

    def analysis_result(self, operation_id):
        """Load authoritative unique commit for U3 receipt-to-checkpoint recovery."""
        with self.transaction() as conn:
            row = conn.execute("SELECT payload,digest FROM analysis_commit WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row[0])
            if stable_sha256(data) != row[1]:
                raise UnsafeResume("提交结果损坏")
            return data

    def first_pass_result(self, result_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT payload,digest FROM first_pass_result WHERE id=?", (result_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row[0])
            if stable_sha256(data) != row[1]:
                raise UnsafeResume("首轮研究结果损坏")
            return data

    def has_material_delivery(self, payload):
        """U3 accepts only a U2 bundle committed in this same task database."""
        digest = stable_sha256(payload)
        with self.transaction() as conn:
            rows = conn.execute("SELECT payload FROM material_delivery WHERE digest=?", (digest,)).fetchall()
            return any(json.loads(row[0]) == payload for row in rows)

    def save_first_pass_result(self, result_id, data):
        """Persist research stop separately from future article/publication.

        Input is program-built offline first-pass outcome tied to current head.
        No task COMPLETED/PARTIAL or publication is produced by this stage.
        """
        with self.transaction() as conn:
            self._mutable(conn)
            old = conn.execute("SELECT digest FROM first_pass_result WHERE id=?", (result_id,)).fetchone()
            if old:
                if old[0] != stable_sha256(data):
                    raise CommitConflict("首轮结果身份冲突")
                return
            if data["research_revision"] != self._revision(conn):
                raise CommitConflict("研究结果revision过期")
            if data["status"] not in {"READY_FOR_WRITER", "LIMITED_READY_FOR_WRITER", "NEEDS_SUPPLEMENT", "ANALYSIS_PENDING", "CONTEXT_INSUFFICIENT", "MODEL_OUTPUT_INVALID"}:
                raise ValueError("非法首轮结果状态")
            conn.execute("INSERT INTO first_pass_result VALUES(?,?,?)", (result_id, encoded(data), stable_sha256(data)))
            conn.execute("UPDATE stage_status SET research=? WHERE id=1", (data["status"],))

    def commit(self, proposal: AnalysisProposal, *, accepted_envelope=None, before_commit=None) -> dict:
        """Validate every mutation and append records/head/commit/event atomically.

        before_commit is an application test hook, never a model capability.
        Whole-task CAS is conservative: no hidden merge or extra model retry.
        """
        self.codec.require_stage('ANALYSIS_COMMIT')
        proposal = self.codec.proposal.model_validate(proposal)
        data = proposal.model_dump(mode="json")
        accepted_data = None
        context_envelope = False
        if self.codec.quality:
            from finresearch.contracts.quality_v1 import AcceptedAnalysisEnvelope
            value = accepted_envelope.model_dump(mode='json') if hasattr(accepted_envelope, 'model_dump') else accepted_envelope
            if isinstance(value, dict) and value.get('contract_revision') == 'context_analysis_1':
                from finresearch.contracts.context_analysis import AcceptedContextAnalysisEnvelope
                accepted = AcceptedContextAnalysisEnvelope.model_validate(value)
                context_envelope = True
            else:
                accepted = AcceptedAnalysisEnvelope.model_validate(value)
            accepted_data = accepted.model_dump(mode='json')
            if accepted.response.proposal != proposal:
                raise ValueError('接受包与提交提案不一致')
        elif accepted_envelope is not None:
            raise ValueError('旧合同不接受新分析包')
        with self.transaction() as conn:
            task = self._mutable(conn)
            if context_envelope:
                from finresearch.workflow.analysis.context_analysis import verify_context_commit
                context_packet = verify_context_commit(self, conn, accepted)
            existing = conn.execute("SELECT digest,payload FROM analysis_commit WHERE operation_id=?", (proposal.operation_id,)).fetchone()
            if existing:
                envelope = json.loads(existing[1])
                if stable_sha256(envelope) != existing[0]:
                    raise UnsafeResume("不可变提交记录损坏")
                if envelope["proposal"] != data:
                    raise CommitConflict("operation身份对应不同内容")
                if accepted_data is not None and envelope.get('accepted_analysis') != accepted_data:
                    raise CommitConflict('同一operation接受包内容冲突')
                return envelope["result"]
            base = self._revision(conn)
            if base != proposal.input_revision:
                raise CommitConflict("提案输入revision过期")
            packets = conn.execute("SELECT payload FROM packet_manifest").fetchall()
            matching = [json.loads(row[0]) for row in packets if json.loads(row[0])["identity"]["packet_sha256"] == proposal.packet_sha256
                        and json.loads(row[0])["identity"]["input_revision"] == base
                        and json.loads(row[0])["identity"]["role"] == "ANALYSIS"]
            if len(matching) != 1:
                raise ValueError("提案未唯一绑定登记的分析资料包")
            identity = PacketIdentity.model_validate(matching[0]["identity"])
            if bool(matching[0].get('context_binding')) != context_envelope:
                raise ValueError('登记的C4解释合同与接受包类型不一致')
            spec = self.codec.spec.model_validate(task["manifest"]["spec"])
            if accepted_data is not None:
                if context_envelope:
                    packet = context_packet
                else:
                    # Validate against actual persisted packet and reliable raw receipt,
                    # never against a caller's invented view or a partial proposal.
                    import hashlib
                    from types import SimpleNamespace
                    from finresearch.workflow.analysis.analysis_validation import validate_response
                    if accepted.identity != identity:
                        raise ValueError('接受包身份不是唯一登记工作项')
                    receipt_row = conn.execute('SELECT receipt,digest FROM work_item WHERE id=?', (identity.work_item_id,)).fetchone()
                    receipt = json.loads(receipt_row[0]) if receipt_row and receipt_row[0] else None
                    if receipt is not None and stable_sha256(receipt) != receipt_row[1]:
                        raise UnsafeResume('接受包原始回执摘要损坏')
                    if receipt is None or receipt['identity'] != identity.model_dump(mode='json'):
                        raise ValueError('接受包缺少对应可靠回执')
                    raw_text = receipt['response']['raw_text']
                    if hashlib.sha256(raw_text.encode('utf-8')).hexdigest() != accepted.raw_response_sha256:
                        raise ValueError('接受包与真实原始响应不一致')
                    packet_path = (self.path.parent / matching[0]['relative_path']).resolve()
                    if not packet_path.is_relative_to(self.path.parent.resolve()):
                        raise ValueError('接受包路径越界')
                    raw_packet = packet_path.read_bytes()
                    if hashlib.sha256(raw_packet).hexdigest() != identity.packet_sha256:
                        raise UnsafeResume('分析资料包已变化')
                    packet = self.codec.packet.model_validate_json(raw_packet)
                    prepared = SimpleNamespace(packet=packet, identity=identity,
                        operation_id='analysis-' + identity.packet_sha256[:32])
                    from finresearch.workflow.analysis.quality_model_selection import decode
                    raw_response, projection = decode(packet, raw_text)
                    raw_report = validate_response(prepared, raw_response)
                    if not raw_report.accepted:
                        raise ValueError('原始完整分析包拒绝：' + '；'.join(raw_report.errors))
                    from finresearch.workflow.analysis.quality_normalization import normalize_analysis
                    canonical, mapping = normalize_analysis(packet, raw_response)
                    mapping = (*projection, *mapping)
                    if canonical != accepted.response or mapping != accepted.normalization_map:
                        raise ValueError('接受包与原始响应的完整规范化不一致')
                    report = validate_response(prepared, accepted.response)
                    if not report.accepted:
                        raise ValueError('完整分析包拒绝：' + '；'.join(report.errors))
            input_view = self._view(conn)
            view = dict(input_view)
            revision = base + 1
            assigned, changed, explicit, additions = {}, set(), set(), []
            for mutation in proposal.mutations:
                if mutation.operation == "CREATE":
                    if mutation.local_id in assigned or mutation.local_id in view:
                        raise ValueError("局部ID重复或冒用已有ID")
                    assigned[mutation.local_id] = VersionRef(record_id="rec-" + stable_sha256({"task": task["manifest"]["task_id"],
                        "operation": proposal.operation_id, "local": mutation.local_id})[:32], version=1, kind=mutation.payload.kind).model_dump(mode="json")
            for mutation in proposal.mutations:
                if mutation.operation == "CREATE":
                    ref = VersionRef.model_validate(assigned[mutation.local_id])
                    payload = self.codec.payload.validate_python(remap(mutation.payload.model_dump(mode="json"), assigned))
                    record = self.codec.record(ref=ref, payload=payload, validation="MECHANICALLY_VALIDATED", semantic_evaluation_source="MODEL_SELF",
                                           revision=revision, reason=mutation.reason)
                else:
                    old = view.get(mutation.target.record_id)
                    if old is None or old.ref != mutation.target:
                        raise CommitConflict("既有记录预期版本不符")
                    if old.payload.kind not in {"PHENOMENON", "JUDGMENT", "GAP"}:
                        raise ValueError("模型不能改变来源/计算/程序比较记录")
                    if old.ref.record_id in explicit:
                        raise ValueError("同一记录重复更新")
                    if old.lifecycle != "CURRENT" and mutation.operation == "KEEP":
                        raise CommitConflict("不能KEEP失效/撤回项作为有效结论")
                    explicit.add(old.ref.record_id)
                    if mutation.operation == "KEEP":
                        continue
                    ref = old.ref.model_copy(update={"version": old.ref.version + 1})
                    payload = old.payload if mutation.operation == "WITHDRAW" else self.codec.payload.validate_python(remap(mutation.payload.model_dump(mode="json"), assigned))
                    record = self.codec.record(ref=ref, payload=payload, lifecycle="WITHDRAWN" if mutation.operation == "WITHDRAW" else "CURRENT",
                        validation="MECHANICALLY_VALIDATED", semantic_evaluation_source="MODEL_SELF", revision=revision, reason=mutation.reason)
                    changed.add(ref.record_id)
                self._scope(record.payload, spec)
                if identity.company_id is not None and record.payload.company_id != identity.company_id:
                    raise ValueError("公司分析不能修改其他公司")
                view[ref.record_id] = record
                explicit.add(ref.record_id)
                additions.append(record)
            self._check_graph(view, {key for key in explicit if view[key].lifecycle == "CURRENT"})
            requirement_ids = {r.requirement_id for r in spec.answer_requirements}
            for record in additions:
                if record.payload.kind == "GAP":
                    gap = record.payload
                    if any(record_id not in view for record_id in gap.affected_record_ids):
                        raise ValueError("缺口影响未知对象")
                    if any(requirement_id not in requirement_ids for requirement_id in gap.answer_requirement_ids):
                        raise ValueError("缺口关联未知回答要求")
            self._duplicates(view)
            relations = remap([r.model_dump(mode="json") for r in proposal.relations], assigned)
            for relation in relations:
                from finresearch.contracts.research_v2 import EvidenceRelation
                rel = EvidenceRelation.model_validate(relation)
                for ref in (rel.judgment_ref, rel.source_ref, *((rel.source_fact_ref,) if rel.source_fact_ref else ())):
                    target = view.get(ref.record_id)
                    if target is None or target.ref != ref or target.lifecycle != "CURRENT":
                        raise CommitConflict("证据关系引用未知或过期")
                if rel.evaluation_source != "MODEL_SELF":
                    raise ValueError("AI关系不能冒充独立核验")
                source = view[rel.source_ref.record_id].payload
                if rel.locator_indexes and (source.kind != "EVIDENCE" or max(rel.locator_indexes) >= len(source.locators)):
                    raise ValueError("证据片段索引超出已交付原文")
                if identity.company_id != view[rel.judgment_ref.record_id].payload.company_id:
                    raise ValueError("证据评价公司不一致")
                if rel.source_fact_ref is not None:
                    fact = view[rel.source_fact_ref.record_id].payload
                    judgment = view[rel.judgment_ref.record_id].payload
                    if (fact.kind != 'PHENOMENON' or fact.company_id != judgment.company_id
                            or rel.source_ref not in fact.dependencies
                            or rel.source_fact_ref not in judgment.phenomenon_refs):
                        raise ValueError('来源事实不属于判断的实际来源输入')
            for ref in proposal.reviewed_refs:
                # Review receipts describe the immutable input, including a
                # record legitimately revised by this very proposal.
                target = input_view.get(ref.record_id)
                if target is None or target.ref != ref:
                    raise ValueError("审阅回执含未知引用")
            from finresearch.contracts.research_v2 import MaterialNeed
            for need in (self.codec.need.model_validate(remap(n.model_dump(mode="json"), assigned)) for n in proposal.needs):
                if need.company_id != identity.company_id:
                    raise ValueError("补查需求公司不一致")
                for ref in need.target_refs:
                    target = view.get(ref.record_id)
                    if target is None or target.ref != ref:
                        raise ValueError("需求目标引用无效")
            for record in additions:
                self._append(conn, record)
            for index, relation in enumerate(relations):
                conn.execute("INSERT INTO relation_version VALUES(?,?,?)", (revision, index, encoded(relation)))
            stale = self._invalidate(conn, view, changed, explicit, revision)
            result = {"operation_id": proposal.operation_id, "base_revision": base, "revision": revision,
                      "packet_sha256": proposal.packet_sha256, "assigned_refs": assigned, "stale": stale}
            envelope = {"proposal": data, "result": result}
            if accepted_data is not None:
                from finresearch.workflow.projection.quality_projection import project_qualifiers
                from finresearch.workflow.orchestration.material_executor import content_fingerprint
                evaluated = remap(accepted.response.model_dump(mode='json'), assigned)
                current_relations = {}
                for row in conn.execute('SELECT payload FROM relation_version ORDER BY revision,ordinal'):
                    rel = json.loads(row[0])
                    refs = tuple(VersionRef.model_validate(rel[k]) for k in
                        ('judgment_ref', 'source_ref', 'source_fact_ref') if rel.get(k) is not None)
                    if all(ref.record_id in view and view[ref.record_id].ref == ref and view[ref.record_id].lifecycle == 'CURRENT' for ref in refs):
                        current_relations[relation_key(rel)] = rel
                envelope.update(accepted_analysis=accepted_data, company_id=identity.company_id,
                    evaluations=evaluated, qualifiers=project_qualifiers(evaluated, view, tuple(current_relations.values()),
                        writing_policy=accepted_data.get('context_acceptance', {}).get('writing_policy'),
                        finding_boundaries=remap(accepted_data.get('context_acceptance', {}).get('finding_boundaries', []), assigned)),
                    evaluated_material_sha256=content_fingerprint(packet.records))
            conn.execute("INSERT INTO analysis_commit VALUES(?,?,?)", (proposal.operation_id, stable_sha256(envelope), encoded(envelope)))
            conn.execute("UPDATE research_head SET revision=? WHERE id=1", (revision,))
            conn.execute("UPDATE work_item SET state='ACCEPTED',accepted_revision=? WHERE id=?", (revision, identity.work_item_id))
            self._emit(conn, {"event": "ANALYSIS_ACCEPTED", "revision": revision, "operation_id": proposal.operation_id,
                              "work_item_id": identity.work_item_id})
            if before_commit:
                before_commit()
            return result

    def latest_quality_commit(self, company_id):
        """Immutable accepted envelope is authoritative, cursor holds IDs only."""
        with self.transaction() as conn:
            values = []
            for row in conn.execute('SELECT payload,digest FROM analysis_commit'):
                value = json.loads(row[0])
                if stable_sha256(value) != row[1]:
                    raise UnsafeResume('分析提交摘要损坏')
                if value.get('company_id') == company_id and 'accepted_analysis' in value:
                    values.append(value)
            return max(values, key=lambda x: x['result']['revision']) if values else None
