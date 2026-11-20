"""U5 state in the same research SQLite DB; no second financial ledger."""
import json
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded, CommitConflict, EXECUTION_CONTRACT_REVISION
from finresearch.storage.session_store import UnsafeResume, Cancelled


class ArticleStoreV2:
    def __init__(self, session):
        self.session, self.store = session, session.store
        if session.codec.quality:
            with self.store.transaction() as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_artifact'").fetchone():
                    return  # Opening existing sealed artifacts is a read, not execution.
            session._check_inputs(allow_planning=True)
        with self.store.transaction() as conn:
            if self.store._task(conn)['manifest'].get('execution_contract_revision') not in {EXECUTION_CONTRACT_REVISION, 'unified_quality_1'}:
                return  # Historical raw reads do not add U5 tables to an old DB.
            conn.execute("CREATE TABLE IF NOT EXISTS article_artifact (name TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)")

    def get(self, name):
        with self.store.transaction() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_artifact'").fetchone():
                return None
            row = conn.execute("SELECT payload,digest FROM article_artifact WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        if stable_sha256(data) != row[1]:
            raise UnsafeResume("成文台账产物损坏")
        return data

    def resource_stop(self, reason):
        """Known pre-send budget refusal, distinct from unknown external work."""
        with self.store.transaction() as conn:
            self.check(conn)
            self._insert(conn, 'resource_stop', {'reason': reason, 'automatic_retry': False})
            conn.execute("UPDATE stage_status SET article='RESOURCE_STOPPED' WHERE id=1")
            self.store._emit(conn, {'event': 'ARTICLE_RESOURCE_STOPPED',
                'revision': self.store._revision(conn), 'reason': reason})

    @staticmethod
    def _insert(conn, name, value):
        digest = stable_sha256(value)
        row = conn.execute("SELECT digest FROM article_artifact WHERE name=?", (name,)).fetchone()
        if row and row[0] != digest:
            raise CommitConflict("成文产物不可覆盖")
        if row is None:
            conn.execute("INSERT INTO article_artifact VALUES(?,?,?)", (name, encoded(value), digest))

    def freeze(self, identity):
        with self.store.transaction() as conn:
            existing = conn.execute("SELECT payload FROM article_artifact WHERE name='freeze'").fetchone()
            if existing:
                if json.loads(existing[0]) != identity:
                    raise CommitConflict("冻结作者身份冲突")
                return
            self.store._mutable(conn)
            row = conn.execute("SELECT payload,digest FROM research_run WHERE id=1").fetchone()
            state = json.loads(row[0]) if row else None
            if not state or stable_sha256(state) != row[1] or state['phase'] != 'STOPPED' or state['result']['status'] not in {'READY_FOR_WRITER','LIMITED_READY_FOR_WRITER'}:
                raise CommitConflict("没有可靠合法停止结果")
            if state['expected_revision'] != identity['input_revision'] or self.store._revision(conn) != identity['input_revision']:
                raise CommitConflict("冻结作者前revision已变化")
            self._insert(conn, 'freeze', identity)
            conn.execute("UPDATE research_head SET frozen=1 WHERE id=1")
            conn.execute("UPDATE stage_status SET article='READY' WHERE id=1")
            self.store._emit(conn, {"event": "AUTHOR_FROZEN", "revision": self.store._revision(conn),
                "work_item_id": identity['work_item_id']})

    def check(self, conn):
        task = self.store._task(conn)
        if task['cancel_requested']:
            raise Cancelled("取消后不接受草稿或发布")
        if task['status'] in {'BLOCKED','FAILED','CANCELLED','COMPLETED','PARTIAL'}:
            raise UnsafeResume("当前生命周期不允许成文写入")
        row = conn.execute("SELECT payload,digest FROM article_artifact WHERE name='freeze'").fetchone()
        freeze = json.loads(row[0]) if row else None
        if not freeze or stable_sha256(freeze) != row[1] or freeze['input_revision'] != self.store._revision(conn):
            raise CommitConflict("冻结作者revision损坏或过期")
        if not conn.execute("SELECT frozen FROM research_head WHERE id=1").fetchone()[0]:
            raise CommitConflict("研究输入未冻结")
        from finresearch.workflow.writing.context_writer_repair_ingress import effective_freeze
        return effective_freeze(conn, freeze)

    def save(self, name, value, *, stage=None):
        with self.store.transaction() as conn:
            self.check(conn)
            existed = conn.execute("SELECT 1 FROM article_artifact WHERE name=?", (name,)).fetchone()
            self._insert(conn, name, value)
            if stage:
                conn.execute("UPDATE stage_status SET article=? WHERE id=1", (stage,))
            if not existed and name in {'draft','validation'}:
                self.store._emit(conn, {"event": 'ARTICLE_DRAFT_SAVED' if name=='draft' else 'ARTICLE_VALIDATION_SAVED',
                    "revision": self.store._revision(conn), "reason": stage})

    def fail(self, status, reason):
        # A writing failure never relabels/rolls back completed research.
        with self.store.transaction() as conn:
            if self.store._task(conn)['cancel_requested']:
                status = 'CANCELLED'
            if conn.execute("SELECT 1 FROM article_artifact WHERE name='publication'").fetchone():
                raise UnsafeResume('已发布任务不能改为写作失败')
            conn.execute("UPDATE stage_status SET article=?,publication='NOT_AVAILABLE' WHERE id=1", (status,))
            if not conn.execute("SELECT 1 FROM article_artifact WHERE name='failure'").fetchone():
                self._insert(conn, 'failure', {'status':status, 'reason':reason})
                self.store._emit(conn, {"event": "ARTICLE_FAILED", "revision": self.store._revision(conn), "reason": reason})

    def publish(self, value, *, partial):
        with self.store.transaction() as conn:
            freeze = self.check(conn)
            if value['manifest']['final_packet_sha256'] != freeze['packet_sha256']:
                raise CommitConflict("发布绑定了不同作者资料包")
            self._insert(conn, 'publication', value)
            conn.execute("UPDATE stage_status SET article='VALIDATED',publication='PUBLISHED' WHERE id=1")
            conn.execute("UPDATE task SET status=? WHERE id=1", ('PARTIAL' if partial else 'COMPLETED',))
            self.store._emit(conn, {"event": "ARTICLE_PUBLISHED", "revision": self.store._revision(conn),
                "work_item_id": freeze['work_item_id']})
