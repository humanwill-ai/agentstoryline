"""Byte parity with the complete JSON encodings used for recording identity."""
import hashlib
import json
import tempfile
import unittest

from analysis.explanations import recording_fingerprint
from web.lazy_artex_import import _LogicalEvidence, _encoded


class StreamedEncodingTests(unittest.TestCase):
    def test_canonical_fingerprint_preserves_all_fields_and_unicode(self):
        bundle = {'z': ['☃😀\\\n"' * 70000, None, True, 1.25],
                  'a': {'unrelated_extension': {'every_field': [1, 2, 3]}}}
        expected = json.dumps(bundle, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'), allow_nan=False).encode('utf-8')
        self.assertEqual(recording_fingerprint(bundle), hashlib.sha256(expected).hexdigest())
        bundle['a']['unrelated_extension']['every_field'].append(4)
        self.assertNotEqual(recording_fingerprint(bundle), hashlib.sha256(expected).hexdigest())
        with self.assertRaises(ValueError):
            recording_fingerprint({'nonfinite': float('nan')})

    def test_event_stream_matches_canonical_encoding_at_threshold(self):
        events = [{'extra': ['escaped "\\"', chr(0x1f600)], 'id': i} for i in range(1000)]
        bundle = {'manifest': {'name': 'synthetic'}, 'events': events}
        expected = json.dumps(bundle, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'), allow_nan=False).encode('utf-8')
        self.assertEqual(recording_fingerprint(bundle), hashlib.sha256(expected).hexdigest())

    def test_scratch_json_matches_original_encoding_for_small_and_large_rows(self):
        cases = [dict(small='☃', values=[None, True, 2.5]),
                 {'large': '☃😀\\\n"' * 70000, 'nested': {'a': False}},
                 {'many': list(range(5000))}]
        with tempfile.TemporaryFile() as scratch:
            evidence = _LogicalEvidence(scratch)
            for value in cases:
                offset, size = evidence._store_json(value)
                end = scratch.tell()
                scratch.seek(offset)
                self.assertEqual(scratch.read(size), _encoded(value))
                scratch.seek(end)
