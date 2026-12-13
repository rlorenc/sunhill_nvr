"""Direct CLI regression: exact 3.0.16 and 3.0.1 code, real files/transactions.
Only systemd, nginx, HTTP and database operations are simulated. No live install.
"""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from sunhill_nvr import __version__

REPO=Path(__file__).resolve().parents[1]

# Executed in the verified candidate process, not in the test runner's imports.
CANDIDATE=r'''
import json, os, subprocess, sys
from pathlib import Path
from unittest.mock import patch
from sunhill_nvr import recovery_upgrade, upgrade_system
from sunhill_nvr.upgrade_system import SystemAdapter
root=Path(sys.argv[1]);archive=Path(sys.argv[2]);fail=sys.argv[3]=='fail'
state=root/'control/upgrade';current=root/'current';versions=root/'releases'
active=set(json.loads((state/'lifecycle.json').read_text())['active'])|{'nginx.service'}
enabled=set(json.loads((state/'lifecycle.json').read_text())['enabled'])
def run(args,**kw):
    if args[0]=='/usr/bin/systemctl':
        action=args[1];names=args[2:];code=0;out=b''
        if action=='show':out=b'active\n' if args[-1] in active else b'inactive\n'
        elif action=='is-active':code=0 if args[-1] in active else 3
        elif action=='is-enabled':
            code=0 if args[-1] in enabled else 1;out=b'enabled\n' if code==0 else b'disabled\n'
        elif action=='stop':active.difference_update(names)
        elif action=='start':active.update(n for n in names if n!='sunhill-controller.service');active.add('sunhill-go2rtc.service')
        elif action=='enable':enabled.update(names)
        elif action=='disable':enabled.difference_update(names)
        return subprocess.CompletedProcess(args,code,out)
    if args[0] in ('/usr/bin/systemd-analyze','/usr/sbin/nginx'):return subprocess.CompletedProcess(args,0)
    if args[0]=='/usr/sbin/runuser':
        db=root/'db-fixture'
        if 'backup' in args:Path(args[-1]).write_bytes(db.read_bytes())
        elif 'restore' in args:db.write_bytes(Path(args[-1]).read_bytes())
        elif 'validate-schema' in args:db.write_bytes(b'validated schema fixture')
        else:raise AssertionError(args)
        return subprocess.CompletedProcess(args,0)
    return subprocess.run(args,**kw)
class Response:
    status=200
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def read(self,n):return b'{ "status": "ok" }\n'
class Opener:
    def open(self,url,**kw):
        if fail and current.resolve().name!='3.0.16' and ':8088' in url:raise TimeoutError()
        return Response()
adapter=SystemAdapter(root/'config/config.json',current,state,root/'config/maintenance.flag',1000,1000,run,0,root/'units',root/'nginx.conf',root/'cert',root/'key')
with patch.object(upgrade_system,'service_ready',return_value=True),patch.object(upgrade_system.urllib.request,'build_opener',return_value=Opener()):
    recovery_upgrade.apply(adapter,archive,root=root,versions=versions,current=current)
'''

@unittest.skipUnless(os.geteuid()==0,'root-owned fixture required')
class DirectUpdate320(unittest.TestCase):
    def history(self,commit,target):
        result=subprocess.run(['git','-C',str(REPO),'archive',commit,'src/sunhill_nvr'],capture_output=True)
        if result.returncode:self.skipTest('exact historical Git trees not available')
        with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tar:tar.extractall(target,filter='data')

    def fixture(self,root):
        # root lives under /root: historical verifier rejects mutable ancestors.
        old=root/'old';legacy=root/'legacy';old.mkdir();legacy.mkdir()
        self.history('94f67b290997f51b7a10ffbdf31f452a110d511e',old)
        self.history('7cd4628',legacy)
        release=root/'releases/3.0.16';(release/'app').mkdir(parents=True)
        shutil.copytree(old/'src/sunhill_nvr',release/'app/sunhill_nvr')
        (root/'recovery/app').mkdir(parents=True)
        shutil.copytree(legacy/'src/sunhill_nvr',root/'recovery/app/sunhill_nvr')
        (root/'current').symlink_to('releases/3.0.16')
        state=root/'control/upgrade';state.mkdir(parents=True)
        config=root/'config';config.mkdir();(root/'updates').mkdir()
        raw={'mariadb':{'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_test_unit','user':'sunhill_unit','password_file':'/etc/sunhill/mariadb.password'},'hostname':'nvr.example.com','database':str(root/'data/db.sqlite'),'archive':str(root/'data/archive'),'staging':str(root/'data/staging'),'exports':str(root/'data/exports'),'archive_lock':str(root/'data/archive.lock'),'activity_socket':'/run/sunhill-activity/activity.sock','control_state':str(state),'timezone':'Europe/Warsaw','minimum_free':10_000_000_000,'free_buffer':5_000_000_000}
        (config/'config.json').write_text(json.dumps(raw));(root/'db-fixture').write_bytes(b'original database fixture')
        media=Path(raw['archive']);media.mkdir(parents=True);(media/'recording.mp4').write_bytes(b'original video fixture')
        generated=root/'generated';generated.mkdir()
        subprocess.run(['/usr/bin/python3','-m','sunhill_nvr.deployment_cli','--config',str(config/'config.json'),'--output',str(generated)],env=dict(os.environ,PYTHONPATH=str(release/'app'),PYTHONDONTWRITEBYTECODE='1'),check=True)
        shutil.move(generated/'units',root/'units');shutil.move(generated/'nginx.conf',root/'nginx.conf');shutil.move(generated/'lifecycle.json',state/'lifecycle.json')
        (state/'managed-units.json').write_text(json.dumps(sorted(p.name for p in (root/'units').iterdir())))
        source=root/('sunhill-nvr-'+__version__)
        package=os.environ.get('SUNHILL_TEST_CANDIDATE')
        if package:
            # Optional final-artifact run; verify the exact archive delivered to
            # the administrator via the same automatic adjacent-package path.
            adjacent=root/(source.name+'.tar.gz')
            shutil.copyfile(package,adjacent)
            with tarfile.open(adjacent,'r:gz') as tar:tar.extractall(root,filter='data')
        else:
            source.mkdir()
            shutil.copytree(REPO/'src/sunhill_nvr',source/'src/sunhill_nvr',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            files={'app/'+str(p.relative_to(source/'src')):hashlib.sha256(p.read_bytes()).hexdigest() for p in (source/'src/sunhill_nvr').rglob('*') if p.is_file()}
            (source/'release-manifest.json').write_text(json.dumps({'version':__version__,'files':files}))
        return source,media

    def scenario(self,fail):
        with tempfile.TemporaryDirectory(prefix='sunhill-direct-test-',dir='/root') as temp:
            root=Path(temp);source,media=self.fixture(root)
            cli_path=source/'scripts/update_cli.py' if os.environ.get('SUNHILL_TEST_CANDIDATE') else REPO/'scripts/update_cli.py'
            spec=importlib.util.spec_from_file_location('update_cli_320',cli_path);cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
            timer='sunhill-upgrade-apply.timer';unit='sunhill-upgrade-apply.service'
            states={timer:'active',unit:'failed','sunhill-upgrade-ready.service':'inactive'};calls=[];logs=[]
            def run(args,**kw):
                calls.append(args)
                if args[0]=='/usr/bin/systemctl':
                    action=args[1];name=args[-1]
                    if action=='show':return subprocess.CompletedProcess(args,0,states[name]+'\n')
                    if action=='reset-failed':
                        self.assertEqual(states[name],'failed');states[name]='inactive'
                    if action=='stop':
                        self.assertEqual(name,timer);states[name]='inactive'
                    if action=='start':
                        self.assertEqual(name,timer);states[name]='active'
                    return subprocess.CompletedProcess(args,0)
                if 'sunhill_nvr.recovery_upgrade' in args:
                    self.assertEqual(states[timer],'inactive');self.assertEqual(states[unit],'inactive')
                    proc=subprocess.run(['/usr/bin/python3','-c',CANDIDATE,str(root),args[-1],'fail' if fail else 'ok'],env=kw['env'],capture_output=True,text=True,timeout=120)
                    logs.append(proc.stdout+proc.stderr);return proc
                # The actual 3.0.1 verifier subprocess, including snapshot and staging.
                return subprocess.run(args,**kw)
            before=(root/'config/config.json').read_bytes()
            result=cli.update(source,root,run=run,check=lambda p:None,emit=logs.append)
            self.assertEqual(result,1 if fail else 0,'\n'.join(logs))
            self.assertEqual((root/'current').resolve().name,'3.0.16' if fail else __version__)
            self.assertIn(__version__,(root/'recovery/app/sunhill_nvr/__init__.py').read_text())
            self.assertIn('3.0.1',next(root.glob('recovery-previous-*')).joinpath('app/sunhill_nvr/__init__.py').read_text())
            self.assertEqual((root/'db-fixture').read_bytes(),b'original database fixture' if fail else b'validated schema fixture')
            self.assertEqual((media/'recording.mp4').read_bytes(),b'original video fixture')
            self.assertEqual((root/'config/config.json').read_bytes(),before)
            state=root/'control/upgrade';self.assertFalse((state/'transaction.json').exists());self.assertFalse((root/'config/maintenance.flag').exists())
            self.assertEqual(states[timer],'active')
            report=json.loads(next(state.glob('health-'+__version__+'-*.json')).read_text());self.assertEqual(report['ok'],not fail)
            if fail:self.assertTrue(json.loads(next(state.glob('health-3.0.16-*.json')).read_text())['ok'])
            else:self.assertEqual(json.loads((state/'rollback-history.json').read_text())[0]['version'],'3.0.16')
            self.assertTrue(any('reset-failed' in a for a in calls))
    def test_exact_direct_update(self):self.scenario(False)
    def test_exact_direct_rollback(self):self.scenario(True)
