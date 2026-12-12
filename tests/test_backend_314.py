"""Offline and loopback tests, not a substitute for MariaDB acceptance."""
import contextlib
import io
import os
import tempfile
import threading
import unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch,MagicMock
from sunhill_nvr import backup,backup_queue,backup_transport,rotation_metadata,scoped_coverage,metadata_retention
from sunhill_nvr.storage import identify_directory
from test_backup_transport import ftp_server


class Backend314Tests(unittest.TestCase):
    def test_pool_reuses_real_ftp_session_across_multiple_files_and_discards_on_error(self):
        with ftp_server('plain') as server,patch.object(backup_transport,'address',return_value='127.0.0.1'):
            dest={'host':'localhost','port':server.server_address[1],'protocol':'ftp','username':'user','password':'secret','directory':'target'}
            with backup_transport.SessionPool(maximum=1) as pool:
                for name in ('one','two'):
                    with pool.connect(dest) as client:client.upload('target/'+name+'.mp4',backup.Reader(io.BytesIO(b'video'),lambda:None),5,lambda:None)
                self.assertEqual(len(server.auth),1)
                with self.assertRaises(RuntimeError):
                    with pool.connect(dest):raise RuntimeError('interrupted')
                with pool.connect(dest) as client:self.assertEqual(client.inspect('target/one.mp4',lambda:None),5)
                self.assertEqual(len(server.auth),2)
            self.assertEqual(server.files,{'/target/one.mp4':b'video','/target/two.mp4':b'video'})

    def test_pool_exclusive_leases_credentials_and_expiry(self):
        opened=[];closed=[];clock=[0.0]
        @contextlib.contextmanager
        def connect(d):
            obj=object();opened.append((d['password'],obj))
            try:yield obj
            finally:closed.append(obj)
        with backup_transport.SessionPool(connect=connect,maximum=2,idle_seconds=10,monotonic=lambda:clock[0]) as pool:
            with pool.connect({'password':'one'}) as a:
                with pool.connect({'password':'one'}) as b:self.assertIsNot(a,b)
                with pool.connect({'password':'two'}) as c:self.assertIsNot(a,c);self.assertIsNot(b,c)
            self.assertEqual(len(opened),3);self.assertIn(b,closed)
            clock[0]=11;pool.expire();self.assertEqual(len(closed),3)

    def test_queue_key_exact_length_and_chronological_order(self):
        jid='a'*32;path='cam/2026/01/01/000000.mp4'
        old=backup_queue.key(jid,path,'2026-01-01T00:00:00+00:00')
        new=backup_queue.key(jid,path,'2026-01-01T00:00:00.000001+00:00')
        self.assertLess(new,old);self.assertLessEqual(len(new),128)
        self.assertTrue(old.startswith(backup_queue.prefix(jid)))
        self.assertNotEqual(old,backup_queue.key(jid,path+'x','2026-01-01T00:00:00+00:00'))

    def test_queue_persists_before_ack_and_only_acks_linked(self):
        db=MagicMock();jid='b'*32;item=(1,'cam/2026/01/01/000000.mp4','2026-01-01T00:00:00+00:00')
        backup_queue.refresh(db,jid,[item],100)
        rows=db.executemany.call_args.args[1];self.assertEqual(rows,[(backup_queue.key(jid,item[1],item[2]),item[1])])
        db.reset_mock();db.execute.return_value.fetchone.return_value=None
        backup_queue.acknowledge(db,jid,item[1],item[2]);self.assertEqual(db.execute.call_count,1)
        db.reset_mock();db.execute.return_value.fetchone.return_value=(1,)
        backup_queue.acknowledge(db,jid,item[1],item[2]);self.assertEqual(db.execute.call_count,2)

    def test_scope_requires_neighboring_date_identity_and_timing(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);path=root/'cam/2026/01/01/230000.mp4';path.parent.mkdir(parents=True);path.write_bytes(b'old')
            start=datetime(2026,1,2,tzinfo=timezone.utc).timestamp()*1000;spans=[(int(start),int(start+60000))]
            self.assertIn(path.parent.name, [d.strftime('%d') for d in scoped_coverage.days_for(spans)])
            db=MagicMock();info=path.stat();first='2026-01-01T23:00:00+00:00'
            def prove():return scoped_coverage.prove(db,root,'cam',spans,guard=lambda:True,timezone_name='UTC')
            db.execute.return_value.fetchall.return_value=[]
            self.assertFalse(prove())
            row=(str(path.relative_to(root)),'cam',first,None,7200,info.st_size,info.st_mtime_ns,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns))
            db.execute.return_value.fetchall.return_value=[row]
            with patch.object(metadata_retention,'coverage_for_scope',return_value=[]):
                self.assertTrue(prove())
                db.execute.return_value.fetchall.return_value=[(*row[:2],'2026-01-01T22:00:00+00:00',*row[3:])]
                self.assertFalse(prove())
                db.execute.return_value.fetchall.return_value=[row]
                unknown=path.parent/'unrecognized.mp4';unknown.write_bytes(b'x');self.assertFalse(prove());unknown.unlink()
                path.unlink();path.symlink_to(root/'other');self.assertFalse(prove())

    def test_scope_proof_budget_and_storage_guard_fail_closed(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);db=MagicMock();spans=[(1000000000,1000010000)]
            self.assertFalse(scoped_coverage.prove(db,root,'cam',spans,guard=lambda:False))
            self.assertFalse(scoped_coverage.prove(db,root,'cam',spans,guard=lambda:True,should_stop=lambda:True))
            db.execute.assert_not_called()
