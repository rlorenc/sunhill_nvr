import datetime as dt
import tempfile
import threading
import time
import unittest
from pathlib import Path
from sunhill_nvr.publication_probe import PublicationProbes,PENDING
from sunhill_nvr.supervisor import Supervisor


class Process:
    def __init__(self):self.stopped=False
    def poll(self):return 0 if self.stopped else None
    def terminate(self):self.stopped=True
    def wait(self,timeout=None):return 0


class ProbeTests(unittest.TestCase):
    def test_capacity_invalidation_and_no_camera_monopoly(self):
        started=threading.Event();release=threading.Event()
        def inspect(path):started.set();release.wait(3);return path
        queue=PublicationProbes(inspect,workers=1,capacity=2)
        try:
            self.assertIs(queue.request('a','first',(1,)),PENDING)
            self.assertTrue(started.wait(1))
            self.assertIs(queue.request('a','second',(1,)),PENDING)
            self.assertNotIn('second',queue.tasks)
            queue.discard('first')
            self.assertEqual(len(queue.orphans),1)
            self.assertIs(queue.request('b','third',(1,)),PENDING)
            self.assertIs(queue.request('c','fourth',(1,)),PENDING)
            self.assertNotIn('fourth',queue.tasks)
            release.set();queue.tasks['third'][2].result(2)
            self.assertEqual(queue.request('b','third',(1,)),'third')
            self.assertFalse(queue.orphans)
            self.assertNotIn('first',queue.tasks)
        finally:release.set();queue.close()

    def test_slow_camera_does_not_delay_other_camera_or_watchdog(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);stage=root/'stage';archive=root/'archive';stage.mkdir();archive.mkdir()
            entered=threading.Event();release=threading.Event();clock=[0];opened=set();published=[]
            def inspect(path):
                if path.relative_to(stage).parts[0]=='slow':entered.set();release.wait(3)
                return {'streams':[{'codec_type':'video'}]}
            worker=Supervisor(stage,archive,active=lambda p:p in opened,spawn=lambda _:Process(),inspect=inspect,
                              monotonic=lambda:clock[0],segment_watchdog_seconds=30,probe_workers=2)
            now=dt.datetime(2026,12,11,15,tzinfo=dt.timezone.utc).timestamp();cams={'slow','fast','dead'}
            def tick(t):clock[0]=t;worker.tick(cams,now+t,segment_seconds=30,on_published=lambda p,*_:published.append(p))
            try:
                tick(0)
                for slug in ('slow','fast'):
                    (stage/slug/worker.running[slug].session/'2026/12/11/20261211T160000+0100.mp4').write_bytes(b'closed')
                slow=next((stage/'slow').rglob('*.mp4'))
                fast=next((stage/'fast').rglob('*.mp4'))
                tick(29);self.assertTrue(entered.wait(1))
                # Wait only in the test, not in the recorder tick.
                if fast in worker.publication_probes.tasks:worker.publication_probes.tasks[fast][2].result(1)
                # Emulate /proc reporting the probe's own open descriptor.
                opened.add(slow);tick(31);opened.clear()
                self.assertIn(slow,worker.publication_probes.tasks)
                self.assertEqual([p.relative_to(archive).parts[0] for p in published],['fast'])
                self.assertTrue(worker.running['dead'].process.stopped)
                self.assertFalse(worker.running['slow'].process.stopped)
                self.assertTrue(slow.exists());self.assertFalse(worker.blocked_cameras)
                release.set();worker.publication_probes.tasks[slow][2].result(1)
                # A completed probe is not permission to publish an active file.
                opened.add(slow);tick(32);self.assertTrue(slow.exists())
                opened.clear();tick(33)
                if slow in worker.publication_probes.tasks:worker.publication_probes.tasks[slow][2].result(1)
                tick(34)
                self.assertFalse(slow.exists());self.assertEqual(len(published),2)
            finally:release.set();worker.stop_all();worker.close()

    def test_changed_file_invalidates_completed_probe(self):
        with tempfile.TemporaryDirectory() as t:
            file=Path(t)/'file';file.write_bytes(b'first');calls=[]
            def inspect(path):calls.append(path.read_bytes());return calls[-1]
            queue=PublicationProbes(inspect,workers=1)
            try:
                first=queue.request('a',file,(1,))
                if first is PENDING:queue.tasks[file][2].result(1)
                file.write_bytes(b'second');queue.retain({file:(2,)})
                new=queue.request('a',file,(2,))
                if new is PENDING:queue.tasks[file][2].result(1);new=queue.request('a',file,(2,))
                self.assertEqual(new,b'second');self.assertEqual(calls,[b'first',b'second'])
            finally:queue.close()
