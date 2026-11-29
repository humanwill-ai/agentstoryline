"""Large native import keeps exact source evidence in local state."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock

from analysis.explanation_service import ExplanationService
from analysis.explanation_workflow import load_portable
from tests.test_explanation_workflow import synthetic_bundle
from web.recording import write_recording
from web.render import build_payload, compact_native_bundle


class BoundedRead:
    def __init__(self, handle):
        self.handle = handle
        self.reads = 0

    def read(self, size):
        if not 0 < size <= 1024 * 1024:
            raise AssertionError('upload must read bounded chunks')
        self.reads += 1
        return self.handle.read(size)


class LargeNativeViewerTests(unittest.TestCase):
    def test_native_above_standalone_row_limit_opens_and_reopens_in_pages(self):
        from web.viewer_import import normalize_source

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            source = directory / 'synthetic-snapshot.json'
            stamp = '2026-01-01T12:00:00Z'
            source.write_text(json.dumps({
                'format_version': 3, 'created_at': stamp, 'task_id': 1,
                'tables': {'activity': [
                    {'id': i, 'kind': 'usage', 'created_at': stamp}
                    for i in range(1, 5002)
                ]},
            }))
            _, portable = normalize_source(source, directory / 'state')
            with self.assertRaisesRegex(ValueError, '5000'):
                load_portable(portable)
            service = ExplanationService(portable, directory / 'state')
            packet = service.viewer()
            self.assertEqual(packet['paging']['total_events'], 5002)
            self.assertEqual(len(packet['payload']['bundle']['events']), 1000)
            self.assertFalse(packet['paging']['summary']['full_view_available'])
            last = service.viewer_page({'recording_id': [service.recording_id], 'page': ['6']})
            self.assertEqual(len(last['payload']['bundle']['events']), 2)

    def test_stream_import_compact_export_and_exact_local_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            native = root / 'synthetic.tar'
            full_text = 'synthetic description ' * 440_000
            detail = 'a' * 450 + ' original-only-detail password=synthetic-private'
            source_manifest = json.dumps({
                'format_version': 3, 'task_id': 'synthetic',
                'created_at': '2026-11-01T00:00:00Z',
                'tables': {'activity': [{'id': 'synthetic', 'kind': 'text',
                                         'content': full_text, 'description': detail}]},
            }).encode()
            padding = b' ' * (34 * 1024 * 1024)
            with tarfile.open(native, 'w') as archive:
                for name, content in [('manifest.json', source_manifest), ('files/padding.txt', padding)]:
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    archive.addfile(info, io.BytesIO(content))
            source_digest = hashlib.sha256(native.read_bytes()).hexdigest()
            initial = root / 'initial.json'
            write_recording(build_payload(synthetic_bundle(), {}), initial)
            provider = Mock(side_effect=AssertionError('no provider calls during import'))
            state = root / 'state'
            service = ExplanationService(initial, state, provider=provider)
            with native.open('rb') as handle:
                bounded = BoundedRead(handle)
                result = service.import_native_stream(bounded, native.stat().st_size,
                                                      native.name, service.recording_id)
            self.assertGreater(bounded.reads, 32)
            self.assertEqual(result['recording_id'], service.recording_id)
            self.assertEqual(result['source']['adapter_id'], 'artex')
            marker = service.bundle['manifest']['extensions']['native_source_evidence']
            self.assertEqual(marker['kind'], 'compact-native-view')
            self.assertEqual(marker['event_count'], 2)
            self.assertEqual(marker['source_file']['sha256'], source_digest)
            self.assertNotIn('evidence_text', service.package['payload'])
            portable = root / 'compact.json'
            write_recording(service.package['payload'], portable)
            self.assertLess(portable.stat().st_size, 1024 * 1024)
            self.assertEqual(load_portable(portable)['payload'], service.package['payload'])
            reopened = ExplanationService(portable, state, provider=provider)
            event_id = 'artex.activity.synthetic'
            exact = json.loads(reopened.artifacts.exact_event(event_id))
            self.assertEqual(exact['data']['source_record']['content'], full_text)
            message_id = 'message:' + event_id
            _, request = reopened._next_request([message_id], 'test')
            request_text = json.dumps(request)
            self.assertIn('original-only-detail', request_text)
            self.assertNotIn('synthetic-private', request_text)
            with reopened.artifacts.source_download() as (metadata, handle):
                self.assertEqual(metadata['bytes'], native.stat().st_size)
                digest = hashlib.sha256()
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
                self.assertEqual(digest.hexdigest(), source_digest)
            detached = ExplanationService(portable, root / 'detached', provider=provider)
            self.assertIsNone(detached.artifacts.source_status()['receipt'])
            with self.assertRaises(ValueError):
                detached.artifacts.exact_event(event_id)
            _, detached_request = detached._next_request([message_id], 'test')
            self.assertIn('compact source previews', detached_request['instructions'])
            index_path = reopened.artifacts.directory / 'event-index.json'
            index_path.write_bytes(index_path.read_bytes() + b' ')
            changed = ExplanationService(portable, state, provider=provider)
            with self.assertRaisesRegex(ValueError, 'index unavailable or changed'):
                changed.artifacts.exact_event(event_id)
            provider.assert_not_called()

    def test_compact_projection_keeps_recorded_worker_sessions_exact(self):
        bundle = synthetic_bundle()
        bundle['manifest']['source'] = {'adapter': 'artex'}
        event = bundle['events'][0]
        event['data'] = {
            'source_table': 'activity',
            'content': 'large content ' * 1000,
            'source_record': {'content': 'large row ' * 1000, 'worker': 'work#1',
                              'exploration_id': 'exp1', 'kind': 'text'},
            'recording_metadata': {'text': 'large metadata ' * 1000,
                                   'session_id': 'exp1-worker-i11'},
        }
        projection = compact_native_bundle(bundle, {'kind': 'compact-native-view', 'event_count': 1})
        projected_data = projection['events'][0]['data']
        self.assertEqual(projected_data['recording_metadata']['session_id'], 'exp1-worker-i11')
        self.assertEqual(projected_data['source_record']['worker'], 'work#1')
        self.assertEqual(projected_data['source_record']['exploration_id'], 'exp1')
        flow = build_payload(projection, {})['flow']
        self.assertEqual(flow['participants']['worker_intent_sessions'], 1)
        self.assertEqual(flow['participants']['recorded_worker_slots'], 1)

    def test_incomplete_stream_preserves_active_recording(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            initial = root / 'initial.json'
            write_recording(build_payload(synthetic_bundle(), {}), initial)
            service = ExplanationService(initial, root / 'state')
            original_id = service.recording_id
            with self.assertRaisesRegex(ValueError, 'ended early'):
                service.import_native_stream(io.BytesIO(b'partial'), 100, 'native.tar', original_id)
            self.assertEqual(service.recording_id, original_id)
