"""Local upgrade regression: real directory exchange/transaction, fake daemons/DB."""
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import tempfile
from sunhill_nvr import __version__, upgrade_admin, recovery_upgrade
from sunhill_nvr.release import ReleaseError
from sunhill_nvr.upgrade_system import SystemAdapter
from sunhill_nvr.upgrade_transaction import Operations, recover


def _test_timer_busy_is_success_but_manual_busy_is_error(tmp_path):
    fd=os.open(tmp_path/'manager.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with patch.object(upgrade_admin,'STATE',tmp_path),patch.object(upgrade_admin,'context'):
            assert upgrade_admin.main(['process-inbox'])==0
            with unittest.TestCase().assertRaisesRegex(ReleaseError,'another update'):
                upgrade_admin.main(['apply','/candidate.tar.gz'])
    finally:os.close(fd)


def _test_health_reports_keep_failed_candidate_and_successful_rollback(tmp_path):
    root=tmp_path;current=root/'current';versions=root/'releases';versions.mkdir()
    for v in ('3.0.16','3.0.19'):(versions/v).mkdir()
    current.symlink_to(versions/'3.0.19');state=root/'state';state.mkdir()
    def run(args,**kw):return subprocess.CompletedProcess(args,0)
    adapter=SystemAdapter(root/'config',current,state,root/'maintenance',1000,1000,run,0)
    class Response:
        status=200
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,n):return b'{ "status": "ok" }\n'
    class Opener:
        def open(self,url,**kw):
            if current.resolve().name=='3.0.19' and ':8088' in url:raise TimeoutError()
            return Response()
    with patch.object(SystemAdapter,'_runtime',return_value={'active':['sunhill-media.service','sunhill-recorder.service']}),patch('sunhill_nvr.upgrade_system.urllib.request.build_opener',return_value=Opener()):
        assert not adapter.healthy()
        current.unlink();current.symlink_to(versions/'3.0.16')
        assert adapter.healthy()
    failed=json.loads(next(state.glob('health-3.0.19-*.json')).read_text())
    good=json.loads(next(state.glob('health-3.0.16-*.json')).read_text())
    assert not failed['ok'] and good['ok']
    checks=failed['attempts'][0]['checks']
    assert next(c for c in checks if c['check']=='Web API :8088')['detail']=='TimeoutError'
    assert next(c for c in checks if c['check']=='Media API :8089')['ok']
    assert all(p.stat().st_mode&0o077==0 for p in state.glob('health-*.json'))


def _archive(path):
    name='sunhill-nvr-'+__version__+'/'
    data=f'__version__ = "{__version__}"\n'.encode()
    with tarfile.open(path,'w:gz') as tar:
        for member,body in [('src/sunhill_nvr/__init__.py',data),('release-manifest.json',json.dumps({'version':__version__,'files':{'app/sunhill_nvr/__init__.py':hashlib.sha256(data).hexdigest()}}).encode())]:
            info=tarfile.TarInfo(name+member);info.size=len(body);tar.addfile(info,io.BytesIO(body))


def _test_refresh_then_real_activation_transaction(tmp_path,outcome):
    root=tmp_path;versions=root/'releases';(versions/'3.0.16').mkdir(parents=True)
    current=root/'current';current.symlink_to('releases/3.0.16');state=root/'state';state.mkdir()
    pinned=root/'recovery/app/sunhill_nvr';pinned.mkdir(parents=True);(pinned/'__init__.py').write_text('__version__ = "3.0.1"\n')
    units=root/'units';units.mkdir();name='sunhill-upgrade-recover.service';(units/name).write_bytes(b'old stable unit')
    archive=root/'candidate.tar.gz';_archive(archive)
    db=root/'db';db.write_text('old data');flag=root/'maintenance'
    def command(args,timeout):
        if 'sunhill_nvr.deployment_cli' in args:
            path=Path(args[args.index('--output')+1])/'units';path.mkdir();(path/name).write_bytes(b'old stable unit')
    def migrate_db(candidate):
        db.write_text('new data')
        assert __version__ in (pinned/'__init__.py').read_text()
        if outcome=='crash':raise KeyboardInterrupt
    def backup(dst):dst.write_bytes(db.read_bytes());dst.chmod(0o600)
    ops=Operations(lambda:flag.touch(),lambda:flag.unlink(missing_ok=True),lambda:None,lambda:None,lambda:None,
        lambda:outcome!='fail' or current.resolve().name=='3.0.16',backup,lambda p:db.write_bytes(p.read_bytes()),migrate_db)
    adapter=SimpleNamespace(state=state,maintenance=flag,config_file=root/'config',tls_certificate=root/'cert',system_dir=units,
        _managed_names=lambda:[name],_read_trusted=lambda p:p.read_bytes(),_command=command,_unit_state=lambda u:'inactive',_runtime=lambda:{},operations=lambda:ops)
    kwargs=dict(root=root,versions=versions,current=current)
    if outcome=='ok':recovery_upgrade.apply(adapter,archive,**kwargs)
    elif outcome=='fail':
        with unittest.TestCase().assertRaisesRegex(ReleaseError,'previous version restored'):recovery_upgrade.apply(adapter,archive,**kwargs)
    else:
        with unittest.TestCase().assertRaises(KeyboardInterrupt):recovery_upgrade.apply(adapter,archive,**kwargs)
        assert (state/'transaction.json').exists();assert recover(versions,current,state,ops)
    assert current.resolve().name==(__version__ if outcome=='ok' else '3.0.16')
    assert db.read_text()==('new data' if outcome=='ok' else 'old data')
    assert __version__ in (pinned/'__init__.py').read_text()
    assert '3.0.1' in next(root.glob('recovery-previous-*')).joinpath('app/sunhill_nvr/__init__.py').read_text()
    assert not flag.exists() and not (state/'transaction.json').exists()


def _test_cli_restores_timer_after_candidate_failure(tmp_path, busy=False):
    spec=importlib.util.spec_from_file_location('update_cli_319',Path(__file__).resolve().parents[1]/'scripts/update_cli.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    root=tmp_path;(root/'control/upgrade').mkdir(parents=True)
    archive=root/'package.tar.gz';archive.touch();calls=[];states=iter(['activating','inactive'] if busy else ['inactive'])
    def run(args,**kw):
        calls.append(args)
        if args[1]=='-c':
            Path(args[4]).touch();staged=Path(args[5])/__version__;path=staged/'app/sunhill_nvr';path.mkdir(parents=True);(path/'recovery_upgrade.py').touch()
            return subprocess.CompletedProcess(args,0,str(staged)+'\n')
        if 'show' in args:
            state='active' if args[-1].endswith('.timer') else next(states,'inactive') if args[-1].endswith('apply.service') else 'inactive'
            return subprocess.CompletedProcess(args,0,state+'\n')
        if 'sunhill_nvr.recovery_upgrade' in args:return subprocess.CompletedProcess(args,7)
        return subprocess.CompletedProcess(args,0)
    with patch.object(module,'trusted_package',side_effect=lambda p:p):
        result=module.apply_with_recovery_refresh(root,archive,{},run=run)
    assert result.returncode==7
    assert calls[-1]==['/usr/bin/systemctl','start','sunhill-upgrade-apply.timer']
    assert all(not ('stop' in call and call[-1].endswith('.service')) for call in calls)


class Upgrade319Tests(unittest.TestCase):
    def run_fixture(self, function, *args):
        with tempfile.TemporaryDirectory() as name:function(Path(name),*args)

    def test_timer_busy(self):self.run_fixture(_test_timer_busy_is_success_but_manual_busy_is_error)
    def test_health_reports(self):self.run_fixture(_test_health_reports_keep_failed_candidate_and_successful_rollback)
    @unittest.skipUnless(os.geteuid()==0,'root-owned recovery tree')
    def test_activation(self):self.run_fixture(_test_refresh_then_real_activation_transaction,'ok')
    @unittest.skipUnless(os.geteuid()==0,'root-owned recovery tree')
    def test_rollback(self):self.run_fixture(_test_refresh_then_real_activation_transaction,'fail')
    @unittest.skipUnless(os.geteuid()==0,'root-owned recovery tree')
    def test_interruption(self):self.run_fixture(_test_refresh_then_real_activation_transaction,'crash')
    def test_timer_restoration(self):self.run_fixture(_test_cli_restores_timer_after_candidate_failure)
    def test_wait_for_existing_invocation(self):self.run_fixture(_test_cli_restores_timer_after_candidate_failure,True)
