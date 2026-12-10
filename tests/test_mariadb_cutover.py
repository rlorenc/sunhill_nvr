import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import mariadb_cutover as cutover
from sunhill_nvr import config, database, security, archive, jobs
from sunhill_nvr.upgrade_system import SystemAdapter


@unittest.skipUnless(os.geteuid()==0,'root-owned offline deployment tests')
class CutoverTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);r=self.root
        self.config=r/'config.json';self.folder=r/'cutover'
        self.raw={'hostname':'nvr.local','database':str(r/'data.sqlite'),'archive':str(r/'media'/'archive'),
                  'staging':str(r/'media'/'staging'),'exports':str(r/'media'/'exports'),'archive_lock':str(r/'archive.lock'),
                  'activity_socket':str(r/'activity.sock'),'control_state':str(r/'control'),'timezone':'UTC','minimum_free':100,'free_buffer':100}
        self.config.write_text(json.dumps(self.raw));self.original=self.config.read_bytes()
        self.conn=Mock();self.report={'tables':49,'rows':7}
    def migrate(self,**kwargs):
        with patch.object(cutover,'root_connection',return_value=self.conn),patch.object(cutover,'check_capacity'),patch.object(cutover,'provision_account'),patch.object(cutover,'import_source',return_value=self.report),patch.object(cutover,'check_runtime'):
            return cutover.migrate(self.config,self.folder,os.getegid(),check_source=False,**kwargs)
    def test_select_only_after_verified_and_deployed(self):
        def pre(folder,target):
            self.assertEqual(self.config.read_bytes(),self.original)
            self.assertEqual(json.loads((folder/'state.json').read_text())['phase'],'verified')
            self.assertEqual(target.mariadb.database,'sunhill_nvr')
        self.assertEqual(self.migrate(before_select=pre),self.report)
        self.assertEqual(config.load(self.config).mariadb.database,'sunhill_nvr')
        self.assertEqual(json.loads((self.folder/'state.json').read_text())['phase'],'selected')
        self.assertEqual((self.folder/'sqlite-config.json').read_bytes(),self.original)
        self.assertEqual((self.root/'mariadb-password').stat().st_mode&0o777,0o640)
    def test_failure_does_not_select(self):
        def fail(*args):raise RuntimeError('interrupted')
        with self.assertRaisesRegex(RuntimeError,'interrupted'):self.migrate(before_select=fail)
        self.assertEqual(self.config.read_bytes(),self.original)
        self.assertEqual(json.loads((self.folder/'state.json').read_text())['phase'],'verified')
        with self.assertRaisesRegex(RuntimeError,'previous cutover journal'):self.migrate()
    def test_runtime_identity_failure_does_not_select(self):
        with self.assertRaisesRegex(RuntimeError,'cannot connect'):
            self.migrate(runtime_check=Mock(side_effect=RuntimeError('cannot connect')))
        self.assertEqual(self.config.read_bytes(),self.original)
    def test_source_modified_after_snapshot_is_rejected(self):
        source=Path(self.raw['database'])
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute('CREATE TABLE source(id INTEGER PRIMARY KEY, value TEXT)');db.execute("INSERT INTO source VALUES(1,'old')");db.commit()
        self.folder.mkdir(mode=0o700)
        cutover.prepare(source,self.folder/'snapshot');cutover.assert_unchanged(source,self.folder)
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute("UPDATE source SET value='new'");db.commit()
        with self.assertRaisesRegex(RuntimeError,'changed since snapshot'):cutover.assert_unchanged(source,self.folder)
    def test_capacity_checked_before_creating_journal(self):
        with patch.object(cutover,'root_connection',return_value=self.conn),patch.object(cutover,'check_capacity',side_effect=RuntimeError('insufficient free space')):
            with self.assertRaisesRegex(RuntimeError,'insufficient free space'):
                cutover.migrate(self.config,self.folder,os.getegid())
        self.assertFalse(self.folder.exists());self.assertEqual(self.config.read_bytes(),self.original)
    def test_incomplete_journal_fences_boot(self):
        from sunhill_nvr import recovery_units
        self.folder=self.root/'mariadb-cutover';self.folder.mkdir(mode=0o700)
        adapter=SimpleNamespace(state=self.root,_trusted_backup_directory=SystemAdapter._trusted_backup_directory,_read_trusted=SystemAdapter._read_trusted)
        cutover.write_state(self.folder,'verified')
        with self.assertRaisesRegex(Exception,'incomplete MariaDB cutover'):recovery_units.require_ready(adapter)
        cutover.write_state(self.folder,'selected');recovery_units.require_ready(adapter)
    def test_existing_database_not_reused(self):
        conn=Mock();cur=conn.cursor.return_value;cur.fetchone.return_value=('sunhill_nvr',)
        with self.assertRaisesRegex(RuntimeError,'already exists'):cutover.provision_account(conn,'a'*64)
        self.assertEqual(cur.execute.call_count,1)
    def test_deployment_recovery_follows_config_commit_point(self):
        root=self.root/'install';root.mkdir();versions=root/'releases';versions.mkdir();old=versions/'2.0.8';old.mkdir();new=versions/'2.1.0';new.mkdir()
        (new/'app').mkdir();(new/'app'/'code').write_text('new')
        recovery=root/'recovery';recovery.mkdir();(recovery/'app').mkdir();(recovery/'app'/'code').write_text('old')
        current=root/'current';current.symlink_to('releases/2.0.8')
        system=root/'system';system.mkdir();name='sunhill-test.service';(system/name).write_text('old unit')
        self.folder.mkdir(mode=0o700)
        cutover.atomic_write(self.folder/'sqlite-config.json',self.original)
        raw=dict(self.raw,mariadb={'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_nvr','user':'sunhill_nvr','password_file':str(self.root/'password')})
        after=json.dumps(raw).encode();cutover.atomic_write(self.folder/'mariadb-config.json',after)
        adapter=SimpleNamespace(current=current,config_file=self.config,system_dir=system,_managed_names=lambda:[name],_read_trusted=lambda p:p.read_bytes(),_replace=SystemAdapter._replace,_command=Mock())
        with patch.object(cutover.units,'render',return_value={name:'new unit'}):
            cutover.stage_deployment(adapter,self.folder,new,config.parse(raw))
        self.assertEqual(recovery.stat().st_mode & 0o777,0o755)
        self.assertEqual(current.resolve(),new);self.assertEqual((recovery/'app'/'code').read_text(),'new')
        self.assertFalse(cutover.recover_deployment(adapter,self.folder));self.assertEqual(current.resolve(),old)
        self.assertEqual((recovery/'app'/'code').read_text(),'old');self.assertEqual((system/name).read_text(),'old unit')
        cutover.apply_deployment(adapter,self.folder,select_new=True)
        self.config.write_bytes(after)
        with patch.object(cutover,'check_runtime'):
            self.assertTrue(cutover.recover_deployment(adapter,self.folder))
        self.assertEqual(current.resolve(),new);self.assertEqual(self.config.read_bytes(),after)
        self.assertEqual((system/name).read_text(),'new unit')

if __name__=='__main__':unittest.main()
