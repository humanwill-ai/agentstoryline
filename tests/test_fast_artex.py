"""Deferred evidence work must produce the existing exact native receipt."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from adapters.artex.importer import STREAM_PATH
try:
    import fcntl
except ImportError:
    fcntl = None
INDEXED_SUPPORTED = fcntl is not None and Path('/dev/fd').is_dir()
if INDEXED_SUPPORTED:
    from web.fast_artex import prepare_fast_artex
from web.lazy_artex_import import prepare_lazy_artex


class FastArtexTests(unittest.TestCase):
    def test_large_inventory_is_explicit_and_limited_to_stream(self):
        from web.artifacts import inventory, MAX_FILE_BYTES, MAX_ARTEX_STREAM_BYTES
        marker = {'kind': 'compact-native-view'}
        source = {'adapter': 'artex', 'archive_inventory': [
            {'path': STREAM_PATH, 'bytes': MAX_FILE_BYTES + 1, 'sha256': 'a' * 64},
            {'path': 'files/large.txt', 'bytes': MAX_FILE_BYTES + 1, 'sha256': 'b' * 64}]}
        bundle = {'manifest': {'source': source, 'extensions': {'native_source_evidence': marker}}}
        self.assertEqual(inventory(bundle, full=True), [])
        marker['large_artex_stream'] = True
        self.assertEqual([row['path'] for row in inventory(bundle, full=True)], [STREAM_PATH])
        source['archive_inventory'][0]['bytes'] = MAX_ARTEX_STREAM_BYTES + 1
        self.assertEqual(inventory(bundle, full=True), [])
        source['archive_inventory'][0]['bytes'] = MAX_FILE_BYTES + 1
        source['adapter'] = 'orcareplay'
        self.assertEqual(inventory(bundle, full=True), [])

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_pending_is_separate_and_final_packets_match_existing_import(self):
        stamp = '2026-01-01T00:00:00Z'
        snapshot = {'format_version': 3, 'task_id': 11, 'created_at': stamp,
                    'tables': {'notes': [{'id': i, 'ts': stamp} for i in range(1000)]},
                    'streamed_tables': {'llm_records': STREAM_PATH}}
        message = {'messages': [{'role': 'user', 'content': 'synthetic prompt ' * 22000}]}
        rows = [json.dumps({'id': i, 'ts': stamp, 'request_body': message,
                            'response_body': {'text': 'synthetic response'}}) for i in range(24)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / 'synthetic.tar'
            with tarfile.open(source, 'w') as tar:
                for name, raw in [('manifest.json', json.dumps(snapshot).encode()),
                                  (STREAM_PATH, ('\n'.join(rows) + '\n').encode())]:
                    member = tarfile.TarInfo(name)
                    member.size = len(raw)
                    tar.addfile(member, io.BytesIO(raw))
            source_raw = source.read_bytes()
            receipt = {'bytes': len(source_raw), 'sha256': hashlib.sha256(source_raw).hexdigest()}
            a, b = root / 'pending', root / 'baseline'
            a.mkdir()
            b.mkdir()
            for staging in (a, b):
                (staging / 'native-source.tar').write_bytes(source_raw)
            with patch('web.lazy_artex_import._event_signature', side_effect=AssertionError('early signature')):
                pending, pending_path = prepare_fast_artex(a, a / 'native-source.tar', receipt)
            initial_id = pending.fingerprint
            first = pending.projection.view()
            self.assertTrue(initial_id.startswith('pending-artex-'))
            self.assertFalse((pending_path / 'binding.json').exists())
            refs = pending_path / 'pending-model-refs.ndjson'
            refs_raw = refs.read_bytes()
            refs.write_bytes(refs_raw + b'\n')
            with self.assertRaisesRegex(ValueError, 'references changed'):
                pending.pending.finalize()
            refs.write_bytes(refs_raw)
            retained = pending_path / 'native-source.tar'
            with retained.open('r+b') as output:
                output.write(b'X')
            with self.assertRaisesRegex(ValueError, 'native source changed'):
                pending.pending.finalize()
            retained.write_bytes(source_raw)
            final, path = pending.pending.finalize()
            baseline, _ = prepare_lazy_artex(b, b / 'native-source.tar', receipt, None)
            self.assertEqual(final.fingerprint, baseline.fingerprint)
            self.assertEqual(pending.projection.view(), first)
            self.assertEqual(pending.projection.recording_id, initial_id)
            self.assertEqual(final.projection.summary, baseline.projection.summary)
            for page in range(1, final.projection.total_pages + 1):
                provisional_packet = deepcopy(pending.projection.view(page=page))
                final_packet = deepcopy(final.projection.view(page=page))
                for packet in (provisional_packet, final_packet):
                    packet['payload']['bundle'].pop('manifest')
                    packet['paging'].pop('recording_id')
                self.assertEqual(provisional_packet, final_packet)
            for page in range(1, final.projection.total_pages + 1):
                self.assertEqual(final.projection.view(page=page), baseline.projection.view(page=page))
            self.assertEqual((path / 'event-index.json').read_bytes(),
                             (baseline.path / 'event-index.json').read_bytes())
            self.assertEqual(pending.pending.finalize()[0], final)


class IndexedServiceTests(unittest.TestCase):
    def test_default_routing_and_legacy_overrides(self):
        import os
        from web.viewer_import import indexed_tar_enabled
        new = 'AGENTSTORYLINE_INDEXED_IMPORT'
        previous = 'AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT'
        lazy = 'AGENTSTORYLINE_EXPERIMENTAL_LAZY_IMPORT'
        with patch.dict(os.environ):
            for name in (new, previous, lazy):
                os.environ.pop(name, None)
            self.assertEqual(indexed_tar_enabled('recording.TAR'), INDEXED_SUPPORTED)
            for name in ('recording.tar.zst', 'model.orca.zip', 'rollout.jsonl'):
                self.assertFalse(indexed_tar_enabled(name))
            os.environ[lazy] = '1'
            self.assertFalse(indexed_tar_enabled('recording.tar'))
            os.environ[previous] = '1'
            self.assertEqual(indexed_tar_enabled('recording.tar'), INDEXED_SUPPORTED)
            os.environ[new] = '0'
            self.assertFalse(indexed_tar_enabled('recording.tar'))
            del os.environ[new]
            os.environ[previous] = '0'
            self.assertFalse(indexed_tar_enabled('recording.tar'))

    def fixture(self, root):
        from tests.test_explanation_workflow import synthetic_bundle
        from web.recording import write_recording
        from web.render import build_payload
        from analysis.explanation_service import ExplanationService
        seed = root / 'seed.json'
        write_recording(build_payload(synthetic_bundle(), {}), seed)
        service = ExplanationService(seed, root / 'state')
        stamp = '2026-01-01T00:00:00Z'
        snapshot = {'format_version': 3, 'task_id': 11, 'created_at': stamp,
                    'tables': {'notes': [{'id': i, 'ts': stamp} for i in range(1000)]},
                    'streamed_tables': {'llm_records': STREAM_PATH}}
        message = {'messages': [{'role': 'user', 'content': 'synthetic prompt ' * 22000}]}
        rows = [json.dumps({'id': i, 'ts': stamp, 'request_body': message,
                            'response_body': {'text': 'synthetic response'}}) for i in range(24)]
        source = root / 'synthetic.tar'
        with tarfile.open(source, 'w') as tar:
            for name, raw in [('manifest.json', json.dumps(snapshot).encode()),
                              (STREAM_PATH, ('\n'.join(rows) + '\n').encode())]:
                member = tarfile.TarInfo(name)
                member.size = len(raw)
                tar.addfile(member, io.BytesIO(raw))
        return service, source, message

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_base64_import_uses_default_and_opt_out_preserves_identity(self):
        import base64
        import os
        from web.viewer_import import import_upload

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            for flag in ('AGENTSTORYLINE_INDEXED_IMPORT', 'AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT',
                         'AGENTSTORYLINE_EXPERIMENTAL_LAZY_IMPORT'):
                os.environ.pop(flag, None)
            root = Path(tmp).resolve()
            _, source, _ = self.fixture(root)
            upload = {'filename': source.name, 'source_base64': base64.b64encode(source.read_bytes()).decode()}
            preview, _ = import_upload(upload, root / 'indexed')
            verified, _ = preview.pending.finalize()

            os.environ['AGENTSTORYLINE_INDEXED_IMPORT'] = '0'
            with patch('web.viewer_import._open_indexed', side_effect=AssertionError('indexed path used')):
                synchronous, _ = import_upload(upload, root / 'synchronous')
            self.assertEqual(synchronous.fingerprint, verified.fingerprint)

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_pending_gates_then_cache_reopens_and_alias_expires(self):
        import os
        import threading
        from web.fast_artex import PendingArtex
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        original = PendingArtex.finalize
        def finalize(pending):
            entered.set()
            if not release.wait(15):
                raise AssertionError('verification release timed out')
            return original(pending)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            service, source, message = self.fixture(root)
            original_verify = service._verify_native
            def verify(*args):
                try:
                    return original_verify(*args)
                finally:
                    done.set()
            with patch.object(service, '_verify_native', side_effect=verify), patch.object(PendingArtex, 'finalize', finalize), patch.dict(os.environ, AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT='1'):
                with source.open('rb') as stream:
                    service.import_native_stream(stream, source.stat().st_size, source.name, service.recording_id)
                preview = service.recording_id
                self.assertTrue(entered.wait(5))
                self.assertEqual(service.index_status()['state'], 'verifying')
                initial = service.viewer()
                self.assertTrue(initial['paging']['verification_pending'])
                for operation in (lambda: service.package, service.require_verified):
                    with self.assertRaises(ValueError):
                        operation()
                target = service.viewer_page({'recording_id': [preview], 'event_id': ['artex.llm_records.23.request']})
                self.assertTrue(target['paging']['verification_pending'])
                release.set()
                self.assertTrue(done.wait(15))
                self.assertEqual(service.index_status()['state'], 'ready')
                final_id = service.recording_id
                self.assertNotEqual(preview, final_id)
                self.assertTrue(service.matches_recording(preview))
                after = service.viewer_page({'recording_id': [preview], 'page': ['1']})
                self.assertNotIn('verification_pending', after['paging'])
                self.assertEqual(after['payload']['bundle']['events'], initial['payload']['bundle']['events'])
                exact = service.artifacts.event_record('artex.llm_records.23.request')
                self.assertEqual(exact['data']['request'], message)
                from analysis.explanation_store import AnnotationStore
                materialized = service.package
                bundle, flow = (materialized['payload'][key] for key in ('bundle', 'flow'))
                message_row = flow['messages'][-1]
                annotation = {'version': 1, 'run_id': bundle['manifest']['run_id'],
                    'bundle_sha256': final_id,
                    'provenance': {'method': 'offline-development-worker', 'model': 'offline', 'provider': 'offline'},
                    'annotations': [{'message_id': message_row['id'], 'text': 'A synthetic observation.',
                        'basis': 'recorded_purpose', 'event_ids': message_row['event_ids']}]}
                stored = AnnotationStore(service.state_dir).seed(bundle, flow, annotation)
                # Reopening uses the persistent index and discards the earlier preview alias.
                with patch('web.fast_artex.prepare_fast_artex', side_effect=AssertionError('cache miss')):
                    with source.open('rb') as stream:
                        service.import_native_stream(stream, source.stat().st_size, source.name, final_id)
                self.assertEqual(service.recording_id, final_id)
                self.assertFalse(service.matches_recording(preview))
                annotated = service.viewer_page({'recording_id': [final_id],
                    'event_id': [message_row['event_ids'][0]]})
                self.assertEqual(annotated['payload']['explanations']['annotations'], stored['annotations'])

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_http_preview_and_verified_operations(self):
        import os
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from analysis.explanation_service import make_server
        from web.fast_artex import PendingArtex

        release, finished = threading.Event(), threading.Event()
        finalize = PendingArtex.finalize

        def wait_for_release(pending):
            if not release.wait(20):
                raise AssertionError('verification release timed out')
            return finalize(pending)

        with tempfile.TemporaryDirectory() as tmp:
            service, source, _ = self.fixture(Path(tmp).resolve())
            original_verify = service._verify_native
            def verify(*args):
                try:
                    return original_verify(*args)
                finally:
                    finished.set()

            with make_server(service) as server, patch.object(service, '_verify_native', verify), \
                    patch.object(PendingArtex, 'finalize', wait_for_release), \
                    patch.dict(os.environ, AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT='1'):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                headers = {'Origin': base, 'X-TraceForge-Token': service.token}
                try:
                    request = Request(base + '/api/import-native', data=source.read_bytes(), headers={
                        **headers, 'Content-Type': 'application/octet-stream',
                        'X-TraceForge-Filename': source.name, 'X-TraceForge-Recording-Id': service.recording_id})
                    with urlopen(request, timeout=10) as response:
                        preview = json.load(response)['recording_id']
                    query = '?recording_id=' + preview
                    event = Request(base + '/api/native-event', headers={**headers, 'Content-Type': 'application/json'},
                                    data=json.dumps({'event_id': 'artex.llm_records.23.request',
                                                     'recording_id': preview}).encode())
                    for path in ('/api/viewer/export' + query, '/?view=full', '/api/history', '/api/recording'):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(base + path, timeout=5)
                        self.assertEqual(error.exception.code, 409)
                        error.exception.close()
                    with self.assertRaises(HTTPError) as error:
                        urlopen(event, timeout=5)
                    self.assertEqual(error.exception.code, 409)
                    error.exception.close()
                    with urlopen(base + '/api/viewer/page' + query + '&page=2', timeout=5) as response:
                        self.assertTrue(json.load(response)['paging']['verification_pending'])
                    release.set()
                    self.assertTrue(finished.wait(15))
                    with urlopen(base + '/api/index-status' + query, timeout=5) as response:
                        status = json.load(response)
                    self.assertEqual(status['state'], 'ready')
                    self.assertNotEqual(status['recording_id'], preview)
                    with urlopen(event, timeout=5) as response:
                        self.assertEqual(json.load(response)['id'], 'artex.llm_records.23.request')
                finally:
                    release.set()
                    server.shutdown()
                    thread.join(5)
                    finished.wait(15)

    @unittest.skipUnless(INDEXED_SUPPORTED, "Indexed imports require fcntl and /dev/fd")
    def test_failed_verification_exposes_status_and_keeps_evidence_gated(self):
        import os
        import threading
        from web.fast_artex import PendingArtex
        done = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            service, source, _ = self.fixture(Path(tmp).resolve())
            original = service._verify_native
            def verify(*args):
                try:
                    return original(*args)
                finally:
                    done.set()
            with patch.object(service, '_verify_native', side_effect=verify), patch.object(PendingArtex, 'finalize', side_effect=ValueError('synthetic corruption')), patch.dict(os.environ, AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT='1'):
                with source.open('rb') as stream:
                    service.import_native_stream(stream, source.stat().st_size, source.name, service.recording_id)
                self.assertTrue(done.wait(15))
                self.assertEqual(service.index_status()['state'], 'failed')
                self.assertIn('error', service.index_status())
                with self.assertRaises(ValueError):
                    service.require_verified()


if __name__ == '__main__':
    unittest.main()
