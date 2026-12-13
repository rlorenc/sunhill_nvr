import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import subprocess
import unittest
import tempfile
import io
import contextlib
from sunhill_nvr import system_audit as audit,native_schema,database


def args(**kw):
    return SimpleNamespace(**({'config':Path('/tmp/config.json'),'hours':24,'timeout':5,'archive_timeout':5,'quick':False,'probe_streams':False,'deep_db':False,'camera':None}|kw))


class ReadOnlyDB:
    def __init__(self,dir):self.dir=dir;self.queries=[]
    def execute(self,sql,params=()):
        assert sql.strip().upper().startswith('SELECT '),sql
        self.queries.append(sql)
        if 'VERSION(),DATABASE()' in sql:rows=[('11.8-MariaDB','sunhill_nvr',1)]
        elif 'information_schema.TABLES' in sql:rows=[(n,'InnoDB',100,1000,200,300) for n,_ in native_schema.statements()]
        elif 'information_schema.COLUMNS' in sql:
            import re
            rows=[(table,col) for table,ddl in native_schema.statements() for col in re.findall(r'(?m)^\s+`([a-z_]+)`\s+',ddl)]+[('sunhill_runtime_locks','name')]
        elif '@@datadir' in sql:rows=[(str(self.dir),)]
        elif 'information_schema.GLOBAL_STATUS' in sql:rows=[('Threads_connected','8'),('Max_used_connections','42'),('Threads_running','2'),('Innodb_deadlocks','0')]
        elif '@@max_connections' in sql:rows=[(100,)]
        else:rows=[(0,)]
        return SimpleNamespace(fetchone=lambda:rows[0],fetchall=lambda:rows)


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.tmp_path=Path(tmp.name)

    def test_db_inventory_size_and_connection_readonly(self):
        tmp_path=self.tmp_path
        (tmp_path/'sunhill_nvr').mkdir();db=ReadOnlyDB(tmp_path)
        cfg=SimpleNamespace(mariadb=SimpleNamespace(database='sunhill_nvr'))
        with patch.object(audit,'run',return_value=SimpleNamespace(returncode=0,stdout='123456\tdata\n')):
            report=audit.database_checks(args(deep_db=True),cfg,db)
        by_name={r['name']:r for r in report}
        assert '57,600 B' in by_name['ROZMIAR BAZY (alokacja InnoDB)']['detail']
        assert '48,000 B' in by_name['ROZMIAR BAZY (alokacja InnoDB)']['detail']
        assert '9,600 B' in by_name['ROZMIAR BAZY (alokacja InnoDB)']['detail']
        assert '123,456 B' in by_name['Katalog schematu na dysku']['detail']
        assert sum(r['name'].startswith('Tabela ') for r in report)==48
        assert by_name['Połączenia MariaDB']['status']=='OK'
        assert 'maksimum od startu=42' in by_name['Połączenia MariaDB']['detail']
        assert by_name['Kolumny schematu']['status']=='OK'
        assert not any(r['status'] in ('WARN','FAIL','UNKNOWN') for r in report)
        assert any('JSON_VALID' in q for q in db.queries)


    def test_missing_db_report_is_failure_not_ok(self):
        cfg=SimpleNamespace(mariadb=object())
        with patch.object(audit.config,'load',return_value=cfg),patch.object(database,'target',return_value=object()),patch.object(database,'open_readonly',side_effect=RuntimeError('sensitive password')):
            rows=audit.section(args(),'database')
        assert audit.overall(rows)==2
        assert 'sensitive password' not in str(rows)


    def test_quick_archive_never_reports_success(self):
        assert audit.overall(audit.archive_checks(args(quick=True),None,None))==1


    def test_logs_count_redact_and_incomplete(self):
        payload='\n'.join(json.dumps({'MESSAGE':m,'PRIORITY':'3'}) for m in ['ERROR secret rtsp://user:password@cam','RetentionBusy','Server has gone away'])
        with patch.object(audit,'run',return_value=SimpleNamespace(returncode=0,stdout=payload)):
            report=audit.logs(args(),None)
        assert report[0]['status']=='WARN'
        assert 'lock_contention' in report[0]['detail'] and 'db_disconnect' in report[0]['detail']
        assert 'password' not in str(report)
        with patch.object(audit,'run',return_value=SimpleNamespace(returncode=0,stdout='')):
            assert audit.logs(args(),None)[0]['status']=='UNKNOWN'


    def test_parent_timeout_continues_and_exit_code(self):
        output=io.StringIO()
        with contextlib.redirect_stdout(output),patch.object(audit,'run',side_effect=subprocess.TimeoutExpired('child',1)):
            assert audit.main(['--only','archive','--archive-timeout','1','--json'])==1
        report=json.loads(output.getvalue())
        assert report['checks'][0]['status']=='UNKNOWN'
        assert '--only archive' in report['checks'][0]['command']


    def test_readonly_connection_closed(self):
        db=Mock();cfg=Mock()
        with patch.object(audit.config,'load',return_value=cfg),patch.object(database,'target',return_value='target'),patch.object(database,'open_readonly',return_value=db) as opening,patch.dict(audit.DB_SECTIONS,{'database':lambda *_:[audit.result('x','OK','y')]}):
            assert audit.section(args(),'database')[0]['status']=='OK'
        opening.assert_called_once_with('target');db.close.assert_called_once()


    def test_archive_mismatch_is_warn_and_detects_odd_layout(self):
        tmp_path=self.tmp_path
        p=tmp_path/'cam-1/2026/01/01';p.mkdir(parents=True);(p/'bad.mp4').write_bytes(b'bad')
        fake=Mock();fake.execute.return_value.fetchall.return_value=[('cam-1',)]
        from sunhill_nvr import index_verify
        result={'cameras':{'cam-1':{'physical':3,'indexed_rows':2,'matched':2,'unindexed_or_changed':1,'samples':[]}}}
        with patch.object(audit.workers,'storage_guard',return_value=lambda:True),patch.object(index_verify,'verify',return_value=result):
            rows=audit.archive_checks(args(),SimpleNamespace(archive=tmp_path),fake)
        assert rows[0]['status']=='WARN' and 'pliki=3' in rows[0]['detail']
        assert 'MP4 poza układem=1' in rows[1]['detail']


    def test_total_status_no_false_success(self):
        assert audit.overall([audit.result('a','OK',''),audit.result('b','SKIP','')])==0
        assert audit.overall([audit.result('a','OK',''),audit.result('b','UNKNOWN','')])==1
        assert audit.overall([audit.result('a','WARN',''),audit.result('b','FAIL','')])==2

    def test_rotation_blocked_and_expired_jobs_are_reported(self):
        import time
        from sunhill_nvr import index_control,rotation_service
        now=int(time.time()); root=self.tmp_path;cfg=SimpleNamespace(mariadb=SimpleNamespace(database='sunhill_nvr'),database=root/'db',archive=root,exports=root)
        class DB:
            def execute(self,sql,params=()):
                assert sql.startswith('SELECT '),sql
                rows=[] if 'GROUP BY' in sql or 'SELECT relative_path FROM protected_files' in sql or 'SELECT id,result_name' in sql or 'FROM system_health ORDER BY' in sql or 'FROM service_health ORDER BY' in sql else [(1,)] if 'COUNT(*)' in sql else [('0',)]
                return Result(rows)
        class Result:
            def __init__(self,rows):self.rows=rows
            def fetchone(self):return self.rows[0] if self.rows else None
            def fetchall(self):return self.rows
            def __iter__(self):return iter(self.rows)
        with patch.object(index_control,'read',return_value={'state':'error','updated':now,'failed':2}),patch.object(rotation_service,'last_cycle',return_value={'status':'blocked','updated':now,'after':100,'sustained_depletion':True}),patch.object(audit.workers,'storage_limits',return_value=(1100,500)),patch.object(audit.storage,'space_for',return_value=SimpleNamespace(free_for_service=100)):
            rows=audit.queues(args(),cfg,DB())
        by_name={r['name']:r for r in rows}
        assert by_name['Indeksator checkpoint']['status']=='FAIL'
        assert by_name['Rotacja ostatni cykl']['status']=='FAIL'
        assert by_name['Backup przeterminowany']['status']=='WARN'
        assert audit.overall(rows)==2

    def test_camera_with_missing_recording_and_unavailable_stream(self):
        import time
        from sunhill_nvr import recording_settings,health_service
        now=int(time.time())
        class DB:
            def execute(self,sql,params=()):
                assert sql.startswith('SELECT '),sql
                if 'd.recording_since' in sql:rows=[('cam-1',1,'rtsp',now-7200,'stale',now,'unavailable',now,None,None,False,False)]
                elif 'COUNT(*),MIN(local_time)' in sql:rows=[(0,None,None,0)]
                elif 'camera_event_options' in sql:rows=[('cam-1',1,0,None,None,0,None,None,None,None,None)]
                else:rows=[]
                return SimpleNamespace(fetchone=lambda:rows[0] if rows else None,fetchall=lambda:rows)
        with patch.object(recording_settings,'segment_seconds',return_value=900),patch.object(health_service,'stale_threshold',return_value=900):
            rows=audit.cameras(args(quick=True),SimpleNamespace(archive=self.tmp_path),DB())
        by_name={r['name']:r for r in rows}
        assert by_name['cam-1 ostatnie nagranie']['status']=='FAIL'
        assert by_name['cam-1 stream']['status']=='FAIL'
        assert by_name['cam-1 indeks']['status']=='WARN'
