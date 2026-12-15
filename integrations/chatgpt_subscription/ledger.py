"""Per-task external send journal, separate from the unchanged research ledger."""
from contextlib import closing, contextmanager
import json
import sqlite3
import time

from finresearch.storage.local_paths import io_path
from finresearch.storage.sqlite_uri import readonly_uri

from .contracts import IntegrationError, encoded, digest, utc_now, write_json


class Ledger:
    @classmethod
    def restore_binding_export(cls,directory,expected_binding):
        """Restore only an export from matching original SQLite authority.

        This never creates tables, changes a counter or accepts caller-supplied
        authority in place of an existing database.
        """
        directory=io_path(directory);database=directory/'execution.sqlite'
        if not database.is_file():raise IntegrationError('ORIGINAL_SUBSCRIPTION_AUTHORITY_MISSING_NO_RESET')
        try:
            with closing(sqlite3.connect(readonly_uri(database), uri=True)) as conn:
                conn.execute('PRAGMA query_only=ON');conn.row_factory=sqlite3.Row
                authority=conn.execute('SELECT * FROM authority WHERE id=1').fetchone()
                if (authority is None or authority['digest']!=digest(expected_binding)
                        or json.loads(authority['binding'])!=expected_binding
                        or authority['started']!=expected_binding['created_epoch']):
                    raise IntegrationError('ORIGINAL_SQLITE_BINDING_INVALID')
                rows=list(conn.execute('SELECT * FROM call'))
                if authority['claimed']!=len(rows):raise IntegrationError('CALL_HISTORY_MISSING_NO_RESET')
                for row in rows:
                    if (digest(json.loads(row['request']))!=row['request_digest']
                            or row['receipt'] is not None and digest(json.loads(row['receipt']))!=row['receipt_digest']):
                        raise IntegrationError('CALL_JOURNAL_CORRUPTED')
        except (sqlite3.DatabaseError,ValueError,KeyError,IndexError):
            raise IntegrationError('ORIGINAL_SQLITE_BINDING_INVALID') from None
        write_json(directory/'binding.json',expected_binding,immutable=True)

    def __init__(self, directory, binding, *, create=False):
        self.directory = io_path(directory)
        self.path = self.directory / 'execution.sqlite'
        self.binding = binding
        if create:
            self.directory.mkdir(parents=True, exist_ok=False)
            with self.transaction() as conn:
                conn.execute('CREATE TABLE authority (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT NOT NULL, digest TEXT NOT NULL, started REAL NOT NULL, stop TEXT, claimed INTEGER NOT NULL)')
                conn.execute('CREATE TABLE call (id TEXT PRIMARY KEY, role TEXT NOT NULL, request TEXT NOT NULL, request_digest TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT, receipt_digest TEXT, created TEXT NOT NULL)')
                conn.execute('INSERT INTO authority VALUES(1,?,?,?,NULL,0)',
                    (encoded(binding),digest(binding),binding.get('created_epoch',time.time())))
            write_json(self.directory/'binding.json', binding, immutable=True)
        if not self.path.is_file() or not (self.directory/'binding.json').is_file():
            raise IntegrationError('ORIGINAL_SUBSCRIPTION_AUTHORITY_MISSING_NO_RESET')
        with self.connection(readonly=True) as conn:
            row = conn.execute('SELECT binding,digest FROM authority WHERE id=1').fetchone()
            if (row is None or row['digest'] != digest(binding) or json.loads(row['binding']) != binding
                    or json.loads((self.directory/'binding.json').read_text('utf8')) != binding):
                raise IntegrationError('SUBSCRIPTION_BINDING_CHANGED')

    @contextmanager
    def connection(self, *, readonly=False):
        conn = sqlite3.connect(readonly_uri(self.path) if readonly else str(self.path), uri=readonly, timeout=10)
        conn.row_factory = sqlite3.Row
        if readonly:
            conn.execute('PRAGMA query_only=ON')
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        with self.connection() as conn:
            try:
                conn.execute('BEGIN IMMEDIATE')
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def row(self, identifier):
        with self.connection(readonly=True) as conn:
            row = conn.execute('SELECT * FROM call WHERE id=?',(identifier,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            if digest(json.loads(result['request'])) != result['request_digest']:
                raise IntegrationError('REQUEST_JOURNAL_CORRUPTED')
            if result['receipt'] is not None and digest(json.loads(result['receipt'])) != result['receipt_digest']:
                raise IntegrationError('RECEIPT_JOURNAL_CORRUPTED')
            return result

    def snapshot(self):
        with self.connection(readonly=True) as conn:
            authority = conn.execute('SELECT * FROM authority WHERE id=1').fetchone()
            if (authority is None or authority['digest']!=digest(self.binding)
                    or json.loads(authority['binding'])!=self.binding
                    or authority['started']!=self.binding.get('created_epoch',authority['started'])):
                raise IntegrationError('ORIGINAL_SUBSCRIPTION_AUTHORITY_CHANGED')
            rows = [dict(r) for r in conn.execute('SELECT * FROM call ORDER BY created,id')]
        if authority['claimed']!=len(rows):raise IntegrationError('CALL_HISTORY_MISSING_NO_RESET')
        for row in rows:
            if (digest(json.loads(row['request']))!=row['request_digest']
                    or row['receipt'] is not None and digest(json.loads(row['receipt']))!=row['receipt_digest']):
                raise IntegrationError('CALL_JOURNAL_CORRUPTED')
        consumed = len(rows)
        writer_used = any(r['role']=='WRITER' for r in rows)
        policy = self.binding['policy']
        writer_hold = policy['purpose']=='RESEARCH' and not writer_used and authority['stop'] is None
        usage = []
        for row in rows:
            if row['receipt']:
                receipt = json.loads(row['receipt'])
                usage.append(receipt.get('usage'))
                if self.binding['config'].get('service_tier') and receipt.get('response'):
                    tier = receipt['response'].get('service_tier')
                    row['response_tier'] = tier if tier in ('priority', 'fast', 'default', 'standard') else None
            for name in ('receipt','request','request_digest','receipt_digest','created'):row.pop(name)
        return {'calls': consumed, 'maximum_calls': policy['maximum_calls'], 'writer_reserved_calls':int(writer_hold),
            'started_epoch':authority['started'], 'stop':authority['stop'], 'calls_by_state':rows,
            'known_usage':usage, 'cost_usd':None, 'billing_basis':'CHATGPT_PLAN_OR_USER_ALLOWED_CREDITS_NOT_USD_INVOICE',
            'account_quota_reserved':False, 'server_output_token_limit':None}

    def check_capacity(self, role):
        state = self.snapshot()
        policy = self.binding['policy']
        if policy['purpose'] == 'PLANNING_EVALUATION' and role != 'PLANNER':
            raise IntegrationError('PLANNING_EVALUATION_ONLY_AUTHORIZES_PLANNER')
        if state['stop']:
            raise IntegrationError('SUBSCRIPTION_STOPPED_' + state['stop'])
        if time.time() >= state['started_epoch'] + policy['maximum_elapsed_seconds']:
            raise IntegrationError('SUBSCRIPTION_ELAPSED_TIME_LIMIT')
        if state['calls'] + (0 if role=='WRITER' else state['writer_reserved_calls']) >= policy['maximum_calls']:
            raise IntegrationError('SUBSCRIPTION_CALL_LIMIT_OR_WRITER_HOLD')

    def intent(self, identifier, role, request):
        self.check_capacity(role)
        with self.transaction() as conn:
            # The provider's exclusive task lock covers the capacity check too.
            if conn.execute('SELECT 1 FROM call WHERE id=?',(identifier,)).fetchone():
                raise IntegrationError('REQUEST_ALREADY_JOURNALED')
            conn.execute('INSERT INTO call VALUES(?,?,?,?,?,NULL,NULL,?)',
                (identifier,role,encoded(request),digest(request),'SEND_INTENT',utc_now()))
            conn.execute('UPDATE authority SET claimed=claimed+1 WHERE id=1')
        write_json(self.directory/'requests'/(identifier+'.json'), request, immutable=True)

    def receipt(self, identifier, value, *, state='RECEIPT_COMPLETE'):
        with self.transaction() as conn:
            row=conn.execute('SELECT state,receipt FROM call WHERE id=?',(identifier,)).fetchone()
            if row is None or row['state']!='SEND_INTENT' or row['receipt'] is not None:
                raise IntegrationError('CALL_CANNOT_RECEIVE_NEW_RECEIPT')
            conn.execute('UPDATE call SET state=?,receipt=?,receipt_digest=? WHERE id=?',
                (state,encoded(value),digest(value),identifier))
        self.export_receipt(identifier)

    def export_receipt(self, identifier):
        row=self.row(identifier)
        if row is None or row['receipt'] is None:
            raise IntegrationError('NO_RELIABLE_RECEIPT_TO_EXPORT')
        folder='receipts' if row['state'] not in ('FAILED_RESPONSE','UNKNOWN') else 'partial'
        write_json(self.directory/folder/(identifier+'.json'),json.loads(row['receipt']),immutable=True)

    def transition(self, identifier, old, new):
        with self.transaction() as conn:
            count=conn.execute('UPDATE call SET state=? WHERE id=? AND state=?',(new,identifier,old)).rowcount
            if count!=1:
                raise IntegrationError('CALL_STATE_CONFLICT')

    def stop(self, code):
        with self.transaction() as conn:
            old=conn.execute('SELECT stop FROM authority WHERE id=1').fetchone()[0]
            if old is None:
                conn.execute('UPDATE authority SET stop=? WHERE id=1',(code,))
