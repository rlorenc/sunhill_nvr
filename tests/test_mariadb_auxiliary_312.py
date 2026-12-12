import contextlib
from concurrent.futures import ThreadPoolExecutor
from mariadb_fixture import NativeCase
from sunhill_nvr import database,jobs
from sunhill_nvr import sql_dialect as sql

class NativeAuxiliaryTests(NativeCase):
    def test_native_parallel_export_claim_and_defer(self):
        ids=[jobs.enqueue(self.db,1,1,{'start':i},now=i+1) for i in range(3)]
        def claim(_):
            with contextlib.closing(database.open_db(self.target)) as db:
                return jobs.claim(db,now=10,max_running=2)
        with ThreadPoolExecutor(3) as pool:claimed=[job for job in pool.map(claim,range(3)) if job]
        self.assertEqual(sorted(job.id for job in claimed),ids[:2])
        first=next(job for job in claimed if job.id==ids[0]);second=next(job for job in claimed if job.id==ids[1])
        self.assertTrue(jobs.reserve_result(self.db,first,f'export-{first.id}-0123456789abcdef.mp4',now=11))
        self.assertTrue(jobs.defer(self.db,first,now=12))
        self.assertFalse(jobs.complete(self.db,first,'old.mp4',now=13))
        replacement=jobs.claim(self.db,now=13,max_running=2)
        self.assertEqual(replacement.id,first.id);self.assertNotEqual(replacement.lease_token,first.lease_token)
        self.assertFalse(jobs.defer(self.db,first,now=14))
        with self.db:
            sql.begin_write(self.db,'export');self.assertTrue(jobs.request_cancel(self.db,second.id,now=14))
        self.assertFalse(jobs.defer(self.db,second,now=15));self.assertTrue(jobs.fail(self.db,second,now=15))
        self.assertTrue(jobs.complete(self.db,replacement,'new.mp4',now=16))
        self.assertEqual(self.db.execute('SELECT status FROM export_jobs ORDER BY id').fetchall(),[('done',),('failed',),('queued',)])
