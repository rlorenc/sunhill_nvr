import json
import os
import tempfile
import threading
import time
import unittest
from dataclasses import asdict,replace
from pathlib import Path
from unittest.mock import Mock,patch
from sunhill_nvr import config,database,cli,recorder_control,units,upgrade_database,sql_dialect,mariadb_snapshot


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);p=self.root
        self.secret=p/'secret';self.secret.write_text('private-password\n');self.secret.chmod(0o600)
        self.raw={'hostname':'nvr.example.org','database':str(p/'data'/'state'),'archive':str(p/'disk'/'archive'),
                  'staging':str(p/'disk'/'staging'),'exports':str(p/'exports'),'archive_lock':str(p/'lock'),
                  'activity_socket':'/run/sunhill-test/activity.sock','control_state':str(p/'control'),'timezone':'Europe/Warsaw',
                  'minimum_free':100,'free_buffer':50,
                  'mariadb':{'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_nvr','user':'sunhill','password_file':str(self.secret)}}
        self.cfg=config.parse(self.raw);self.cfg.database.parent.mkdir()
        self.snapshot=recorder_control.Snapshot(frozenset({'cam-1','cam-2'}),120,100,p/'disk')
    def test_explicit_target_and_private_credential(self):
        with self.assertRaises(ValueError):config.parse({**self.raw,'mariadb':None})
        with self.assertRaises(ValueError):config.parse({k:v for k,v in self.raw.items() if k!='mariadb'})
        self.assertEqual(config.parse(asdict(self.cfg)|{k:str(v) for k,v in asdict(self.cfg).items() if isinstance(v,Path)}),self.cfg)
        with patch.object(database.mariadb_runtime,'connect',return_value='new') as connect:
            self.assertEqual(database.open_db(database.target(self.cfg),250),'new')
            connect.assert_called_once_with(unix_socket='/run/mysqld/mysqld.sock',user='sunhill',password='private-password',database='sunhill_nvr',lock_wait_seconds=1,read_only=False)
            connect.reset_mock();database.open_readonly(database.target(self.cfg));self.assertTrue(connect.call_args.kwargs['read_only'])
            self.secret.chmod(0o644)
            with self.assertRaises(ValueError):database.open_db(database.target(self.cfg))
        self.assertFalse(self.cfg.database.exists())
    def test_no_fallback_even_if_old_source_exists(self):
        self.cfg.database.write_bytes(b'old source');before=self.cfg.database.read_bytes()
        with patch.object(database.mariadb_runtime,'connect',side_effect=RuntimeError('offline')):
            with self.assertRaisesRegex(RuntimeError,'offline'):database.open_db(database.target(self.cfg))
        source=self.root/'source';source.write_bytes(b'fake');source.chmod(0o600)
        with patch.object(mariadb_snapshot,'open_native',side_effect=RuntimeError('offline')):
            with self.assertRaisesRegex(RuntimeError,'offline'):upgrade_database.backup(self.cfg,self.root/'backup')
            with self.assertRaisesRegex(RuntimeError,'offline'):upgrade_database.restore(self.cfg,source)
        self.assertFalse((self.root/'backup').exists())
        self.assertEqual(self.cfg.database.read_bytes(),before)
        with self.assertRaises(ValueError):database.open_db(self.cfg.database)
    def test_reject_privileged_and_media_credentials(self):
        for fields in ({'user':'root'},{'database':'mysql'},{'password_file':str(self.cfg.archive/'password')},{'unix_socket':'/run/../socket'}):
            with self.subTest(fields=fields),self.assertRaises(ValueError):config.parse({**self.raw,'mariadb':self.raw['mariadb']|fields})
    def test_service_ordering_is_not_hard_dependency(self):
        rendered=units.render(self.cfg);unit=rendered['sunhill-recorder.service']
        self.assertNotIn('After=mariadb.service',unit)
        for name in ('sunhill-index.service','sunhill-upgrade-recover.service'):
            self.assertIn('After=mariadb.service',rendered[name]);self.assertIn('Wants=mariadb.service',rendered[name])
        for body in rendered.values():
            self.assertNotIn('Requires=mariadb.service',body);self.assertNotIn('BindsTo=mariadb.service',body)
    def test_cache_survives_restart_but_is_bound_to_configuration(self):
        recorder_control.save_cache(self.cfg,self.snapshot)
        self.assertEqual(recorder_control.load_cache(self.cfg),self.snapshot)
        with self.assertRaises(ValueError):recorder_control.load_cache(replace(self.cfg,timezone='UTC'))
        path=recorder_control.cache_path(self.cfg);self.assertEqual(path.stat().st_mode&0o777,0o600)
        path.chmod(0o644)
        with self.assertRaises(ValueError):recorder_control.load_cache(self.cfg)
    def test_cache_refuses_unenrolled_mount_and_clears_on_maintenance(self):
        recorder_control.save_cache(self.cfg,self.snapshot)
        with patch.object(recorder_control.workers,'writes_permitted',return_value=True):
            control=recorder_control.RecorderControl(self.cfg,start=False)
            self.assertEqual(control.current()[0],self.snapshot);control.pause()
            self.assertIsNone(control.current()[0]);self.assertFalse(recorder_control.cache_path(self.cfg).exists())
        recorder_control.save_cache(self.cfg,replace(self.snapshot,location=None))
        self.assertFalse(recorder_control.cache_path(self.cfg).exists())
    def test_blocked_connection_does_not_block_control_reader(self):
        recorder_control.save_cache(self.cfg,self.snapshot);entered=threading.Event();release=threading.Event()
        def connect(*args):entered.set();release.wait(3);raise database.mariadb_runtime.ConnectionUnusable('database is unavailable')
        with patch.object(recorder_control.workers,'writes_permitted',return_value=True),patch.object(database,'open_db',side_effect=connect):
            control=recorder_control.RecorderControl(self.cfg)
            try:
                self.assertTrue(entered.wait(2));start=time.monotonic()
                for _ in range(10):self.assertEqual(control.current()[0],self.snapshot)
                self.assertLess(time.monotonic()-start,.2)
            finally:release.set();control.close()
            self.assertEqual(control.current()[0],self.snapshot)
    def test_late_refresh_cannot_restore_configuration_after_pause(self):
        recorder_control.save_cache(self.cfg,self.snapshot);entered=threading.Event();release=threading.Event()
        def read(*args):entered.set();release.wait(3);return self.snapshot,set()
        with patch.object(recorder_control.workers,'writes_permitted',return_value=True),patch.object(database,'open_db',return_value=Mock()),patch.object(recorder_control,'read_config',side_effect=read):
            control=recorder_control.RecorderControl(self.cfg)
            try:
                self.assertTrue(entered.wait(2));control.pause();control.resume();release.set();control.close()
                self.assertIsNone(control.current()[0]);self.assertFalse(recorder_control.cache_path(self.cfg).exists())
            finally:release.set();control.close()
    def test_empty_configuration_replaces_old_cache(self):
        recorder_control.save_cache(self.cfg,self.snapshot);empty=replace(self.snapshot,cameras=frozenset())
        with patch.object(recorder_control.workers,'writes_permitted',return_value=True),patch.object(database,'open_db',return_value=Mock()),patch.object(recorder_control,'read_config',return_value=(empty,set())),patch.object(recorder_control.storage_paths,'check_location'):
            control=recorder_control.RecorderControl(self.cfg,start=False);control.refresh()
        self.assertEqual(control.current()[0],empty);self.assertEqual(recorder_control.load_cache(self.cfg),empty)
    def test_read_snapshot_is_explicit(self):
        fake=Mock();fake.dialect='mariadb';sql_dialect.begin_read(fake);fake.begin_snapshot.assert_called_once_with()

if __name__=='__main__':unittest.main()
