"""Portable checks supplement the mandatory real InnoDB/WSGI suite."""
import multiprocessing
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sunhill_nvr import alarm_retention as alarm, health_service, retention
from test_notification_policy_321 import PolicyDB


def occupied(lock, ready, resume):
    with alarm.deletion(lock):
        ready.set()
        if not resume.wait(10):
            raise TimeoutError('missing release')


class AlarmHandoffTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lock=Path(temp.name)/'archive.lock'

    def occupy(self):
        ctx=multiprocessing.get_context('spawn')
        ready,resume=ctx.Event(),ctx.Event()
        child=ctx.Process(target=occupied,args=(self.lock,ready,resume))
        child.start()
        def stop():
            if child.is_alive():resume.set()
            child.join(3)
            if child.is_alive():child.kill();child.join()
        self.addCleanup(stop)
        self.assertTrue(ready.wait(8))
        return child,resume

    def test_alarm_waits_only_for_current_unlink_and_preempts_next(self):
        child,resume=self.occupy()
        admitted=threading.Event();done=threading.Event()
        def alarm_request():
            with alarm.admission(self.lock):
                admitted.set()
                done.wait(3)
        worker=threading.Thread(target=alarm_request)
        worker.start()
        try:
            deadline=time.monotonic()+1
            while True:
                try:
                    with retention.exclusive_worker_lock(alarm.gates(self.lock)[0]):pass
                except retention.RetentionBusy:break
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.005)
            self.assertFalse(admitted.is_set())
            resume.set()
            self.assertTrue(admitted.wait(1))
            child.join(3);self.assertEqual(child.exitcode,0)
            with self.assertRaises(retention.RetentionBusy):
                with alarm.deletion(self.lock):pass
            with retention.shared_archive_lock(self.lock):pass
        finally:
            done.set();worker.join(3)
        with alarm.deletion(self.lock):pass

    def test_crash_releases_gate_and_timeout_does_not_leak_waiter(self):
        child,_=self.occupy()
        with self.assertRaises(retention.RetentionBusy):
            with alarm.admission(self.lock,timeout=.03):pass
        child.kill();child.join(3)
        with alarm.deletion(self.lock):pass
        with retention.rotation_archive_lock(self.lock),alarm.admission(self.lock):pass

    def test_probe_threads_observe_alarm_without_cross_thread_sql(self):
        from concurrent.futures import ThreadPoolExecutor
        owner=threading.get_ident()
        def paused(db):
            self.assertEqual(threading.get_ident(),owner)
            return True
        with patch.object(alarm,'paused',side_effect=paused),ThreadPoolExecutor(1) as pool:
            stop=alarm.preparation_stop(None,lambda:False)
            self.assertFalse(pool.submit(stop).result(2))
            self.assertTrue(stop())
            self.assertTrue(pool.submit(stop).result(2))

    def test_restart_and_clock_correction(self):
        state={'boot':'old','until':1500,'until_tick':320}
        self.assertEqual(alarm.remaining(state,('old',310,3000)),10)
        self.assertEqual(alarm.remaining(state,('old',320,100)),0)
        self.assertEqual(alarm.remaining(state,('new',5,0)),300)
        self.assertEqual(alarm.remaining(state,('new',5,1490)),10)

    def test_outbox_retry_fairness_and_critical_transition(self):
        db=PolicyDB();self.addCleanup(db.close)
        events=[('cam','rotation_blocked'),('cam','rotation_ok'),('storage','disk_low'),('storage','disk_ok')]
        db.conn.executemany('INSERT INTO pending_notifications(source,state,created_at) VALUES(?,?,1)',events)
        with patch('sunhill_nvr.home_assistant.send',side_effect=OSError):
            self.assertEqual(health_service.deliver(db),0)
        self.assertEqual(db.execute('SELECT attempts FROM pending_notifications ORDER BY id').fetchall(),[(1,),(0,),(0,),(0,)])
        clock=[0];sent=[]
        def slow(*args,**kw):
            sent.append((kw['camera_id'],kw['state']))
            clock[0]+=4
        self.assertEqual(health_service.deliver(db,send=slow,monotonic=lambda:clock[0],budget=10),2)
        self.assertEqual(sent,events[::2])
        self.assertEqual(db.execute('SELECT source,state FROM pending_notifications ORDER BY id').fetchall(),events[1::2])
        self.assertEqual(health_service.deliver(db,send=slow),2)
        health_service.rotation_state(db,'rotation_blocked')
        with self.assertLogs(level='ERROR'):
            for _ in range(2):health_service.rotation_state(db,'rotation_blocked',critical_free=5)
        health_service.rotation_state(db,'rotation_ok')
        sent=[]
        self.assertEqual(health_service.deliver(db,send=lambda *a,**kw:sent.append(kw)),3)
        self.assertEqual(sent[1]['details'],dict(severity='critical',reason='no_safe_space',free_bytes=5))
        self.assertEqual(sent[2]['state'],'rotation_ok')
