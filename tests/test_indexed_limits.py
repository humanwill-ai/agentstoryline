"""Synthetic capacity policy and routing checks without large allocations."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.indexed_limits import MIB, MAX_INDEXED_TAR_BYTES, indexed_tar_limit_bytes
from web import viewer_import
from web.artifacts import inventory
from adapters.artex.lazy_source import import_artex_lazy_for_viewer, finalize_artex_member_range


try:
    import fcntl
except ImportError:
    fcntl = None
INDEXED_SUPPORTED = fcntl is not None and Path('/dev/fd').is_dir()


class IndexedLimitTests(unittest.TestCase):
    def test_only_supported_environment_values(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(indexed_tar_limit_bytes(), 600 * MIB)
        for value in ('192', '600'):
            with patch.dict(os.environ, AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB=value):
                self.assertEqual(indexed_tar_limit_bytes(), int(value) * MIB)
        for value in ('', '601', '64', '0', '-1', '600.0', ' 600', '0600'):
            with self.subTest(value=value), patch.dict(os.environ, AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB=value):
                with self.assertRaisesRegex(ValueError, 'must be 192 or 600'):
                    indexed_tar_limit_bytes()

    def test_override_reaches_import_and_finalize_module(self):
        script = ('from web.viewer_import import INDEXED_TAR_BYTES; '
                  'assert INDEXED_TAR_BYTES == 600 * 1024 * 1024')
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True,
                                env={**os.environ, 'AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB': '600'})
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_finalize_module_receives_limit(self):
        from web.fast_artex import INDEXED_TAR_BYTES
        self.assertEqual(INDEXED_TAR_BYTES, indexed_tar_limit_bytes())

    def test_stream_admission_only_widens_enabled_plain_tar(self):
        class ReceivingReached(Exception):
            pass
        class Stream:
            def read(self, size):
                raise ReceivingReached()
        with tempfile.TemporaryDirectory() as temp, patch.object(viewer_import, 'INDEXED_TAR_BYTES', 600 * MIB), \
                patch.dict(os.environ, AGENTSTORYLINE_INDEXED_IMPORT='1'):
            for size in (192 * MIB + 1, 600 * MIB):
                expected = ReceivingReached if INDEXED_SUPPORTED else ValueError
                with self.assertRaises(expected):
                    viewer_import.import_stream(Stream(), size, 'synthetic.tar', temp)
            for name, size in [('synthetic.tar', 600 * MIB + 1), ('synthetic.tar.zst', 64 * MIB + 1),
                               ('synthetic.orca', 64 * MIB + 1), ('synthetic.jsonl', 64 * MIB + 1),
                               ('synthetic.json', 128 * MIB + 1)]:
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'upload limit'):
                    viewer_import.import_stream(Stream(), size, name, temp)
            with patch.dict(os.environ, AGENTSTORYLINE_INDEXED_IMPORT='0'):
                with self.assertRaisesRegex(ValueError, 'upload limit'):
                    viewer_import.import_stream(Stream(), 64 * MIB + 1, 'synthetic.tar', temp)

    def test_retained_evidence_uses_fixed_supported_ceiling(self):
        stream = {'path': 'database/llm_records.ndjson', 'sha256': 'a' * 64, 'bytes': 600 * MIB}
        other = {'path': 'files/other', 'sha256': 'b' * 64, 'bytes': 64 * MIB + 1}
        marker = {'kind': 'compact-native-view', 'large_artex_stream': True}
        bundle = {'manifest': {'source': {'adapter': 'artex', 'archive_inventory': [stream, other]},
                               'extensions': {'native_source_evidence': marker}}}
        with patch.dict(os.environ, AGENTSTORYLINE_INDEXED_TAR_LIMIT_MIB='192'):
            self.assertEqual(inventory(bundle, full=True), [stream])
        stream['bytes'] += 1
        self.assertEqual(inventory(bundle, full=True), [])

    def test_lazy_reader_rejects_above_supported_ceiling_before_open(self):
        with self.assertRaisesRegex(ValueError, 'invalid explicit lazy archive limits'):
            import_artex_lazy_for_viewer('absent.tar', 'absent', lambda *_: None,
                                        max_archive_bytes=MAX_INDEXED_TAR_BYTES + 1)
        with self.assertRaisesRegex(ValueError, 'invalid explicit lazy archive limits'):
            finalize_artex_member_range('absent', {}, max_source_bytes=MAX_INDEXED_TAR_BYTES + 1)


if __name__ == '__main__':
    unittest.main()
