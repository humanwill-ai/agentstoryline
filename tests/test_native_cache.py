"""Synthetic local persistent native cache verification."""
import hashlib
import tempfile
from pathlib import Path
import unittest

try:
    import fcntl
except ImportError:
    raise unittest.SkipTest("Indexed native storage requires fcntl")
if not Path('/dev/fd').is_dir():
    raise unittest.SkipTest("Indexed native storage requires /dev/fd")

from web.native_cache import NativeCache
from web.viewer_import import normalize_source


class NativeCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.state = self.root / 'state'
        source = self.root / 'rollout.jsonl'
        raw = b'{"timestamp":"2026-01-01T00:00:00Z","type":"session_meta","payload":{"id":"synthetic","originator":"codex","timestamp":"2026-01-01T00:00:00Z","cwd":"/synthetic"}}\n'
        raw += b'{"timestamp":"2026-01-01T00:00:01Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Synthetic observation"}]}}\n'
        source.write_bytes(raw)
        self.receipt = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        self.prepared, self.path = normalize_source(source, self.state)

    def test_restart_hydration_pages_and_source_binding(self):
        cached, _ = NativeCache(self.state).publish(self.prepared, self.receipt)
        loaded, path = NativeCache(self.state).lookup(self.receipt)
        self.assertEqual(path, self.path)
        self.assertEqual(loaded.fingerprint, self.prepared.fingerprint)
        self.assertEqual(loaded.projection.read_bundle(loaded['payload']['bundle']['manifest']),
                         self.prepared['payload']['bundle'])
        self.assertEqual(cached.projection.summary, loaded.projection.summary)
        self.assertTrue(loaded.cache_hit)
        self.assertEqual(loaded['payload']['flow'], {})
        self.assertEqual(loaded.projection.event_ids(),
                         {event['id'] for event in self.prepared['payload']['bundle']['events']})
        self.assertEqual(loaded.projection.view(loaded)['payload']['bundle']['events'],
                         self.prepared['payload']['bundle']['events'])
        (self.path.parent / 'artifact-binding.json').write_text('{}')
        self.assertIsNone(NativeCache(self.state).lookup(self.receipt))

    def test_upload_cannot_publish_and_index_symlink_misses(self):
        cache = NativeCache(self.state)
        with self.assertRaises(TypeError):
            cache.publish(dict(self.prepared), self.receipt)
        cache.publish(self.prepared, self.receipt)
        index = next(cache.root.glob('*/pages.sqlite3'))
        saved = self.root / 'saved.sqlite3'
        index.rename(saved)
        index.symlink_to(saved)
        self.assertIsNone(cache.lookup(self.receipt))

    def test_corrupt_index_and_source_key_miss(self):
        cache = NativeCache(self.state)
        loaded, _ = cache.publish(self.prepared, self.receipt)
        changed = dict(self.receipt, bytes=self.receipt['bytes'] + 1)
        self.assertIsNone(cache.lookup(changed))
        index = loaded.projection.path
        with index.open('r+b') as stream:
            stream.seek(100)
            stream.write(b'changed!')
        self.assertIsNone(cache.lookup(self.receipt))
        with self.assertRaisesRegex(ValueError, 'changed'):
            loaded.projection.read_bundle(loaded['payload']['bundle']['manifest'])
        # A bad previous entry must not prevent a fresh import from working.
        fresh, _ = cache.publish(self.prepared, self.receipt)
        self.assertTrue(fresh.cache_hit)
        self.assertIsNotNone(cache.lookup(self.receipt))

    def test_concurrent_publish_keeps_one_complete_entry(self):
        from concurrent.futures import ThreadPoolExecutor
        cache = NativeCache(self.state)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: cache.publish(self.prepared, self.receipt), range(2)))
        self.assertEqual(results[0][0].fingerprint, results[1][0].fingerprint)
        self.assertIsNotNone(cache.lookup(self.receipt))
        self.assertEqual(len(list(cache.root.glob('*/pages.sqlite3'))), 1)

    def test_empty_events_cache_can_enumerate_and_hydrate(self):
        from web.viewer_import import PreparedNative
        # This recording is deliberately synthetic and empty after normalization.
        source = self.root / 'empty.jsonl'
        raw = b'{"timestamp":"2026-01-01T00:00:00Z","type":"session_meta","payload":{"id":"empty","originator":"codex"}}\n'
        source.write_bytes(raw)
        prepared, _ = normalize_source(source, self.state)
        receipt = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        cached, _ = NativeCache(self.state).publish(prepared, receipt)
        self.assertEqual(cached.projection.event_ids(), set())
        self.assertEqual(cached.projection.read_bundle(cached['payload']['bundle']['manifest'])['events'], [])

    def test_sqlite_connection_closes_when_request_fails(self):
        import sqlite3
        cached, _ = NativeCache(self.state).publish(self.prepared, self.receipt)
        with self.assertRaisesRegex(RuntimeError, 'synthetic failure'):
            with cached.projection._read() as database:
                self.assertEqual(database.execute('SELECT count(*) FROM overview').fetchone()[0], 1)
                raise RuntimeError('synthetic failure')
        with self.assertRaises(sqlite3.ProgrammingError):
            database.execute('SELECT count(*) FROM overview')

    def test_indexed_annotation_validation_matches_full_without_hydration(self):
        import copy
        import json
        from unittest.mock import patch
        from analysis.explanation_store import AnnotationStore
        from analysis.explanations import recording_fingerprint, validate_explanations
        from analysis.narrative import build_observed_timeline
        from web.native_cache import VerifiedDiskRecording, _identity, _receipt
        from web.paged_recording import DiskPagedRecording, PAGE_SIZE
        from web.render import build_payload

        # Put the annotated message and its prior evidence on different pages.
        bundle = copy.deepcopy(self.prepared['payload']['bundle'])
        template = bundle['events'][0]
        bundle['events'] = [dict(template, id=f'synthetic-{index}', sequence=index)
                            for index in range(PAGE_SIZE + 2)]
        own = bundle['events'][PAGE_SIZE]
        own['parent_id'] = 'synthetic-0'
        own['evidence_refs'] = [f'synthetic-{index}' for index in range(1, 14)]
        own['dependencies'] = [{'event_id': 'synthetic-14', 'provenance': 'recorded'},
                               {'event_id': 'synthetic-15', 'provenance': 'inferred'}]
        bundle['events'][-1]['dependencies'] = copy.deepcopy(own['dependencies'])
        payload = build_payload(bundle, build_observed_timeline(bundle))
        fingerprint = recording_fingerprint(bundle)
        path = self.root / 'annotation-pages.sqlite3'
        package = {'format': 'traceforge-recording', 'version': 1, 'attachments': [], 'payload': payload}
        DiskPagedRecording.create(path, package, fingerprint)
        reader = VerifiedDiskRecording(path, _receipt(path), _identity(path))
        message = next(item for item in payload['flow']['messages'] if item['event_ids'][0] == own['id'])
        document = {'version': 1, 'run_id': bundle['manifest']['run_id'], 'bundle_sha256': fingerprint,
                    'provenance': {'method': 'offline-development-worker', 'model': 'offline', 'provider': 'offline'},
                    'annotations': [{'message_id': message['id'], 'text': 'Synthetic observation.',
                                     'basis': 'observed_action', 'event_ids': [own['id'], 'synthetic-0']}]}
        with self.assertRaisesRegex(ValueError, 'recording fingerprint mismatch'):
            validate_explanations({'manifest': bundle['manifest'], 'events': []}, payload['flow'], document)
        store = AnnotationStore(self.state)
        current = self.state / 'annotations' / fingerprint / 'current.json'
        current.parent.mkdir(parents=True)
        self.assertIsNone(store.load_indexed(reader, bundle['manifest']))
        cases = [document]
        from analysis.explanation_store import _upgrade
        version_two = _upgrade(bundle, document)
        version_two['annotations'][0]['provenance'].update(
            created_at='2026-01-01T00:00:02Z', profile_version=2)
        version_two['annotations'][0]['milestones'] = [
            {'label': 'Synthetic step', 'outcome': 'unconfirmed', 'event_ids': [own['id']]}]
        cases.append(version_two)
        for key, value in [('outcome', 'invented'), ('event_ids', ['synthetic-2'])]:
            changed = copy.deepcopy(version_two)
            changed['annotations'][0]['milestones'][0][key] = value
            cases.append(changed)
        last = bundle['events'][-1]
        last_message = next(item for item in payload['flow']['messages'] if item['event_ids'][0] == last['id'])
        for reference in ('synthetic-14', 'synthetic-15'):
            changed = copy.deepcopy(document)
            changed['annotations'][0].update(message_id=last_message['id'], event_ids=[last['id'], reference])
            cases.append(changed)
        from analysis.explanation_profiles import profile_for
        version_two = copy.deepcopy(document)
        version_two.update(version=2, profile=profile_for(bundle).identity)
        version_two['annotations'][0]['provenance'] = dict(
            document['provenance'], created_at='2026-01-01T00:00:00Z',
            adapter_id=version_two['profile']['adapter_id'], profile_version=2)
        version_two['annotations'][0]['milestones'] = [{
            'label': 'Synthetic checkpoint', 'outcome': 'unconfirmed', 'event_ids': [own['id']]}]
        cases.append(version_two)
        for change in ('future_milestone', 'profile', 'provenance', 'duplicate_message'):
            changed = copy.deepcopy(version_two)
            if change == 'future_milestone':
                changed['annotations'][0]['milestones'][0]['event_ids'].append(f'synthetic-{PAGE_SIZE + 1}')
            elif change == 'profile':
                changed['profile']['adapter_id'] = 'untrusted'
            elif change == 'provenance':
                changed['annotations'][0]['provenance']['created_at'] = 'invalid'
            else:
                changed['annotations'].append(copy.deepcopy(changed['annotations'][0]))
            cases.append(changed)
        for refs in ([own['id'], 'synthetic-11'], [own['id'], 'synthetic-12'],
                     [own['id'], 'synthetic-14'], [own['id'], 'synthetic-15'],
                     [own['id'], f'synthetic-{PAGE_SIZE + 1}'], [own['id'], 'missing'],
                     ['synthetic-0'], [own['id'], own['id']]):
            changed = copy.deepcopy(document)
            changed['annotations'][0]['event_ids'] = refs
            cases.append(changed)
        for field, value in [('message_id', 'unknown'), ('text', 'bad\nline'), ('basis', 'unsupported')]:
            changed = copy.deepcopy(document)
            changed['annotations'][0][field] = value
            cases.append(changed)
        changed = copy.deepcopy(document)
        changed['bundle_sha256'] = '0' * 64
        cases.append(changed)
        with patch.object(reader, 'read_bundle', side_effect=AssertionError('must not hydrate')), \
                patch('analysis.explanations.recording_fingerprint', side_effect=AssertionError('must not hash sparse bundle')):
            for candidate in cases:
                current.write_text(json.dumps(candidate))
                # The ordinary path remains the semantic oracle on the full bundle.
                with patch('analysis.explanations.recording_fingerprint', return_value=fingerprint):
                    try:
                        expected = validate_explanations(bundle, payload['flow'], candidate)
                    except ValueError as error:
                        expected = str(error)
                if isinstance(expected, str):
                    with self.assertRaisesRegex(ValueError, expected):
                        store.load_indexed(reader, bundle['manifest'])
                else:
                    self.assertEqual(store.load_indexed(reader, bundle['manifest']), expected)
        with self.assertRaisesRegex(ValueError, 'fingerprint mismatch'):
            validate_explanations({'manifest': bundle['manifest'], 'events': []}, {'messages': []}, document)
        with self.assertRaises(TypeError):
            store.load_indexed(dict(recording_id=fingerprint), bundle['manifest'])
        context, flow = reader.annotation_context(bundle['manifest'], document)
        self.assertNotIn('data', context['events'][0])
        self.assertEqual(set(flow['messages'][0]), {'id', 'event_ids'})
        with self.assertRaises(TypeError):
            store.load_indexed({'recording_id': fingerprint}, bundle['manifest'])
