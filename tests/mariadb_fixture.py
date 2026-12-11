"""Per-test native InnoDB isolation, enabled only by the laboratory runner.

Every test receives a new randomly named schema and the runner's restricted
DML account. No application database is truncated, reused or converted.
"""
import contextlib
import os
import re
import secrets
import tempfile
import unittest
from pathlib import Path
from sunhill_nvr import database, native_schema
from sunhill_nvr.config import MariaDBTarget


def namespace(base, user):
    match = re.fullmatch(r'sunhill_test_([0-9a-f]{12})_features', base)
    if match is None or user != 'sunhill_lab_' + match.group(1):
        raise ValueError('native feature tests require the isolated runner namespace')
    return base + '_' + secrets.token_hex(4)


class NativeCase(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('SUNHILL_TEST_MARIADB_FEATURES_DATABASE')
        if not base:
            self.skipTest('requires native feature acceptance runner and disposable MariaDB')
        if os.geteuid() != 0:
            raise RuntimeError('native acceptance requires isolated root runner')
        # The runner has already checked that no Sunhill service is active.
        import mariadb
        user = os.environ['SUNHILL_TEST_MARIADB_FEATURES_APP_USER']
        name = namespace(base, user)
        password = os.environ['SUNHILL_TEST_MARIADB_FEATURES_APP_PASSWORD']
        socket = os.environ.get('SUNHILL_TEST_MARIADB_SOCKET', '/run/mysqld/mysqld.sock')
        def root(**kwargs):
            return mariadb.connect(unix_socket=socket, user='root', connect_timeout=3, **kwargs)
        def cleanup():
            # Never operate on a name that this test did not create.
            with contextlib.closing(root(autocommit=True)) as raw, contextlib.closing(raw.cursor()) as cur:
                try:cur.execute('REVOKE SELECT, INSERT, UPDATE, DELETE ON `'+name+"`.* FROM '"+user+"'@'localhost'")
                finally:cur.execute('DROP DATABASE `'+name+'`')
        with contextlib.closing(root(autocommit=True)) as raw, contextlib.closing(raw.cursor()) as cur:
            cur.execute('SELECT VERSION()')
            if 'MariaDB' not in cur.fetchone()[0]:raise RuntimeError('requires MariaDB')
            cur.execute('CREATE DATABASE `'+name+'`')
            # Register deletion even if provisioning subsequently fails. Grant
            # may fail; DROP is still restricted to the newly created schema.
            granted = [False]
            def remove():
                if granted[0]:cleanup()
                else:
                    with contextlib.closing(root(autocommit=True)) as c, contextlib.closing(c.cursor()) as q:
                        q.execute('DROP DATABASE `'+name+'`')
            self.addCleanup(remove)
            cur.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON `'+name+"`.* TO '"+user+"'@'localhost'")
            granted[0]=True
        with contextlib.closing(root(database=name, autocommit=False)) as raw:
            native_schema.create_empty(raw, name)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.lab_root=Path(temp.name)
        credential=self.lab_root/'password';credential.write_text(password);credential.chmod(0o600)
        self.target=MariaDBTarget(socket,name,user,str(credential))
        self.db=database.open_db(self.target);self.addCleanup(self.db.close)
