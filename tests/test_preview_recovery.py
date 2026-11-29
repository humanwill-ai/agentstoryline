"""Synthetic private preview ownership survives process interruption safely."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    import fcntl
except ImportError:
    raise unittest.SkipTest("Indexed native storage requires fcntl")
if not Path('/dev/fd').is_dir():
    raise unittest.SkipTest("Indexed native storage requires /dev/fd")

from web.fast_artex import (_lease_preview, _preview_prefix,
                            cleanup_abandoned_previews, _PREVIEW_LEASE)


class PreviewRecoveryTests(unittest.TestCase):
    receipt = {'sha256': 'a' * 64, 'bytes': 42}

    def test_killed_owner_reclaimed_but_active_same_source_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = '''
import json, sys
from pathlib import Path
from web.fast_artex import _lease_preview
stage = Path(sys.argv[1]) / 'stage'
stage.mkdir()
(stage / 'private-source').write_text('synthetic private data')
path, lease = _lease_preview(stage, json.loads(sys.argv[2]))
print(path, flush=True)
sys.stdin.read()
'''
            child = subprocess.Popen([sys.executable, '-c', script, tmp, json.dumps(self.receipt)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                preview = Path(child.stdout.readline().strip())
                self.assertTrue(preview.is_dir())
                cleanup_abandoned_previews(root, self.receipt)
                self.assertTrue(preview.is_dir())
                child.kill()
                child.wait(timeout=10)
                cleanup_abandoned_previews(root, dict(self.receipt, bytes=43))
                self.assertTrue(preview.is_dir())
                cleanup_abandoned_previews(root, self.receipt)
                self.assertFalse(preview.exists())
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)

    def test_legacy_unleased_final_and_symlink_paths_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = _preview_prefix(self.receipt)
            legacy = root / ('.preview-' + 'b' * 32)
            unleased = root / (prefix + 'c' * 32)
            final = root / ('d' * 32)
            for path in (legacy, unleased, final):
                path.mkdir()
                (path / 'source').write_text('synthetic')
            linked = root / (prefix + 'e' * 32)
            linked.symlink_to(final, target_is_directory=True)
            special = root / (prefix + 'f' * 32)
            special.mkdir()
            os.mkfifo(special / _PREVIEW_LEASE)
            (unleased / _PREVIEW_LEASE).symlink_to(final / 'source')
            cleanup_abandoned_previews(root, self.receipt)
            for path in (legacy, unleased, final, linked, special):
                self.assertTrue(path.exists())

    def test_renamed_final_directory_retained_after_lease_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / 'stage'
            stage.mkdir()
            preview, lease = _lease_preview(stage, self.receipt)
            final = root / ('f' * 32)
            preview.rename(final)
            (final / _PREVIEW_LEASE).unlink()
            lease.close()
            cleanup_abandoned_previews(root, self.receipt)
            self.assertTrue(final.is_dir())
