import json, sqlite3, tempfile, unittest
from pathlib import Path
from sys import path
from unittest.mock import Mock, patch
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import web_capacity

class CapacityTests(unittest.TestCase):
    def test_scaling_bounds(self):
        self.assertEqual([web_capacity.thread_count(n) for n in (0,1,4,11,28,100)], [4,5,8,15,32,32])
        self.assertEqual(web_capacity.thread_count(11,8),8)
        for n,cap in [(-1,32),(True,32),(1,3),(1,129)]:
            with self.assertRaises(ValueError):web_capacity.thread_count(n,cap)

    def test_inventory_and_graceful_reconcile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);dbfile=root/'db';marker=root/'capacity.json';db=sqlite3.connect(dbfile)
            try:
                db.execute('CREATE TABLE cameras(id INTEGER, enabled INTEGER)')
                db.executemany('INSERT INTO cameras VALUES(?,?)',[(i,i%2) for i in range(11)]);db.commit()
                self.assertEqual(web_capacity.inventory(dbfile),11)
                self.assertEqual(web_capacity.thread_count(11,64,media=True),26)
                self.assertEqual(web_capacity.thread_count(100,64,media=True),64)
                run=Mock();run.return_value.returncode=0
                self.assertFalse(web_capacity.reconcile(db,marker=marker,run=run));run.assert_not_called()
                web_capacity.publish(4,32,marker)
                self.assertTrue(web_capacity.reconcile(db,marker=marker,run=run));self.assertEqual(run.call_args.args[0],['/usr/bin/systemctl','reload','sunhill-web.service'])
                run.reset_mock();web_capacity.publish(15,32,marker)
                self.assertFalse(web_capacity.reconcile(db,marker=marker,run=run));run.assert_not_called()
                db.execute('DELETE FROM cameras WHERE id=10');db.commit()
                self.assertTrue(web_capacity.reconcile(db,marker=marker,run=run))
                run.reset_mock();marker.unlink();marker.symlink_to(dbfile)
                self.assertFalse(web_capacity.reconcile(db,marker=marker,run=run));run.assert_not_called()
            finally:db.close()

    def test_config_file_is_reexecuted_with_updated_inventory(self):
        import runpy
        from types import SimpleNamespace
        settings=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/gunicorn_settings.py'
        with patch('sunhill_nvr.config.load',return_value=SimpleNamespace(database=Path('/db'))), patch('sunhill_nvr.web_capacity.inventory',side_effect=[11,12]), patch.dict('os.environ',{'SUNHILL_WEB_MAX_THREADS':'32'}):
            first=runpy.run_path(str(settings));second=runpy.run_path(str(settings))
        self.assertEqual((first['workers'],first['threads'],second['threads']),(2,15,16))
        self.assertEqual(first['worker_class'],'gthread')
        with patch('sunhill_nvr.web_capacity.publish') as publish:
            second['on_reload'](SimpleNamespace(cfg=SimpleNamespace(threads=16)))
            publish.assert_called_once_with(16,32,web_capacity.MARKER)

    def test_media_config_has_independent_pool_and_limit(self):
        import runpy
        from types import SimpleNamespace
        settings=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/gunicorn_settings.py'
        with patch('sunhill_nvr.config.load',return_value=SimpleNamespace(database=Path('/db'))), patch('sunhill_nvr.web_capacity.inventory',return_value=11), patch.dict('os.environ',{'SUNHILL_WEB_ROLE':'media','SUNHILL_MEDIA_MAX_THREADS':'64'}):
            result=runpy.run_path(str(settings))
        self.assertEqual((result['workers'],result['threads'],result['bind']),(1,26,'127.0.0.1:8089'))
        with patch('sunhill_nvr.web_capacity.publish') as publish:
            result['on_ready'](SimpleNamespace(cfg=SimpleNamespace(threads=26)))
            publish.assert_called_once_with(26,64,web_capacity.MEDIA_MARKER)
