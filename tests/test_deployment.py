import os,stat,tempfile,unittest
from pathlib import Path
from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr.config import parse
from sunhill_nvr.deployment import generate,preflight_unit_targets
class DeploymentTests(unittest.TestCase):
 def test_generates_units_without_replacing_existing_files(self):
    cfg=parse({'mariadb':{'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_test_unit','user':'sunhill_unit','password_file':'/etc/sunhill/mariadb.password'},'hostname':'nvr.example.com','database':'/var/lib/sunhill/db.sqlite','archive':'/home/store/kamery','staging':'/home/store/staging','exports':'/home/store/exports','archive_lock':'/var/lib/sunhill/archive.lock','activity_socket':'/run/sunhill/activity.sock','control_state':'/opt/sunhill-nvr/control','timezone':'Europe/Warsaw','minimum_free':10_000_000_000,'free_buffer':5_000_000_000})
    with tempfile.TemporaryDirectory() as t:
        root=Path(t);generate(cfg,root);self.assertTrue((root/'units/sunhill-web.service').is_file());self.assertTrue((root/'nginx.conf').is_file())
        import json
        from sunhill_nvr import lifecycle
        manifest=json.loads((root/'lifecycle.json').read_text());self.assertEqual(manifest,lifecycle.default(rtsp_only=True))
        lifecycle.validate(manifest,{p.name for p in (root/'units').iterdir()})
        with self.assertRaises(FileExistsError):generate(cfg,root)
    with tempfile.TemporaryDirectory() as t:
        root=Path(t);generate(cfg,root,tls_certificate=Path('/opt/sunhill-nvr/config/tls/fullchain.pem'),tls_key=Path('/opt/sunhill-nvr/config/tls/key.pem'))
        self.assertIn('listen 443 ssl;',(root/'nginx.conf').read_text())
 def test_auxiliary_priorities_preserve_recording_and_rotation(self):
    from sunhill_nvr.units import render
    cfg=parse({'mariadb':{'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_test_unit','user':'sunhill_unit','password_file':'/etc/sunhill/mariadb.password'},'hostname':'nvr.example.com','database':'/var/lib/sunhill/db.sqlite','archive':'/home/store/kamery','staging':'/home/store/staging','exports':'/home/store/exports','archive_lock':'/var/lib/sunhill/archive.lock','activity_socket':'/run/sunhill/activity.sock','control_state':'/opt/sunhill-nvr/control','timezone':'Europe/Warsaw','minimum_free':10_000_000_000,'free_buffer':5_000_000_000})
    units=render(cfg)
    for service,cpu,io,nice in [('recorder',300,300,0),('retention',200,200,0),('backup',50,50,5),('export',40,40,8)]:
        unit=units[f'sunhill-{service}.service']
        self.assertIn(f'CPUWeight={cpu}\nIOWeight={io}\n',unit)
        self.assertIn(f'Nice={nice}\n',unit)
        self.assertNotIn('CPUQuota=',unit)

 def test_generated_files_remain_trusted_with_permissive_umask(self):
    from sunhill_nvr.upgrade_system import SystemAdapter
    cfg=parse({'mariadb':{'unix_socket':'/run/mysqld/mysqld.sock','database':'sunhill_test_unit','user':'sunhill_unit','password_file':'/etc/sunhill/mariadb.password'},'hostname':'nvr.example.com','database':'/var/lib/sunhill/db.sqlite','archive':'/home/store/kamery','staging':'/home/store/staging','exports':'/home/store/exports','archive_lock':'/var/lib/sunhill/archive.lock','activity_socket':'/run/sunhill/activity.sock','control_state':'/opt/sunhill-nvr/control','timezone':'Europe/Warsaw','minimum_free':10_000_000_000,'free_buffer':5_000_000_000})
    with tempfile.TemporaryDirectory() as t:
        root=Path(t)
        previous=os.umask(0)
        try:generate(cfg,root)
        finally:os.umask(previous)
        for file in [* (root/'units').iterdir(),root/'nginx.conf',root/'lifecycle.json']:
            with self.subTest(file=file.name):
                self.assertEqual(stat.S_IMODE(file.stat().st_mode),0o600)
                self.assertEqual(SystemAdapter._read_trusted(file),file.read_bytes())
 def test_preflight_rejects_existing_and_dangling_unit_without_changes(self):
    with tempfile.TemporaryDirectory() as t:
        root=Path(t);generated=root/'generated';generated.mkdir();system=root/'system';system.mkdir()
        unit=generated/'sunhill-web.service';unit.write_text('unit')
        preflight_unit_targets(generated,system)
        existing=system/unit.name;existing.write_text('existing')
        with self.assertRaises(FileExistsError):preflight_unit_targets(generated,system)
        self.assertEqual(existing.read_text(),'existing');existing.unlink()
        existing.symlink_to(system/'missing')
        with self.assertRaises(FileExistsError):preflight_unit_targets(generated,system)
        self.assertTrue(existing.is_symlink())
if __name__=='__main__':unittest.main()
