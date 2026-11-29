"""Exercise native viewer activation through the service and local HTTP API."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from analysis.explanation_service import ExplanationService, make_server
from analysis.explanation_store import AnnotationStore
from web.paged_recording import DiskPagedRecording, PAGE_SIZE
from web.recording import PortableCapacityError
from web.viewer_import import PreparedNative, normalize_source


def artex_source(task_id, row_count=PAGE_SIZE):
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    return json.dumps({
        'format_version': 3, 'created_at': start.isoformat(), 'task_id': task_id,
        'tables': {
            'synthetic': [{'id': sequence, 'ts': (start + timedelta(seconds=sequence + 1)).isoformat(),
                           'detail': 'Only synthetic observations'} for sequence in range(row_count)],
            'llm_records': [{'id': 1, 'ts': (start + timedelta(seconds=row_count + 1)).isoformat(),
                             'request_body': {'messages': []}, 'response_body': {'content': []},
                             'raw_request': 'Synthetic raw request 样例'}],
        },
    }).encode()


class DiskNativeServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / 'state'
        self.provider = Mock(side_effect=AssertionError('Native paging must remain offline'))

    def native(self, task_id):
        source = self.root / f'source-{task_id}.json'
        source.write_bytes(artex_source(task_id))
        return normalize_source(source, self.state)

    def test_native_projection_hydrates_with_annotations_and_portable_cannot_spoof_reader(self):
        prepared, path = self.native(1)
        self.assertIsInstance(prepared, PreparedNative)
        self.assertTrue(prepared.portable)
        bundle = prepared['payload']['bundle']
        flow = prepared['payload']['flow']
        message = flow['messages'][-1]
        event_id = message['event_ids'][0]
        annotation = {
            'version': 1, 'run_id': bundle['manifest']['run_id'], 'bundle_sha256': prepared.fingerprint,
            'provenance': {'method': 'offline-development-worker', 'model': 'offline', 'provider': 'offline'},
            'annotations': [{'message_id': message['id'], 'text': 'A synthetic observation.',
                             'basis': 'recorded_purpose', 'event_ids': [event_id]}],
        }
        stored = AnnotationStore(self.state).seed(bundle, flow, annotation)
        service = ExplanationService(prepared, self.state, provider=self.provider)
        self.assertIsInstance(service.paging, DiskPagedRecording)
        self.assertIsNone(service._cached_package)
        self.assertEqual(service.snapshot()['coverage']['annotated'], 1)
        page = service.viewer_page({'recording_id': [service.recording_id], 'event_id': [event_id]})
        self.assertEqual(page['payload']['explanations']['annotations'], stored['annotations'])
        self.assertIsNone(service._cached_package)
        self.assertEqual(service.package, dict(prepared, payload=dict(prepared['payload'], explanations=stored)))
        reloaded = service.viewer_page({'recording_id': [service.recording_id],
                                       'page': [str(page['paging']['page'])]})
        self.assertEqual(reloaded['payload']['explanations']['annotations'], stored['annotations'])

        forgery = self.root / 'portable-like.json'
        forgery.write_text(json.dumps(dict(prepared, fingerprint='spoofed', path=str(path), portable=False)))
        with self.assertRaisesRegex(ValueError, 'unsupported portable recording envelope'):
            ExplanationService(forgery, self.state, provider=self.provider)
        forged_payload = dict(prepared['payload'], fingerprint='spoofed', path=str(path), portable=False)
        forgery.write_text(json.dumps(dict(prepared, payload=forged_payload)))
        isolated = ExplanationService(forgery, self.root / 'other-state', provider=self.provider)
        self.assertEqual(isolated.recording_id, service.recording_id)
        self.assertTrue(isolated.portable_export_available)
        self.assertIsNone(isolated.artifacts.receipt)
        with self.assertRaisesRegex(ValueError, 'Exact event unavailable'):
            isolated.artifacts.exact_event(event_id)
        self.provider.assert_not_called()

    def test_native_capacity_fallback_serves_page_seek_exact_and_guards_switch(self):
        with patch('web.viewer_import.write_native_recording', side_effect=PortableCapacityError('synthetic structure overflow')):
            prepared, path = self.native(2)
        self.assertFalse(prepared.portable)
        with path.open('rb') as handle:
            self.assertEqual(handle.read(16), b'SQLite format 3\0')
        service = ExplanationService(prepared, self.state, provider=self.provider)
        recording_id = service.recording_id
        reader = service.paging
        event_id = 'artex.llm_records.1.request'
        server = make_server(service)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'

        def get(path, **query):
            with urlopen(base + path + '?' + urlencode(dict(query, recording_id=recording_id)), timeout=3) as response:
                return json.load(response)

        first = get('/api/viewer/page', page=1)
        self.assertFalse(first['paging']['summary']['portable_export_available'])
        reached = get('/api/viewer/page', event_id=event_id)
        self.assertEqual(reached['paging']['target_event_id'], event_id)
        self.assertEqual(reached['paging']['page'], 2)
        elapsed = reached['paging']['event_elapsed_ms'][event_id]
        self.assertEqual(get('/api/viewer/page', elapsed_ms=elapsed)['paging']['target_event_id'], event_id)

        exact = Request(base + '/api/native-event',
                        data=json.dumps({'recording_id': recording_id, 'event_id': event_id}).encode(),
                        headers={'Origin': base, 'X-TraceForge-Token': service.token,
                                 'Content-Type': 'application/json'})
        with urlopen(exact, timeout=3) as response:
            event = json.load(response)
        self.assertEqual(event['data']['source_record']['raw_request'], 'Synthetic raw request 样例')
        with self.assertRaises(HTTPError) as rejected:
            get('/api/viewer/export')
        self.assertEqual(rejected.exception.code, 413)
        rejected.exception.close()
        self.assertIsNone(service._cached_package)

        incoming = artex_source(3)
        with patch.object(DiskPagedRecording, 'create_in', side_effect=ValueError('synthetic index failure')):
            with self.assertRaisesRegex(ValueError, 'synthetic index failure'):
                service.import_native_stream(BytesIO(incoming), len(incoming), 'new.json', recording_id)
        self.assertEqual(service.recording_id, recording_id)
        self.assertIs(service.paging, reader)
        self.assertEqual(get('/api/viewer/page', event_id=event_id), reached)
        self.provider.assert_not_called()
