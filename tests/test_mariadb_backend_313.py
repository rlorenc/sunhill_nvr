import contextlib
from mariadb_fixture import NativeCase
from sunhill_nvr import database, export_reservations, jobs
from sunhill_nvr import sql_dialect as sql

class NativeBackend313Tests(NativeCase):
    def test_native_export_reservation_survives_defer_and_reconnect(self):
        path='cam/2026/01/01/000000.mp4';other='other/2026/01/01/000000.mp4'
        jid=jobs.enqueue(self.db,1,1,{},now=1);job=jobs.claim(self.db,now=2)
        self.assertEqual(job.id,jid)
        self.assertTrue(export_reservations.reserve(self.db,job,[path,path],now=3))
        self.assertTrue(jobs.defer(self.db,job,now=4))
        with contextlib.closing(database.open_db(self.target)) as new:
            self.assertTrue(export_reservations.protected(new,path));self.assertFalse(export_reservations.protected(new,other))
            self.assertEqual(export_reservations.cleanup(new),0)
            with new:
                sql.begin_write(new,'export');self.assertTrue(jobs.request_cancel(new,jid,now=5))
            self.assertFalse(export_reservations.protected(new,path));self.assertEqual(export_reservations.cleanup(new),1)
        self.assertFalse(export_reservations.reserve(self.db,job,[path],now=6))
