"""U4a deterministic need compilation and persistent resource controls.

No model chooses a tool menu. Reuses U2's compiler/cache identity and S6's
durable budget; all SQL below belongs to the same schema=2 research database.
"""
import json
import time
from finresearch.contracts.loop_v2 import LoopLimits
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import MaterialNeed, ReadWindow
from finresearch.model.persistent_budget import PersistentBudgetGuard
from finresearch.storage.research_store_v2 import encoded, CommitConflict
from finresearch.storage.session_store import UnsafeResume


class ResearchStop(RuntimeError):
    """A known finite boundary; not an unknown external effect."""


class ResearchRunStore:
    """CAS-coordinated stage cursor, not a second facts or judgment ledger."""
    def __init__(self, session):
        self.session, self.store = session, session.store
        with self.store.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS research_run (id INTEGER PRIMARY KEY CHECK(id=1), digest TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS research_reply (id TEXT PRIMARY KEY, digest TEXT NOT NULL)")

    def load(self):
        with self.store.transaction() as conn:
            row = conn.execute("SELECT digest,payload FROM research_run WHERE id=1").fetchone()
        if row is None:
            return None
        data = json.loads(row[1])
        if stable_sha256(data) != row[0]:
            raise UnsafeResume("研究循环游标损坏")
        return data

    def save(self, state, *, previous):
        with self.store.transaction() as conn:
            self.store._mutable(conn, allow_draft=True)
            row = conn.execute("SELECT digest FROM research_run WHERE id=1").fetchone()
            expected = stable_sha256(previous) if previous is not None else None
            if (row[0] if row else None) != expected:
                raise CommitConflict("循环游标CAS冲突")
            if state["expected_revision"] != self.store._revision(conn):
                raise CommitConflict("保存循环状态时research revision变化")
            conn.execute("INSERT OR REPLACE INTO research_run VALUES(1,?,?)", (stable_sha256(state), encoded(state)))
            if state['phase']=='READ' and (previous is None or previous['phase']!='READ'):
                self.store._emit(conn, {"event": "RESEARCH_BATCH_PREPARED", "revision": self.store._revision(conn),
                    "round": state['round'], "batch": state['batch'], "work_item_id": state['active']['work_id']})
            if len(state.get('trace',[])) > len((previous or {}).get('trace',[])):
                self.store._emit(conn, {"event": "RESEARCH_BATCH_COMPLETED", "revision": self.store._revision(conn),
                    "round": state['round'], "batch": state['batch'],
                    "reason": 'CONTENT_CHANGED' if state['trace'][-1]['effective_content_changed'] else 'NO_CONTENT_CHANGE'})
            if state["phase"] == "WAITING_INPUT":
                conn.execute("UPDATE task SET status='WAITING_INPUT' WHERE id=1")
                conn.execute("UPDATE stage_status SET research='WAITING_INPUT' WHERE id=1")
                self.store._emit(conn,{"event":"STATUS_CHANGED","revision":self.store._revision(conn),"status":"WAITING_INPUT"})
            if state["phase"] == "STOPPED":
                conn.execute("UPDATE stage_status SET research=? WHERE id=1",(state["result"]["status"],))
                self.store._emit(conn,{"event":"RESEARCH_STOPPED","revision":self.store._revision(conn),
                    "round":state["round"],"batch":state["batch"],"reason":state["result"]["stop_reason"]})

    def invalidate(self, state, company):
        """New content makes all same-company judgments pending review, once.

        Facts stay unchanged; U1 propagates dependent invalidation. Saving the
        invalidation cursor in the same transaction prevents duplicate versions.
        """
        with self.store.transaction() as conn:
            self.store._mutable(conn)
            row = conn.execute("SELECT digest FROM research_run WHERE id=1").fetchone()
            if row[0] != stable_sha256(state) or state["expected_revision"] != self.store._revision(conn):
                raise CommitConflict("失效前游标/revision变化")
            updated = json.loads(encoded(state))
            if company not in updated["active"]["invalidated"]:
                view = self.store._view(conn)
                ids = {key for key,r in view.items() if r.lifecycle == "CURRENT" and r.payload.kind == "JUDGMENT" and r.payload.company_id == company}
                if ids:
                    revision = self.store._revision(conn) + 1
                    stale = self.store._invalidate(conn, view, ids, set(), revision)
                    conn.execute("UPDATE research_head SET revision=? WHERE id=1", (revision,))
                    self.store._emit(conn, {"event":"RESEARCH_INVALIDATED", "revision":revision, "stale":stale,
                        "round":state["round"], "batch":state["batch"], "reason":"新内容待公司级复核；并未判定支持或反驳"})
                updated["active"]["invalidated"].append(company)
            updated["expected_revision"] = self.store._revision(conn)
            conn.execute("UPDATE research_run SET digest=?,payload=? WHERE id=1", (stable_sha256(updated), encoded(updated)))
            return updated

    def check_read_revision(self, state):
        """A partial read may advance heads only through this batch's receipts."""
        return self._check_revision(state,state["active"]["request"]["new_signatures"],(),"本批回执之外")

    def check_initial_revision(self, state):
        """Admit only initial read receipts and the registered first analyses."""
        spec = self.store.task()["manifest"]["spec"]
        work_ids = tuple("first-analysis-"+c.replace(".","-") for c in spec["scope"]["companies"]) if spec else ()
        with self.store.transaction() as conn:
            signatures = [r[0] for r in conn.execute("SELECT signature FROM material_meter WHERE phase='INITIAL'")]
        if self.session.codec.quality:
            from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
            # Only preparation's persisted signatures are admitted; unrelated
            # incremental writes do not become legitimate initial work.
            prep = PreparationQueue.__new__(PreparationQueue)
            prep.store = self.store
            if self._has_preparation_table():
                prepared = prep.load()
                if prepared:
                    signatures.extend(prepared['signatures'])
        return self._check_revision(state,signatures,work_ids,"首轮工作项之外")

    def _has_preparation_table(self):
        with self.store.transaction() as conn:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_preparation' AND type='table'").fetchone() is not None

    def _check_revision(self,state,signatures,work_ids,label):
        base = state["expected_revision"]
        current = self.store.revision
        if current == base:
            return current
        from finresearch.workflow.candidates.context_repair_ingress import replacement_work
        work_ids = tuple(replacement_work(self.session, work) for work in work_ids)
        allowed = set()
        keys = [self.store.action_key("V2_MATERIAL_READ",{"signature":s}) for s in signatures]
        with self.store.transaction() as conn:
            for key in keys:
                row = conn.execute("SELECT payload,digest FROM action WHERE key=? AND status='DONE'",(key,)).fetchone()
                if row:
                    raw = json.loads(row[0])
                    if stable_sha256(raw) != row[1]:
                        raise UnsafeResume("取材回执损坏")
                    allowed.update(r["record_id"] for r in raw["records"])
            events = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM event")]
            revision = self.store._revision(conn)
        advances = [e for e in events if e.get("revision",0) > base and e["event"] in {"VERIFIED_INPUT_REGISTERED","ANALYSIS_ACCEPTED","RESEARCH_INVALIDATED"}]
        def admitted(event):
            return (event["event"] == "VERIFIED_INPUT_REGISTERED" and event["record_ref"]["record_id"] in allowed
                    or event["event"] == "ANALYSIS_ACCEPTED" and event["work_item_id"] in work_ids)
        if not advances or max(e["revision"] for e in advances) != revision or any(not admitted(e) for e in advances):
            raise CommitConflict("取材/停止出现"+label+"的revision，禁止隐式合并")
        return revision


class ResearchBudget(PersistentBudgetGuard):
    """S6 budget with one writer call/cost held inside each reservation txn."""
    def __init__(self, limits, directory):
        self.limits = limits
        config = {"provider":"OFFLINE_FIXTURE", "model":"DEVELOPMENT_REPLAY",
            "status":"OFFLINE_ENGINEERING_READY", "approved_external_data_scope":"OFFLINE_FIXTURE_NO_NETWORK",
            "maximum_total_calls":limits.maximum_total_model_calls,
            "maximum_attempts_per_probe":limits.maximum_total_model_calls, "online_probe_ids":["offline","offline_writer"],
            "currency_limit":str(limits.simulated_currency_limit), "currency":"OFFLINE_SIMULATED",
            "loop_limits":limits.model_dump(mode="json")}
        super().__init__(config, directory / "research_budget.sqlite")

    def assert_ready(self):
        """Offline adapter readiness; no fictitious credentials/token/LIVE flags."""
        if self.config["provider"] != "OFFLINE_FIXTURE" or self.config["model"] != "DEVELOPMENT_REPLAY" or stable_sha256(self.config) != self.config_sha:
            raise ValueError("离线预算身份/配置损坏，不授权任何LIVE客户端")
        LoopLimits.model_validate(self.config["loop_limits"])

    def reserve_call(self, probe_id, estimated_cost):
        def reserve():
            if probe_id != "offline":
                raise ValueError("作者额度须经停止结果与revision检查后领取")
            if self.total_calls + 1 > self.limits.maximum_total_model_calls - 1:
                raise ResearchStop("MODEL_CALL_LIMIT_WRITER_RESERVED")
            if self.reserved_cost + estimated_cost + self.limits.writer_reserved_cost > self.limits.simulated_currency_limit:
                raise ResearchStop("COST_LIMIT_WRITER_RESERVED")
            return super(PersistentBudgetGuard, self).reserve_call(probe_id, estimated_cost)
        return self._transaction(reserve)

    def reserve_writer_call(self, estimated_cost):
        """Claim the single offline writer allowance; no transport is invoked.

        U5 must still journal the returned reservation before sending and settle
        reliable receipts through the inherited persistent settlement API.
        """
        def reserve():
            if self.calls_by_probe["offline_writer"]:
                raise ResearchStop("WRITER_RESERVATION_ALREADY_USED")
            if not estimated_cost.is_finite() or estimated_cost < 0 or estimated_cost > self.limits.writer_reserved_cost:
                raise ValueError("作者估价须为有限非负数且不超过预留费用")
            return super(PersistentBudgetGuard,self).reserve_call("offline_writer",estimated_cost)
        return self._transaction(reserve)

    def snapshot(self):
        return self._transaction(lambda: self._payload())

    def _reserve_bound(self, probe_id, estimate, *, writer=False):
        if writer:
            if self.calls_by_probe['offline_writer'] or probe_id != 'offline_writer':
                raise ResearchStop('WRITER_RESERVATION_ALREADY_USED')
            if not estimate.is_finite() or estimate < 0 or estimate > self.limits.writer_reserved_cost:
                raise ValueError('作者预留不足')
        else:
            if probe_id != 'offline':
                raise ValueError('离线研究调用身份不匹配')
            if self.total_calls + 1 > self.limits.maximum_total_model_calls - 1:
                raise ResearchStop('MODEL_CALL_LIMIT_WRITER_RESERVED')
            if self.reserved_cost + estimate + self.limits.writer_reserved_cost > self.limits.simulated_currency_limit:
                raise ResearchStop('COST_LIMIT_WRITER_RESERVED')
        return super(PersistentBudgetGuard, self).reserve_call(probe_id, estimate)


class ResearchControl:
    def __init__(self, session, limits):
        self.session = session
        if session.runtime.live_enabled:
            from finresearch.contracts.live_v2 import LiveLoopLimits
            self.limits = LiveLoopLimits.model_validate(limits)
        else:
            self.limits = LoopLimits.model_validate(limits)
        bindings = [(session.runtime.writer_reserved_cost, self.limits.writer_reserved_cost)]
        if session.runtime.live_enabled:
            if session.runtime.currency_limit is not None:
                raise ValueError('本次真实授权为仅记录费用；不能隐式覆盖已冻结费用上限')
        else:
            bindings.append((session.runtime.currency_limit, self.limits.simulated_currency_limit))
        for configured, explicit in bindings:
            if configured is not None and configured != explicit:
                raise ValueError("离线包络不能覆盖已冻结金额")
        self.cursor = ResearchRunStore(session)
        state = self.cursor.load()
        digest = stable_sha256(self.limits.model_dump(mode="json"))
        if state is None:
            if session.store.work_ids():
                raise UnsafeResume("全任务预算须先于规划登记；已有未计量工作项需新任务")
            state = {"limits_sha256":digest, "started_at":time.time(), "phase":"FIRST_PASS",
                     "round":0, "batch":0, "no_progress_batches":0, "active":None,
                     "trace":[], "company_results":[], "fingerprints":{}, "attempted":[],
                     "expected_revision":session.store.revision, "result":None}
            self.cursor.save(state, previous=None)
        elif state["limits_sha256"] != digest:
            raise UnsafeResume("循环预算/时间包络变化，禁止重置")
        if session.runtime.live_enabled:
            from finresearch.workflow.orchestration.live_session import LiveResearchBudget
            self.budget = LiveResearchBudget(self.limits,session)
        else:
            self.budget = ResearchBudget(self.limits, session.directory)
        session.store.bind_budget(self.budget.config_sha)

    def time_snapshot(self):
        """Observe the original frozen clock; this does not grant execution."""
        state = self.cursor.load()
        elapsed = time.time() - state["started_at"]
        limit = self.limits.maximum_elapsed_seconds
        return {"elapsed_seconds": elapsed, "maximum_elapsed_seconds": limit,
                "remaining_seconds": max(0, limit - elapsed), "expired": elapsed >= limit}

    def check_time(self):
        if self.time_snapshot()["expired"]:
            raise ResearchStop("ELAPSED_TIME_LIMIT")

    def reserve_writer_call(self, expected_revision, estimated_cost):
        """Offline resource handoff after a completed, current research result."""
        state = self.cursor.load()
        self.session._check_inputs(allow_planning=True)
        if state["phase"] != "STOPPED" or state["result"]["status"] not in {"READY_FOR_WRITER","LIMITED_READY_FOR_WRITER"}:
            raise ValueError("研究尚无可交接作者的结果")
        if expected_revision != state["expected_revision"] or expected_revision != self.session.store.revision:
            raise CommitConflict("作者领取额度前研究revision已变化")
        self.check_time()
        return self.budget.reserve_writer_call(estimated_cost)


class ResearchRouter:
    def __init__(self, executor):
        self.executor, self.session = executor, executor.session

    def _windows(self, need):
        if need.kind != "EXTEND_EXCERPT":
            return ()
        record = self.session.store.current(need.locator_ref.record_id)
        if record.ref != need.locator_ref or record.payload.kind != "EVIDENCE" or not record.payload.locators:
            return ()
        loc = record.payload.locators[0]
        candidates = []
        for page in (loc.pdf_page, loc.pdf_page + 1, loc.pdf_page - 1):
            actual = self.executor.sources.by_page.get((loc.document_id,page))
            if actual is None or not actual.normalized_text.splitlines():
                continue
            end = len(actual.normalized_text.splitlines())
            if page == loc.pdf_page and loc.line_start == 1 and loc.line_end == end:
                continue
            candidates.append(ReadWindow(source_ref=need.locator_ref, pdf_page=page, line_start=1, line_end=end))
        return tuple(candidates[:self.executor.limits.maximum_pages_per_expansion])

    def compile(self, plan, raw_needs, attempted):
        """Validate all before action; choose <=2 new dependency-ready reads.

        Cached dependencies may be replayed but consume neither read/action
        nor model budget. Each original need and its reasons remain in trace.
        """
        needs = tuple(self.session.codec.need.model_validate(n) for n in raw_needs)
        scoped = tuple(n.model_copy(update={"local_id":"need-"+stable_sha256(n.model_dump(mode="json"))[:28]}) for n in needs)
        windows, unavailable = {}, []
        for n in scoped:
            if n.kind == "EXTEND_EXCERPT":
                if candidates := self._windows(n):
                    windows[n.local_id] = candidates
                else:
                    unavailable.append(n.local_id)
        scoped = tuple(n for n in scoped if n.local_id not in unavailable)
        if unavailable and not scoped:
            return {"status":"LIMITED", "reason":"NO_REGISTERED_EXPANSION", "original_needs":[n.model_dump(mode="json") for n in needs]}
        original, groups = self.executor._compile(plan.spec, scoped, windows)
        controls = [n for n in original if n.kind in {"HUMAN_REVIEW","CLARIFICATION"}]
        if controls:
            return {"status":"WAITING_INPUT", "reason":"RESEARCH_REVIEW_REQUIRED",
                    "original_needs":[n.model_dump(mode="json") for n in needs]}
        selected, signatures, selected_windows, deferred = [], [], {}, []
        used = self.session.store.material_usage()["incremental"]
        remaining = self.session.runtime.maximum_actions - used
        view = {r.ref.record_id:r for r in self.session.store.current_view() if r.lifecycle == "CURRENT"}
        def targets_conflict(need):
            targets = {r.record_id for r in need.target_refs}
            # Needs often target a GAP rather than its CONFLICT judgment.
            # Use registered links only; prose cannot raise tool priority.
            affected = {rid for key in targets if key in view and view[key].payload.kind == "GAP"
                        for rid in view[key].payload.affected_record_ids}
            return any(r.payload.kind == "JUDGMENT" and r.payload.company_id == need.company_id
                       and r.payload.status == "CONFLICT" and (key in targets or key in affected
                       or any(g.record_id in targets for g in r.payload.gap_refs)) for key,r in view.items())
        def priority(group):
            n = group[1][0]
            conflict = any(targets_conflict(g) for g in group[1])
            ranks = {"METRIC":0,"CALCULATION":1,"EXTEND_EXCERPT":2,"TEXT_EVIDENCE":3,"BACKGROUND":4}
            return (not conflict,not any(g.mandatory for g in group[1]), min(ranks[g.kind] for g in group[1]),group[0])
        for key, grouped, win in sorted(groups,key=priority):
            n = grouped[0]
            deps = self.executor._inputs(n.company_id,n.calculation_slot) if n.kind == "CALCULATION" else None
            if n.kind == "CALCULATION" and deps is None:
                deferred.append(n.local_id)
                continue
            sig = self.executor._signature(key,plan.spec,deps)
            if sig in attempted:
                continue
            with self.session.store.transaction() as conn:
                cached = conn.execute("SELECT 1 FROM material_meter WHERE signature=?",(sig,)).fetchone() is not None
            if cached:
                continue
            if len(signatures) >= min(remaining,self.session.runtime.maximum_actions_per_batch):
                deferred.append(n.local_id)
                continue
            signatures.append(sig)
            selected.extend(grouped)
            for g in grouped:
                if win:
                    selected_windows[g.local_id] = [w.model_dump(mode="json") for w in win]
        if not selected:
            return {"status":"LIMITED", "reason":"ACTION_LIMIT" if remaining <= 0 else "NO_ACTIONABLE_REGISTERED_READ",
                    "original_needs":[n.model_dump(mode="json") for n in needs]}
        return {"status":"READY", "needs":[n.model_dump(mode="json") for n in selected],
            **({"unavailable_expansions": unavailable} if unavailable else {}),
            "read_windows":selected_windows, "new_signatures":signatures, "deferred":deferred,
            "original_needs":[n.model_dump(mode="json") for n in needs]}

