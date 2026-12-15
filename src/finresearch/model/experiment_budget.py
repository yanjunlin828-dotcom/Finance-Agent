"""C1 batch accounting. No HTTP, environment credentials or automatic resend.

One SQLite ledger owns batch reservations; task journals bind its stable call ID.
Uncertain effects retain their reservation. Sender decisions are deliberately
outside this accounting API, so adopting a reservation never authorizes a resend.
"""
from contextlib import closing, contextmanager
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from finresearch.contracts.context_quality_v2 import BatchPolicy
from finresearch.contracts.experiment import BatchAuthorization
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.local_paths import io_path


class BatchLimit(RuntimeError):
    pass


class ExperimentBudget:
    def __init__(self, path: Path, policy: BatchPolicy, *, _initialize=False):
        self.path = io_path(path)
        kind = BatchAuthorization if isinstance(policy, BatchAuthorization) or isinstance(policy, dict) and policy.get('schema_version') == 2 else BatchPolicy
        self.policy = kind.model_validate(policy)
        if isinstance(self.policy, BatchAuthorization) and self.path.resolve() != self.canonical_path(self.policy):
            raise ValueError('授权批次必须使用冻结目录中的唯一账本，禁止新attempt重置预算')
        if isinstance(self.policy, BatchAuthorization):
            marker = self.path.with_suffix('.policy.json')
            expected = self.policy.model_dump(mode='json')
            if not marker.is_file() or json.loads(marker.read_text(encoding='utf-8')) != expected:
                raise ValueError('批次冻结标记缺失或变化；不得自动新建或重置')
            if not _initialize:
                if not self.path.is_file():
                    raise ValueError('批次账本缺失；保留冻结标记，禁止重置费用')
                from finresearch.storage.sqlite_uri import readonly_uri
                with closing(sqlite3.connect(readonly_uri(self.path), uri=True)) as reader:
                    row = reader.execute('SELECT digest FROM batch WHERE id=1').fetchone()
                    if not row or row[0] != stable_sha256(expected):
                        raise ValueError('批次账本损坏或为空；禁止重置费用')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.policy.model_dump(mode='json')
        self.policy_sha256 = stable_sha256(payload)
        with self.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS batch (id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL, digest TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS reservation (call_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, identity TEXT NOT NULL, estimate TEXT NOT NULL, state TEXT NOT NULL, cost TEXT, outcome TEXT, outcome_seq INTEGER)')
            conn.execute('CREATE TABLE IF NOT EXISTS member (id TEXT PRIMARY KEY, kind TEXT NOT NULL, digest TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS call_result (call_id TEXT PRIMARY KEY, category TEXT, state TEXT NOT NULL, sequence INTEGER UNIQUE)')
            conn.execute('CREATE TABLE IF NOT EXISTS writer_hold (task_id TEXT PRIMARY KEY, identity TEXT NOT NULL, estimate TEXT NOT NULL, state TEXT NOT NULL, call_id TEXT UNIQUE, reason TEXT)')
            row = conn.execute('SELECT digest FROM batch WHERE id=1').fetchone()
            if row and row[0] != self.policy_sha256:
                raise ValueError('Batch policy cannot be replaced or reset')
            conn.execute('INSERT OR IGNORE INTO batch VALUES(1,?,?)',
                         (json.dumps(payload, sort_keys=True), self.policy_sha256))

    @staticmethod
    def canonical_path(policy):
        return io_path(policy.ledger_root) / (stable_sha256({'batch_id': policy.batch_id}) + '.sqlite')

    @classmethod
    def open(cls, policy):
        policy = BatchAuthorization.model_validate(policy)
        from finresearch.storage.session_store import task_lock
        path = cls.canonical_path(policy)
        with task_lock(path.with_suffix('.open.lock')):
            marker = path.with_suffix('.policy.json')
            new = not marker.exists()
            if new:
                if path.exists():
                    raise ValueError('已有账本缺少冻结标记；禁止自动补造授权')
                with marker.open('x', encoding='utf-8') as stream:
                    json.dump(policy.model_dump(mode='json'), stream, ensure_ascii=False, sort_keys=True)
                    stream.flush()
            return cls(path, policy, _initialize=new)

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _check(self, conn):
        row = conn.execute('SELECT policy,digest FROM batch WHERE id=1').fetchone()
        if (stable_sha256(self.policy.model_dump(mode='json')) != self.policy_sha256
                or row['digest'] != self.policy_sha256 or stable_sha256(json.loads(row['policy'])) != self.policy_sha256):
            raise ValueError('Batch policy digest mismatch')

    @staticmethod
    def _amount(value):
        amount = Decimal(value)
        if not amount.is_finite() or amount < 0:
            raise ValueError('Amount must be finite and nonnegative')
        return amount

    def _snapshot(self, conn):
        rows = list(conn.execute('SELECT rowid,* FROM reservation ORDER BY rowid'))
        known = sum((self._amount(r['cost']) for r in rows if r['cost'] is not None), Decimal(0))
        pending = sum((self._amount(r['estimate']) for r in rows if r['cost'] is None and r['state'] != 'RELEASED'), Decimal(0))
        failures = 0
        has_results = conn.execute("SELECT 1 FROM sqlite_master WHERE name='call_result'").fetchone()
        results = list(conn.execute('SELECT * FROM call_result ORDER BY sequence DESC')) if has_results else []
        classified = {r['call_id'] for r in results}
        for row in sorted((r for r in rows if r['outcome'] is not None and r['call_id'] not in classified), key=lambda r: r['outcome_seq'], reverse=True):
            if row['outcome'] == 'SUCCESS':
                break
            failures += 1
        if results:
            failures = 0
            for row in (r for r in results if r['state'] != 'PENDING'):
                if row['state'] == 'SUCCESS':
                    break
                failures += 1
        streaks = {}
        latest_category = None
        for row in results:
            if row['state'] == 'PENDING':
                continue
            if row['state'] == 'SUCCESS':
                break
            if latest_category is None:
                latest_category = row['category']
            if latest_category != row['category']:
                break
            streaks[latest_category] = streaks.get(latest_category, 0) + 1
        # Historical read-only diagnostics must not create this new table.
        holds = list(conn.execute('SELECT * FROM writer_hold ORDER BY task_id')) if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='writer_hold'").fetchone() else []
        active = [r for r in holds if r['state'] == 'ACTIVE']
        held = sum((self._amount(r['estimate']) for r in active), Decimal(0))
        calls = sum(r['state'] != 'RELEASED' for r in rows)
        return {'calls': calls, 'settled_estimate': str(known),
            'pending_reserve': str(pending), 'occupied': str(known + pending),
            'consecutive_failures': failures, 'mode': self.policy.mode,
            'amount_semantics': 'ESTIMATES_PLUS_UNKNOWN_RESERVES_NOT_INVOICE',
            'reservations': [dict(r) for r in rows],
            'failure_categories': streaks,
            'results': [dict(r) for r in results],
            'pending_validation': [r['call_id'] for r in results if r['state'] == 'PENDING'],
            'writer_holds': [dict(r) for r in holds], 'writer_reserved_cost': str(held),
            'writer_reserved_calls': len(active), 'committed_total': str(known + pending + held),
            'committed_calls': calls + len(active)}

    def ensure_writer_hold(self, task_id, identity, estimate, *, member_budget=None):
        """Reserve one future writer BEFORE research, never retrofit old calls.

        One batch transaction protects this hold from concurrent tasks. A hold
        is not a sent call or a supplier charge. CLOSED/CLAIMED cannot reset.
        """
        estimate = self._amount(estimate)
        with self.transaction() as conn:
            self._check(conn)
            return self._ensure_writer_hold(conn, task_id, identity, estimate, member_budget=member_budget)

    def _ensure_writer_hold(self, conn, task_id, identity, estimate, *, member_budget=None):
        digest = stable_sha256(identity)
        member = conn.execute('SELECT kind FROM member WHERE id=?', (task_id,)).fetchone()
        if member is None or member['kind'] != 'FULL_TASK':
            raise ValueError('Only a registered full research task may reserve its writer')
        old = conn.execute('SELECT * FROM writer_hold WHERE task_id=?', (task_id,)).fetchone()
        if old:
            if old['identity'] != digest or Decimal(old['estimate']) != estimate:
                raise ValueError('Frozen writer reservation cannot change')
            if old['state'] == 'CLOSED':
                raise BatchLimit('BATCH_WRITER_HOLD_CLOSED')
            self._member_budget(conn, task_id, member_budget)
            return dict(old)
        if conn.execute('SELECT 1 FROM reservation WHERE task_id=?', (task_id,)).fetchone():
            raise ValueError('Existing calls without a writer hold are read-only; no retroactive reservation')
        state = self._snapshot(conn)
        self._can_send(state)
        if Decimal(state['committed_total']) + estimate > self.policy.currency_limit:
            raise BatchLimit('BATCH_CURRENCY_LIMIT_WRITER_RESERVED')
        if state['committed_calls'] + 1 > self.policy.maximum_calls:
            raise BatchLimit('BATCH_CALL_LIMIT_WRITER_RESERVED')
        self._check_member_capacity(conn, task_id, added_cost=estimate, added_calls=1, expected=member_budget)
        conn.execute("INSERT INTO writer_hold VALUES(?,?,?,'ACTIVE',NULL,NULL)", (task_id, digest, str(estimate)))
        return dict(conn.execute('SELECT * FROM writer_hold WHERE task_id=?', (task_id,)).fetchone())

    def writer_readiness(self, task_id):
        """Read-only current resource state; not content/packet feasibility."""
        with self.transaction() as conn:
            self._check(conn)
            state = self._snapshot(conn)
            row = next((r for r in state['writer_holds'] if r['task_id'] == task_id), None)
            reserved = next((r for r in state['reservations'] if row and r['call_id'] == row['call_id']
                and r['state'] == 'RESERVED'), None)
            blockers = []
            try:
                self._can_send(state)
            except BatchLimit as exc:
                blockers.append(str(exc))
            if row is None or row['state'] != 'ACTIVE' and reserved is None:
                blockers.append('BATCH_WRITER_HOLD_' + (row['state'] if row else 'MISSING'))
            return {'available': not blockers, 'blockers': blockers,
                'hold_state': row['state'] if row else None,
                'reserved_cost': reserved['estimate'] if reserved else row['estimate'] if row and row['state'] == 'ACTIVE' else '0',
                'reserved_calls': int(reserved is not None or row is not None and row['state'] == 'ACTIVE'),
                'authority': 'BATCH_RESOURCES_NOT_WRITER_CONTENT_FEASIBILITY'}

    def check_research_capacity(self, task_id):
        with self.transaction() as conn:
            self._check(conn)
            state = self._snapshot(conn)
            self._can_send(state)
            row = next((r for r in state['writer_holds'] if r['task_id'] == task_id), None)
            if row is None or row['state'] != 'ACTIVE':
                raise BatchLimit('BATCH_WRITER_HOLD_NOT_ACTIVE')
            if state['committed_calls'] + 1 > self.policy.maximum_calls:
                raise BatchLimit('BATCH_CALL_LIMIT_WRITER_RESERVED')
            if Decimal(state['committed_total']) >= self.policy.currency_limit:
                raise BatchLimit('BATCH_CURRENCY_LIMIT_WRITER_RESERVED')

    def close_writer_hold(self, task_id, reason):
        """Coordinator proved research terminal and not eligible for a writer.

        Release only a future, never-claimed hold; actual/UNKNOWN reservations
        are untouched. Closing is irreversible, so another call cannot reset it.
        """
        with self.transaction() as conn:
            self._check(conn)
            conn.execute("UPDATE writer_hold SET state='CLOSED',reason=? WHERE task_id=? AND state='ACTIVE'",
                (reason, task_id))

    def register_member(self, member_id, kind, identity):
        """All attempts and stage experiments share this immutable batch ledger."""
        if kind not in {'FULL_TASK', 'STAGE_EXPERIMENT'} or not isinstance(self.policy, BatchAuthorization):
            raise ValueError('C1 member requires a frozen v2 batch and explicit kind')
        with self.transaction() as conn:
            self._check(conn)
            self._register_member(conn, member_id, kind, identity)

    def _register_member(self, conn, member_id, kind, identity):
        digest = stable_sha256(identity)
        row = conn.execute('SELECT kind,digest FROM member WHERE id=?', (member_id,)).fetchone()
        if row:
            if tuple(row) != (kind, digest):
                raise ValueError('Batch member identity cannot change')
            return
        limit = self.policy.maximum_full_tasks if kind == 'FULL_TASK' else self.policy.maximum_stage_experiments
        if conn.execute('SELECT COUNT(*) FROM member WHERE kind=?', (kind,)).fetchone()[0] >= limit:
            raise BatchLimit('BATCH_MEMBER_LIMIT')
        conn.execute('INSERT INTO member VALUES(?,?,?)', (member_id, kind, digest))

    def initialize_member_budget(self, identity, budget, *, writer_identity=None, writer_estimate=None):
        """Atomically register a new bounded member and its future writer.

        No default amount, new policy, retroactive limits or second ledger is
        created. A failed hold admission rolls back member registration too.
        """
        from finresearch.contracts.experiment import BatchMemberBudget
        budget = BatchMemberBudget.model_validate(budget)
        if (not isinstance(self.policy, BatchAuthorization)
                or budget.batch_policy_sha256 != self.policy_sha256
                or budget.member_identity_sha256 != stable_sha256(identity)
                or budget.currency_limit > self.policy.currency_limit
                or budget.maximum_calls > self.policy.maximum_calls):
            raise ValueError('Member budget must match its original batch and identity ceilings')
        full = budget.member_kind == 'FULL_TASK'
        if full != (writer_identity is not None and writer_estimate is not None):
            raise ValueError('Full members require a writer hold; stage members cannot create one')
        if not full and (writer_identity is not None or writer_estimate is not None):
            raise ValueError('Stage members cannot reserve a full-task writer')
        raw = budget.model_dump(mode='json')
        with self.transaction() as conn:
            self._check(conn)
            self._register_member(conn, budget.member_id, budget.member_kind, identity)
            conn.execute('CREATE TABLE IF NOT EXISTS member_budget (member_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
            old = conn.execute('SELECT payload,digest FROM member_budget WHERE member_id=?', (budget.member_id,)).fetchone()
            if old:
                if old['digest'] != stable_sha256(raw) or json.loads(old['payload']) != raw:
                    raise ValueError('Original member budget cannot change')
            else:
                called = conn.execute('SELECT 1 FROM reservation WHERE task_id=?', (budget.member_id,)).fetchone()
                held = conn.execute('SELECT 1 FROM writer_hold WHERE task_id=?', (budget.member_id,)).fetchone()
                stage = (conn.execute('SELECT 1 FROM stage_execution WHERE member_id=?', (budget.member_id,)).fetchone()
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='stage_execution'").fetchone() else None)
                if called or held or stage:
                    raise ValueError('Existing execution cannot retrofit or recreate a member budget')
                conn.execute('INSERT INTO member_budget VALUES(?,?,?)',
                    (budget.member_id, json.dumps(raw, ensure_ascii=False, sort_keys=True), stable_sha256(raw)))
            self._check_member_capacity(conn, budget.member_id, expected=budget)
            if full:
                self._ensure_writer_hold(conn, budget.member_id, writer_identity,
                    self._amount(writer_estimate), member_budget=budget)
        return budget

    def _member_budget(self, conn, member_id, expected=None):
        from finresearch.contracts.experiment import BatchMemberBudget
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='member_budget'").fetchone()
        row = conn.execute('SELECT payload,digest FROM member_budget WHERE member_id=?', (member_id,)).fetchone() if exists else None
        if row is None:
            if expected is not None:
                raise ValueError('Original member budget missing; do not recreate it')
            return None  # Legacy/default members keep their original semantics.
        value = json.loads(row['payload'])
        budget = BatchMemberBudget.model_validate(value)
        member = conn.execute('SELECT kind,digest FROM member WHERE id=?', (member_id,)).fetchone()
        if (stable_sha256(value) != row['digest'] or budget.member_id != member_id
                or budget.batch_policy_sha256 != self.policy_sha256 or member is None
                or tuple(member) != (budget.member_kind, budget.member_identity_sha256)
                or expected is not None and budget != BatchMemberBudget.model_validate(expected)):
            raise ValueError('Original member budget identity or digest differs')
        return budget

    def member_budget(self, member_id):
        with self.transaction() as conn:
            self._check(conn)
            return self._member_budget(conn, member_id)

    def _check_member_capacity(self, conn, member_id, *, added_cost=Decimal(0), added_calls=0, expected=None):
        budget = self._member_budget(conn, member_id, expected)
        if budget is None:
            return
        rows = conn.execute('SELECT estimate,cost,state FROM reservation WHERE task_id=?', (member_id,)).fetchall()
        cost = sum((self._amount(r['cost'] if r['cost'] is not None else r['estimate'])
                    for r in rows if r['state'] != 'RELEASED'), Decimal(0))
        calls = sum(r['state'] != 'RELEASED' for r in rows)
        hold = conn.execute("SELECT estimate FROM writer_hold WHERE task_id=? AND state='ACTIVE'", (member_id,)).fetchone()
        if hold:
            cost += self._amount(hold['estimate'])
            calls += 1
        if cost + added_cost > budget.currency_limit:
            raise BatchLimit('MEMBER_CURRENCY_LIMIT')
        if calls + added_calls > budget.maximum_calls:
            raise BatchLimit('MEMBER_CALL_LIMIT')

    def bind_stage_execution(self, member_id, stage_identity, binding):
        """C6: one immutable execution directory/input per frozen stage member.

        Separate from the C1 preparation identity; copying a stage file or DB
        must not create another call with a fresh task budget under that member.
        """
        digest = stable_sha256(binding)
        with self.transaction() as conn:
            self._check(conn)
            member = conn.execute('SELECT kind,digest FROM member WHERE id=?', (member_id,)).fetchone()
            if member is None or tuple(member) != ('STAGE_EXPERIMENT', stable_sha256(stage_identity)):
                raise ValueError('C6 execution requires the original frozen stage member')
            conn.execute('CREATE TABLE IF NOT EXISTS stage_execution (member_id TEXT PRIMARY KEY, digest TEXT NOT NULL)')
            row = conn.execute('SELECT digest FROM stage_execution WHERE member_id=?', (member_id,)).fetchone()
            if row is not None and row[0] != digest:
                raise ValueError('C6 stage directory/actual input/limits cannot change or reset')
            conn.execute('INSERT OR IGNORE INTO stage_execution VALUES(?,?)', (member_id, digest))

    def stage_initialization(self, member_id, binding, *, new_execution, database_exists, ready=False):
        """C6 initialization fence in the original, non-resettable batch DB.

        READY is irreversible. Only a newly fenced, provably uncalled stage
        may recreate a DB that never reached initialization completion. Legacy
        stages without this fence cannot use it to replace a missing ledger.
        The caller holds the stage OS lock and verifies the directory contents.
        """
        digest = stable_sha256(binding)
        task_id = binding.get('reservation_member_id', 'c6-' + binding['stage']['stage_id'][:32])
        if 'reservation_member_id' in binding and task_id != member_id:
            raise ValueError('Stage reservation owner must be its original member')
        with self.transaction() as conn:
            self._check(conn)
            original = conn.execute('SELECT digest FROM stage_execution WHERE member_id=?', (member_id,)).fetchone()
            if original is None or original[0] != digest:
                raise ValueError('C6初始化须绑定原执行身份')
            conn.execute('CREATE TABLE IF NOT EXISTS stage_initialization (member_id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL)')
            row = conn.execute('SELECT digest,state FROM stage_initialization WHERE member_id=?', (member_id,)).fetchone()
            if row is not None and (row[0] != digest or row[1] not in {'INITIALIZING', 'READY'}):
                raise ValueError('C6初始化围栏身份或状态损坏')
            reserved = conn.execute('SELECT 1 FROM reservation WHERE task_id=? LIMIT 1', (task_id,)).fetchone()
            if not database_exists and (ready or reserved or row is not None and row[1] == 'READY'
                    or row is None and not new_execution):
                raise ValueError('C6阶段账本缺失，禁止重置原调用/费用或旧初始化')
            if row is None:
                # An existing legacy DB is conservatively treated as READY.
                state = 'INITIALIZING' if new_execution else 'READY'
                conn.execute('INSERT INTO stage_initialization VALUES(?,?,?)', (member_id, digest, state))
            if ready:
                conn.execute("UPDATE stage_initialization SET state='READY' WHERE member_id=?", (member_id,))

    def _can_send(self, state):
        if Decimal(state.get('committed_total', state['occupied'])) > self.policy.currency_limit:
            raise BatchLimit('BATCH_OVERRUN')
        if state.get('committed_calls', state['calls']) > self.policy.maximum_calls:
            raise BatchLimit('BATCH_CALL_OVERRUN')
        if state['consecutive_failures'] >= self.policy.maximum_consecutive_failures:
            raise BatchLimit('BATCH_FAILURE_LIMIT')
        if isinstance(self.policy, BatchAuthorization):
            if state['pending_validation']:
                raise BatchLimit('BATCH_VALIDATION_PENDING')
            for category, count in state['failure_categories'].items():
                if count >= self.policy.failure_limits.get(category, self.policy.maximum_consecutive_failures):
                    raise BatchLimit('BATCH_FAILURE_CATEGORY:' + category)

    def begin_validation(self, call_id):
        with self.transaction() as conn:
            self._check(conn)
            row = conn.execute('SELECT state FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if not row or row['state'] not in {'SEND_INTENT', 'SETTLED', 'UNKNOWN'}:
                raise ValueError('Validation requires a claimed call')
            conn.execute("INSERT OR IGNORE INTO call_result VALUES(?,NULL,'PENDING',NULL)", (call_id,))

    def record_result(self, call_id, category=None):
        from typing import get_args
        from finresearch.contracts.experiment import FailureCategory
        if category is not None and category not in get_args(FailureCategory):
            raise ValueError('Unknown failure category')
        with self.transaction() as conn:
            self._check(conn)
            reservation = conn.execute('SELECT state,outcome FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if (reservation is None or reservation['state'] not in {'SETTLED', 'UNKNOWN'}
                    or reservation['outcome'] is None):
                raise ValueError('Result requires a claimed and reconciled call')
            if category is None and reservation['outcome'] != 'SUCCESS':
                raise ValueError('Success requires a reliable response, never an UNKNOWN effect')
            row = conn.execute('SELECT * FROM call_result WHERE call_id=?', (call_id,)).fetchone()
            state = 'SUCCESS' if category is None else 'FAILED'
            if row and row['state'] != 'PENDING':
                if (row['state'], row['category']) != (state, category):
                    raise ValueError('Frozen call result cannot change')
                return
            sequence = conn.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM call_result').fetchone()[0]
            conn.execute('INSERT OR REPLACE INTO call_result VALUES(?,?,?,?)', (call_id, category, state, sequence))

    def snapshot(self):
        with self.transaction() as conn:
            self._check(conn)
            return self._snapshot(conn)

    def reserve(self, call_id, task_id, identity, estimate, *, writer=False, member_budget=None):
        estimate = self._amount(estimate)
        identity_sha = stable_sha256(identity)
        with self.transaction() as conn:
            self._check(conn)
            old = conn.execute('SELECT * FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if old:
                if (old['task_id'], old['identity'], old['estimate']) != (task_id, identity_sha, str(estimate)):
                    raise ValueError('Call ID reused with different task, identity or estimate')
                self._member_budget(conn, task_id, member_budget)
                return dict(old)  # accounting adoption only, never send authority
            state = self._snapshot(conn)
            p = self.policy
            if p.currency_limit is None or p.maximum_calls is None or p.maximum_consecutive_failures is None:
                raise BatchLimit('BATCH_NOT_CONFIGURED')
            self._can_send(state)
            hold = conn.execute('SELECT * FROM writer_hold WHERE task_id=?', (task_id,)).fetchone()
            if hold is not None and hold['state'] != 'ACTIVE':
                raise BatchLimit('BATCH_WRITER_HOLD_NOT_ACTIVE')
            if writer and hold is not None and estimate > Decimal(hold['estimate']):
                raise BatchLimit('BATCH_WRITER_RESERVE_INSUFFICIENT')
            credit = Decimal(hold['estimate']) if writer and hold is not None else Decimal(0)
            slot = int(writer and hold is not None)
            if Decimal(state['committed_total']) - credit + estimate > p.currency_limit:
                raise BatchLimit('BATCH_CURRENCY_LIMIT')
            if state['committed_calls'] - slot + 1 > p.maximum_calls:
                raise BatchLimit('BATCH_CALL_LIMIT')
            if state['consecutive_failures'] >= p.maximum_consecutive_failures:
                raise BatchLimit('BATCH_FAILURE_LIMIT')
            self._check_member_capacity(conn, task_id, added_cost=estimate-credit,
                added_calls=1-slot, expected=member_budget)
            conn.execute("INSERT INTO reservation VALUES(?,?,?,?,'RESERVED',NULL,NULL,NULL)",
                         (call_id, task_id, identity_sha, str(estimate)))
            if slot:
                conn.execute("UPDATE writer_hold SET state='CLAIMED',call_id=? WHERE task_id=?", (call_id, task_id))
            return dict(conn.execute('SELECT * FROM reservation WHERE call_id=?', (call_id,)).fetchone())

    def bind_and_mark_send_intent(self, call_id, task_id, identity, *, member_budget=None):
        """Atomic one-time claim. A second claim must not send, even after crash."""
        with self.transaction() as conn:
            self._check(conn)
            row = conn.execute('SELECT * FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if row is None or row['task_id'] != task_id or row['identity'] != stable_sha256(identity):
                raise ValueError('Task journal is not bound to this reservation')
            if row['state'] != 'RESERVED':
                raise BatchLimit('SEND_ALREADY_CLAIMED_OR_CLOSED')
            # A provider overrun or late failure may close the batch after reserve.
            current = self._snapshot(conn)
            self._can_send(current)
            self._check_member_capacity(conn, task_id, expected=member_budget)
            conn.execute("UPDATE reservation SET state='SEND_INTENT' WHERE call_id=?", (call_id,))
            if isinstance(self.policy, BatchAuthorization):
                # Freeze the pending result in the SAME batch transaction as
                # send intent. Exit between settlement and business validation
                # cannot let a new attempt bypass the failure stop policy.
                conn.execute("INSERT OR IGNORE INTO call_result VALUES(?,NULL,'PENDING',NULL)", (call_id,))

    def settle(self, call_id, cost, *, outcome):
        if outcome not in {'SUCCESS', 'FAILED', 'UNKNOWN'}:
            raise ValueError('Unknown settlement outcome')
        cost = None if cost is None else self._amount(cost)
        with self.transaction() as conn:
            self._check(conn)
            row = conn.execute('SELECT * FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if row is None or row['state'] not in {'SEND_INTENT', 'SETTLED', 'UNKNOWN'}:
                raise ValueError('Only a claimed call can settle')
            if row['cost'] is not None:
                if cost is None or Decimal(row['cost']) != cost or row['outcome'] != outcome:
                    raise ValueError('Reliable settlement cannot be overwritten')
                return
            if row['outcome'] is not None and row['outcome'] != outcome:
                raise ValueError('Recorded outcome cannot be reclassified automatically')
            sequence = row['outcome_seq'] or conn.execute('SELECT COALESCE(MAX(outcome_seq),0)+1 FROM reservation').fetchone()[0]
            conn.execute('UPDATE reservation SET state=?,cost=?,outcome=?,outcome_seq=? WHERE call_id=?',
                ('UNKNOWN' if cost is None else 'SETTLED', None if cost is None else str(cost), outcome, sequence, call_id))

    def release_unsent(self, call_id):
        """Only RESERVED proves no send intent; UNKNOWN/cancel never refunds."""
        with self.transaction() as conn:
            self._check(conn)
            row = conn.execute('SELECT state FROM reservation WHERE call_id=?', (call_id,)).fetchone()
            if row is None or row['state'] not in {'RESERVED', 'RELEASED'}:
                raise BatchLimit('CANNOT_RELEASE_POSSIBLY_SENT_CALL')
            conn.execute("UPDATE reservation SET state='RELEASED' WHERE call_id=?", (call_id,))
