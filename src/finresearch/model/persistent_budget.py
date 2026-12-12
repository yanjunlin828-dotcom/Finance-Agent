"""S4 per-run budgets survive restarts and concurrent local attempts."""
from __future__ import annotations
from collections import Counter
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from finresearch.contracts import stable_sha256
from .probe_guard import LiveProbeGuard


class PersistentBudgetGuard(LiveProbeGuard):
    """Use one SQLite transaction for every reservation or settlement.

    Unknown usage keeps its reservation. This records conservatively estimated
    costs, not the supplier's actual billing ledger. Credentials are never stored.
    """
    def __init__(self, config: dict, path: Path) -> None:
        super().__init__(config)
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.config_sha = stable_sha256(config)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS budget (id INTEGER PRIMARY KEY CHECK(id=1), config_sha TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT config_sha,payload FROM budget WHERE id=1").fetchone()
            if row is None:
                conn.execute("INSERT INTO budget VALUES (1, ?, ?)", (self.config_sha, json.dumps(self._payload())))
                conn.commit()
            else:
                if row[0] != self.config_sha:
                    raise ValueError("预算配置不能在同一run内变更")
                self._restore(json.loads(row[1]))

    def _payload(self):
        return {"total_calls": self.total_calls, "calls_by_probe": dict(self.calls_by_probe),
                "reserved_cost": str(self.reserved_cost), "pending": {str(k): str(v) for k, v in self._pending.items()}}

    def _restore(self, payload):
        self.total_calls = payload["total_calls"]
        self.calls_by_probe = Counter(payload["calls_by_probe"])
        self.reserved_cost = Decimal(payload["reserved_cost"])
        self._pending = {int(k): Decimal(v) for k, v in payload["pending"].items()}

    def _transaction(self, callback):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT config_sha,payload FROM budget WHERE id=1").fetchone()
            if row[0] != self.config_sha:
                raise ValueError("预算配置已改变")
            self._restore(json.loads(row[1]))
            try:
                result = callback()
            except Exception:
                # Preserve a provider overrun recorded by settle_call. A failed
                # reservation has no side effect; it writes the unchanged state.
                conn.execute("UPDATE budget SET payload=? WHERE id=1", (json.dumps(self._payload()),))
                conn.commit()
                raise
            conn.execute("UPDATE budget SET payload=? WHERE id=1", (json.dumps(self._payload()),))
            conn.commit()
            return result

    def reserve_call(self, probe_id: str, estimated_cost: Decimal):
        return self._transaction(lambda: super(PersistentBudgetGuard, self).reserve_call(probe_id, estimated_cost))

    def settle_call(self, reservation: dict, actual_cost: Decimal | None):
        return self._transaction(lambda: super(PersistentBudgetGuard, self).settle_call(reservation, actual_cost))

    def _reserve_bound(self, probe_id, estimate, *, writer=False):
        if writer:
            raise ValueError('Writer requires a research budget')
        return super().reserve_call(probe_id, estimate)

    def bound_call(self, call_id, identity_sha256, estimate, *, probe_id, writer=False):
        """One task reservation per stable batch call, in the task budget DB.

        No other DB lock is held here. Existing APIs and old budget payloads
        retain their original interpretation; this table is created on opt-in.
        """
        if stable_sha256(self.config) != self.config_sha:
            raise ValueError('Task budget config changed')
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('CREATE TABLE IF NOT EXISTS batch_call (id TEXT PRIMARY KEY, identity TEXT NOT NULL, estimate TEXT NOT NULL, reservation TEXT NOT NULL, cost TEXT)')
            row = conn.execute('SELECT config_sha,payload FROM budget WHERE id=1').fetchone()
            if row[0] != self.config_sha:
                raise ValueError('Task budget identity changed')
            self._restore(json.loads(row[1]))
            saved = conn.execute('SELECT identity,estimate,reservation FROM batch_call WHERE id=?', (call_id,)).fetchone()
            if saved:
                if saved[:2] != (identity_sha256, str(estimate)):
                    raise ValueError('Bound task call identity changed')
                return json.loads(saved[2])
            reservation = self._reserve_bound(probe_id, estimate, writer=writer)
            conn.execute('INSERT INTO batch_call VALUES(?,?,?,?,NULL)',
                (call_id, identity_sha256, str(estimate), json.dumps(reservation)))
            conn.execute('UPDATE budget SET payload=? WHERE id=1', (json.dumps(self._payload()),))
            conn.commit()
            return reservation

    def settle_bound_call(self, call_id, identity_sha256, cost):
        """Unknown usage keeps pending. Reliable costs reconcile exactly once."""
        if cost is not None and (not cost.is_finite() or cost < 0):
            raise ValueError('Invalid settled cost')
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT config_sha,payload FROM budget WHERE id=1').fetchone()
            if row[0] != self.config_sha:
                raise ValueError('Task budget identity changed')
            self._restore(json.loads(row[1]))
            bound = conn.execute('SELECT identity,reservation,cost FROM batch_call WHERE id=?', (call_id,)).fetchone()
            if not bound or bound[0] != identity_sha256:
                raise ValueError('Missing bound task reservation')
            if bound[2] is not None:
                if cost is None or Decimal(bound[2]) != cost:
                    raise ValueError('Settled task cost cannot change')
                return
            reservation = json.loads(bound[1])
            key = reservation['total_calls']
            if key not in self._pending:
                raise ValueError('Bound reservation was settled outside its protocol')
            if cost is not None:
                self.reserved_cost += cost - self._pending.pop(key)
                conn.execute('UPDATE batch_call SET cost=? WHERE id=?', (str(cost), call_id))
                conn.execute('UPDATE budget SET payload=? WHERE id=1', (json.dumps(self._payload()),))
            conn.commit()

    def read_bound_call(self, call_id, identity_sha256):
        """Read the original reservation without creating or reserving anything."""
        from finresearch.storage.sqlite_uri import readonly_uri
        with closing(sqlite3.connect(readonly_uri(self.path), uri=True)) as conn:
            conn.execute('PRAGMA query_only=ON')
            row = conn.execute('SELECT identity,reservation FROM batch_call WHERE id=?', (call_id,)).fetchone()
        if row is None or row[0] != identity_sha256:
            raise ValueError('Missing bound task reservation')
        return json.loads(row[1])
