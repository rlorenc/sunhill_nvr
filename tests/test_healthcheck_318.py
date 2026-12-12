import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from sunhill_nvr import system_audit


ROOT = Path(__file__).resolve().parents[1]


class HealthcheckEntrypointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'scripts').mkdir()
        package = self.root / 'src' / 'sunhill_nvr'
        package.mkdir(parents=True)
        (package / '__init__.py').touch()
        (package / 'system_audit.py').write_text(
            'import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(1)\n'
        )
        for name in ('healthcheck.sh', 'scripts/healthcheck.sh'):
            shutil.copyfile(ROOT / name, self.root / name)

    def invoke(self, name, *args):
        return subprocess.run(['/bin/bash', str(self.root / name), *args],
                              cwd='/', capture_output=True, text=True, timeout=10)

    def test_root_runs_complete_audit_and_preserves_exit_code(self):
        proc = self.invoke('healthcheck.sh')
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), ['--deep-db', '--probe-streams'])

    def test_existing_scripts_path_runs_same_complete_audit(self):
        proc = self.invoke('scripts/healthcheck.sh')
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), ['--deep-db', '--probe-streams'])

    def test_arguments_rejected_not_silently_ignored(self):
        for name in ('healthcheck.sh', 'scripts/healthcheck.sh'):
            proc = self.invoke(name, '--quick')
            self.assertEqual(proc.returncode, 2)
            self.assertIn('bez argumentów', proc.stderr)
            self.assertEqual(proc.stdout, '')

    def test_full_audit_dispatches_every_section(self):
        from unittest.mock import patch
        import contextlib
        import io
        from types import SimpleNamespace
        with patch.object(system_audit, 'run', return_value=SimpleNamespace(
            returncode=0, stdout=json.dumps([system_audit.result('test', 'OK', 'ok')])
        )) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(system_audit.main(['--deep-db', '--probe-streams']), 0)
        self.assertEqual([call.args[0][4] for call in run.call_args_list], list(system_audit.SECTIONS))
        for call in run.call_args_list:
            self.assertIn('--deep-db', call.args[0])
            self.assertIn('--probe-streams', call.args[0])
            self.assertNotIn('--quick', call.args[0])
