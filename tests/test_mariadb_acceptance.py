import sys, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import mariadb_acceptance as acceptance

class AcceptanceGuards(unittest.TestCase):
    def test_refuse_nonroot(self):
        with patch.object(acceptance.os,'geteuid',return_value=1000),patch.object(acceptance.subprocess,'run') as command:
            with self.assertRaisesRegex(RuntimeError,'isolated'):acceptance.require_isolated()
            command.assert_not_called()
    def test_refuse_running_nvr(self):
        with patch.object(acceptance.os,'geteuid',return_value=0),patch.object(acceptance.shutil,'which',return_value='/usr/bin/tool'),patch.object(acceptance.subprocess,'run',return_value=SimpleNamespace(stdout='sunhill-recorder.service loaded active running')):
            with self.assertRaisesRegex(RuntimeError,'active Sunhill'):acceptance.require_isolated()
    def test_refuse_missing_ffmpeg(self):
        with patch.object(acceptance.os,'geteuid',return_value=0),patch.object(acceptance.shutil,'which',return_value=None):
            with self.assertRaisesRegex(RuntimeError,'missing ffmpeg'):acceptance.require_isolated()
