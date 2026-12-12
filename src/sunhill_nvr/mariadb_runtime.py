"""Native MariaDB runtime connection.

Only explicitly authored native SQL is accepted.
"""
from __future__ import annotations
import contextlib
import re
import threading
from itertools import groupby, islice
from decimal import Decimal

LOCK_DOMAINS = ('archive', 'export', 'backup', 'authorization')
STRICT_MODE = 'STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'


class ConnectionUnusable(RuntimeError):
    """The connection must be discarded; transaction outcome may be unknown."""


def error_number(error):
    return getattr(error, 'errno', None)


def is_contention(error):
    return error_number(error) in (1205, 1213)


def is_duplicate(error):
    return error_number(error) == 1062


class Result:
    """Tuple rows and matched-row counts, without live DML cursors."""
    def __init__(self, cursor):
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid
        self._cursor = cursor if cursor.description is not None else None
        if self._cursor is None:
            cursor.close()

    def close(self):
        cursor, self._cursor = self._cursor, None
        if cursor is not None:
            cursor.close()

    @staticmethod
    def _row(row):
        # MariaDB SUM(BIGINT) returns Decimal; exact integral values should
        # remain integers (including large byte counts), without precision loss.
        return tuple(int(v) if isinstance(v, Decimal) and v == v.to_integral_value() else v for v in row)

    def fetchone(self):
        if self._cursor is None:
            return None
        row = self._cursor.fetchone()
        if row is None:
            self.close()
            return None
        return self._row(row)

    def fetchall(self):
        if self._cursor is None:
            return []
        try:
            return [self._row(row) for row in self._cursor.fetchall()]
        finally:
            self.close()

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row

    def __del__(self):
        with contextlib.suppress(Exception):
            self.close()


class Connection:
    """One connection per thread, autocommit reads, explicit write transactions.

    DML outside a transaction starts one, when needed. No reconnect/replay after a failed commit: its outcome may be unknown.
    Caller must close and reconcile via durable keys before any retry.
    """
    dialect = 'mariadb'

    def __init__(self, raw):
        self._raw = raw
        self._thread = threading.get_ident()
        self._active = False
        self._closed = False
        self._broken = False
        self._domains = set()
        self._shared_domains = set()

    def _check(self):
        if threading.get_ident() != self._thread:
            raise RuntimeError('MariaDB connection is not transferable between threads')
        if self._closed:raise RuntimeError('MariaDB connection closed')
        if self._broken:raise ConnectionUnusable('MariaDB connection unusable; reconcile on a new connection')

    @property
    def in_transaction(self):
        return self._active

    def _query(self, sql, params=(), *, many=False):
        cursor = None
        try:
            cursor = self._raw.cursor(buffered=True)
            if many:
                cursor.executemany(sql, params)
            else:
                cursor.execute(sql, params)
            return Result(cursor)
        except BaseException as error:
            if cursor is not None:
                with contextlib.suppress(Exception):
                    cursor.close()
            if error_number(error) in (2006, 2013, 2055):
                self._broken = True
            # A deadlock rolls back the entire InnoDB transaction. A lock
            # timeout may do so depending on server policy. Force rollback
            # and disposal instead of continuing a possibly partial transaction.
            if is_contention(error):
                self._broken = True
            raise

    def begin(self):
        self._check()
        if self._active:
            raise RuntimeError('nested explicit transaction')
        try:
            self._raw.begin()
        except BaseException:
            self._broken=True
            raise
        self._active = True
        self._domains.clear()
        self._shared_domains.clear()

    def begin_snapshot(self):
        """One repeatable view for authorization and multi-query inventories."""
        self._check()
        if self._active:raise RuntimeError('nested explicit transaction')
        self._query('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ').close()
        self.begin()

    def lock(self, domain):
        self._check()
        if domain not in LOCK_DOMAINS or not self._active:
            raise RuntimeError('invalid transaction lock')
        if domain in self._domains:
            return
        if domain in self._shared_domains:
            raise RuntimeError('cannot upgrade shared transaction lock')
        # Locking read, not a named/session lock. The lock is released by
        # commit/rollback or disconnect, including crashes.
        result = self._query('SELECT name FROM sunhill_runtime_locks WHERE name=? FOR UPDATE', (domain,))
        try:
            if result.fetchone() != (domain,):
                raise RuntimeError('MariaDB runtime lock row missing')
        finally:
            result.close()
        self._domains.add(domain)

    def lock_shared(self, domain):
        """Permit independent archive publishers, not exclusive reconciliation.

        Shared locking reads conflict with existing domain writers. Only the
        archive protocol supports shared access; callers must serialize same
        camera changes separately, never promote a shared lock in place.
        """
        self._check()
        if domain!='archive' or not self._active:
            raise RuntimeError('invalid shared transaction lock')
        if domain in self._domains or domain in self._shared_domains:return
        result=self._query('SELECT name FROM sunhill_runtime_locks WHERE name=? LOCK IN SHARE MODE',(domain,))
        try:
            if result.fetchone()!=(domain,):raise RuntimeError('MariaDB runtime lock row missing')
        finally:result.close()
        self._shared_domains.add(domain)

    def execute(self, sql, params=()):
        self._check()
        word = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ''
        if word in ('INSERT', 'UPDATE', 'DELETE'):
            if not self._active:
                self.begin()
        elif word != 'SELECT':
            raise ValueError('unsupported runtime SQL; use explicit dialect/transaction API')
        elif re.search(r'\b(?:FOR\s+UPDATE|LOCK\s+IN\s+SHARE\s+MODE)\s*$',sql,re.I) and not self._active:
            raise RuntimeError('locking read requires a transaction')
        return self._query(sql, params)

    def select_cte(self, sql, params=()):
        """Trusted, application-authored read-only CTE (not a general SQL translator)."""
        self._check()
        if not sql.lstrip().upper().startswith('WITH DAY_CANDIDATES AS ('):
            raise ValueError('unsupported CTE')
        return self._query(sql, params)

    def executemany(self, sql, params):
        self._check()
        if sql.lstrip().split(None, 1)[0].upper() not in ('INSERT', 'UPDATE', 'DELETE'):
            raise ValueError('unsupported batch SQL')
        if not self._active:
            self.begin()
        # Connector/C infers binding types from the first row. Keep contiguous
        # compatible rows together, preserving order (including duplicate keys).
        # NULL, bool, exotic types and wide integers retain the scalar path.
        # Do not retry a partially executed native batch after any error.
        def signature(row):
            if not isinstance(row,(tuple,list)) or not row:return None
            if any(type(v) not in (str,bytes,int) or
                   (type(v) is int and not 0<=v<=2**31-1) for v in row):return None
            return tuple(type(v) for v in row)
        for kind,group in groupby(params,key=signature):
            if kind is None:
                for row in group:self._query(sql,row).close()
                continue
            while rows:=list(islice(group,64)):
                if len(rows)==1:self._query(sql,rows[0]).close()
                else:self._query(sql,rows,many=True).close()

    def commit(self):
        self._check()
        if self._active:
            try:
                self._raw.commit()
            except BaseException:
                self._broken = True
                raise
            self._active = False
            self._domains.clear()
            self._shared_domains.clear()

    def rollback(self):
        if self._closed or threading.get_ident() != self._thread:
            raise RuntimeError('invalid rollback')
        try:
            if self._active:
                self._raw.rollback()
        except BaseException:
            self._broken = True
            raise
        finally:
            self._active = False
            self._domains.clear()
            self._shared_domains.clear()

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, typ, value, trace):
        if typ is None:
            self.commit()
        else:
            # Preserve the original exception, including unknown commit outcome.
            with contextlib.suppress(Exception):
                self.rollback()
        return False

    def close(self):
        if not self._closed:
            self._closed = True
            self._raw.close()


def connect(*, unix_socket, user, password, database, lock_wait_seconds=5, read_only=False):
    """Experimental local socket entry point. Only the configured local MariaDB socket is accepted."""
    if not isinstance(unix_socket, str) or not unix_socket.startswith('/') or not re.fullmatch(r'[A-Za-z0-9_]{1,64}', database):
        raise ValueError('invalid local MariaDB configuration')
    if type(lock_wait_seconds) is not int or not 1 <= lock_wait_seconds <= 10:
        raise ValueError('invalid lock timeout')
    import mariadb
    from mariadb.constants import CLIENT
    raw = mariadb.connect(unix_socket=unix_socket, user=user, password=password, database=database,
                          autocommit=True, client_flag=CLIENT.FOUND_ROWS, connect_timeout=3)
    try:
        with contextlib.closing(raw.cursor()) as cursor:
            cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
            cursor.execute('SET SESSION innodb_lock_wait_timeout=?', (lock_wait_seconds,))
            cursor.execute('SET SESSION sql_mode=?', (STRICT_MODE,))
            cursor.execute('SET SESSION foreign_key_checks=1')
            if read_only:cursor.execute('SET SESSION TRANSACTION READ ONLY')
            cursor.execute('SELECT VERSION(), DATABASE()')
            version, selected = cursor.fetchone()
            if 'MariaDB' not in version or selected != database:
                raise RuntimeError('unexpected database server')
        return Connection(raw)
    except BaseException:
        raw.close()
        raise
