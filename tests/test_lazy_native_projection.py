"""Exact page semantics for the deliberately limited native prototype."""
import unittest
from unittest.mock import patch

from analysis.narrative import build_observed_timeline
from tests.test_paged_recording import recording
from web.lazy_native import NativeProjection
from web.paged_recording import PagedRecording
from web.render import build_payload


class NativeProjectionTests(unittest.TestCase):
    def test_packets_and_seek_match_complete_builder(self):
        bundle = recording()
        bundle['events'][1001].update(kind='tool.start', tool='synthetic.local', call_id='synthetic-call')
        bundle['events'][1001]['data'] = {'arguments': {'text': 'synthetic parameters', 'count': 9007199254740993}}
        bundle['manifest']['extensions']['native_source_evidence'] = {
            'kind': 'compact-native-view', 'event_count': len(bundle['events'])}
        narrative = build_observed_timeline(bundle)
        baseline = build_payload(bundle, narrative)
        package = {'format': 'traceforge-recording', 'version': 1,
                   'attachments': [], 'payload': baseline}
        index = PagedRecording(baseline, 'synthetic')
        with patch('web.render.build_payload', side_effect=AssertionError('full payload construction')):
            prototype = NativeProjection(bundle, narrative, 'synthetic')
            for page in range(1, index.total_pages + 1):
                self.assertEqual(prototype.view(page=page), index.view(package, page))
        for event in bundle['events'][::131]:
            self.assertEqual(prototype.locate(event_id=event['id']),
                             index.locate(event_id=event['id']))
        for elapsed in (0, 500, 1000, 99999999):
            self.assertEqual(prototype.locate(elapsed_ms=elapsed), index.locate(elapsed_ms=elapsed))
        self.assertNotIn('manifest_text', prototype.package['payload'])
        self.assertNotIn('evidence_text', prototype.package['payload'])
        self.assertNotIn('pacing', prototype.package['payload']['flow'])
        deferred = prototype.index.messages['event-1001']
        self.assertEqual(deferred['parameters_text'], '')
        selected_page, _ = prototype.locate(event_id='event-1001')
        displayed = next(item for item in prototype.view(page=selected_page)['payload']['flow']['messages']
                         if item['id'] == deferred['id'])
        self.assertIn('9007199254740993', displayed['parameters_text'])
        # Explicit limitation: semantic messages are still global and eager.
        self.assertEqual(len(prototype.package['payload']['flow']['messages']), len(bundle['events']))

    def test_requires_external_evidence(self):
        with self.assertRaisesRegex(ValueError, 'externally retained'):
            NativeProjection(recording(), {}, 'synthetic')


if __name__ == '__main__':
    unittest.main()
