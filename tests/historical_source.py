"""Pinned application trees from the original release bundle, for upgrade tests.

Rebuild in that history with
printf '%s\\n' 7cd4628:src/sunhill_nvr 94f67b2:src/sunhill_nvr | \\
    git pack-objects --stdout --revs --compression=9 >tests/fixtures/upgrade-sources.pack
The GitHub mirror has different commit IDs and lacks the old recovery version.
"""
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile
import tempfile

TREES = {
    '3.0.1': '7757f192130afa29364c8df7f51cac85b503bb5c',
    '3.0.16': '46eda02afb0ec6bd4981fcb73fe52c1cf80f4cd5',
}
PACK_SHA256 = 'a8b68e09732002dfdb3c12c4b9f2acd1bc034341b7e63da752bc092851786c8b'


def extract_application(version, target):
    """Check and unpack one exact tree without using the runner's checkout."""
    tree = TREES[version]
    pack = Path(__file__).with_name('fixtures').joinpath('upgrade-sources.pack').read_bytes()
    if hashlib.sha256(pack).hexdigest() != PACK_SHA256:
        raise ValueError('Historical application pack checksum mismatch')
    with tempfile.TemporaryDirectory() as repo:
        subprocess.run(['git', 'init', '--bare', '--quiet', '--object-format=sha1', repo], check=True)
        subprocess.run(['git', '-C', repo, 'index-pack', '--stdin', '--strict'],
                       input=pack, stdout=subprocess.DEVNULL, check=True)
        data = subprocess.check_output(['git', '-C', repo, 'archive', '--prefix=src/sunhill_nvr/', tree])
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(target, filter='data')
    if f'__version__ = "{version}"' not in (target / 'src/sunhill_nvr/__init__.py').read_text():
        raise ValueError('Historical application version mismatch')
