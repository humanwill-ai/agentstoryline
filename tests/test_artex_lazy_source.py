"""Synthetic exact-parity checks for disk-backed model normalization."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from adapters.artex.importer import import_artex
from adapters.artex.lazy_source import import_artex_lazy_for_viewer, rehydrate_model_data
from analysis.telemetry import compact_match_evidence
from web.render import _preview, _retain_identities


class LazySourceTests(unittest.TestCase):
    def test_lazy_rows_match_public_import_exactly(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            stamp = '2026-01-01T00:00:00Z'
            snapshot = {'format_version': 3, 'task_id': 'synthetic', 'created_at': stamp,
                        'tables': {}, 'streamed_tables': {'llm_records': 'database/llm_records.ndjson'},
                        'data_counts': {'llm_records': 2}}
            rows = [{'id': i, 'task_id': 'synthetic', 'created_at': stamp,
                     'request_body': json.dumps({'messages': [{'role': 'user', 'content': 'synthetic ' * 450000}]}),
                     'response_body': json.dumps({'content': [{'type': 'text', 'text': 'done'}]})} for i in (1, 2)]
            source = root / 'synthetic.tar'
            with tarfile.open(source, 'w') as archive:
                for name, raw in [('manifest.json', json.dumps(snapshot).encode()),
                                  ('database/llm_records.ndjson', b''.join(json.dumps(row).encode() + b'\n' for row in rows))]:
                    member = tarfile.TarInfo(name)
                    member.size = len(raw)
                    archive.addfile(member, io.BytesIO(raw))
            full = import_artex(source, root / 'full')
            refs, signatures = {}, {}
            def sink(event, reference):
                refs[event['id']] = reference
                signatures.update(compact_match_evidence({'events': [event]})['events'])
                preview = _preview(event['data'], [1536])
                _retain_identities(event['data'], preview)
                return preview
            lazy = import_artex_lazy_for_viewer(source, root / 'lazy', sink)
            self.assertEqual(lazy['manifest'], full['manifest'])
            self.assertEqual(signatures, compact_match_evidence(full)['events'])
            originals = {event['id']: event for event in full['events']}
            for event in lazy['events']:
                if event['id'] in refs:
                    offset, length, checksum = refs[event['id']]
                    with (root / 'lazy/artifacts/artex/database/llm_records.ndjson').open('rb') as stream:
                        stream.seek(offset)
                        raw = stream.read(length)
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), checksum)
                    exact = dict(event, data=rehydrate_model_data(event, json.loads(raw)))
                    self.assertEqual(json.dumps(exact), json.dumps(originals[event['id']]))
                else:
                    self.assertEqual(event, originals[event['id']])

    def test_rehydration_retains_capture_and_conflicting_time_basis(self):
        from adapters.artex.importer import _convert
        stamp = '2026-01-01T00:00:00Z'
        snapshot = {'format_version': 3, 'task_id': 'synthetic', 'created_at': stamp, 'tables': {}}
        capture = {'version': 1, 'started_at': '2026-01-01T00:01:00Z'}
        row = {'id': 1, 'created_at': stamp,
               'request_body': json.dumps({'traceforge': capture}), 'response_body': '{}'}
        bundle = _convert(snapshot, [row], [{'path': 'artifacts/manifest.json', 'sha256': 'a' * 64}])
        for event in bundle['events']:
            if event['kind'].startswith('model.'):
                self.assertEqual(json.dumps(rehydrate_model_data(event, row)), json.dumps(event['data']))

    def test_ineligible_source_creates_no_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            self.assertIsNone(import_artex_lazy_for_viewer(root / 'source.json', root / 'out', None))
            self.assertFalse((root / 'out').exists())

    def test_source_recipe_reader_authenticates_reconstructed_bytes(self):
        from adapters.artex.importer import _convert
        from analysis.explanations import recording_fingerprint
        from web.artifacts import ArtifactStore, write_binding
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve()
            local = state / 'imports' / ('a' * 32)
            target = local / 'bundle'
            source_path = target / 'artifacts/artex/database/llm_records.ndjson'
            source_path.parent.mkdir(parents=True)
            stamp = '2026-01-01T00:00:00Z'
            row = {'id': 1, 'ts': stamp, 'request_body': '{"messages":[]}', 'response_body': '{}'}
            source_raw = json.dumps(row).encode() + b'\n'
            source_path.write_bytes(source_raw)
            bundle = _convert({'format_version': 3, 'created_at': stamp, 'task_id': 1, 'tables': {}}, [row],
                              [{'path': 'artifacts/artex/manifest.json', 'sha256': 'a' * 64}])
            index, physical = {}, {}
            logical, stored = b'', b''
            for event in bundle['events']:
                exact = (json.dumps(event, ensure_ascii=False) + '\n').encode()
                index[event['id']] = [len(logical), len(exact), hashlib.sha256(exact).hexdigest()]
                if event['kind'].startswith('model.'):
                    stub = (json.dumps(dict(event, data=None), ensure_ascii=False) + '\n').encode()
                    physical[event['id']] = [len(stored), len(stub), 'artex-llm-row-v1', 0, len(source_raw), hashlib.sha256(source_raw).hexdigest()]
                else:
                    stub = exact
                    physical[event['id']] = [len(stored), len(stub)]
                logical += exact
                stored += stub
            index_raw = json.dumps(index, separators=(',', ':')).encode()
            (local / 'event-index.json').write_bytes(index_raw)
            (target / 'event-storage-index.json').write_text(json.dumps(physical))
            (target / 'events-storage.jsonl').write_bytes(stored)
            receipt = {'events_bytes': len(logical), 'events_sha256': hashlib.sha256(logical).hexdigest(),
                       'event_index_sha256': hashlib.sha256(index_raw).hexdigest()}
            fingerprint = recording_fingerprint(bundle)
            write_binding(local, bundle, fingerprint, receipt=receipt)
            store = ArtifactStore(state, bundle, fingerprint)
            for event in bundle['events']:
                self.assertEqual(store.event_record(event['id']), event)
            event_id = 'artex.llm_records.1.request'
            source_path.write_bytes(source_raw.replace(b'messages', b'changed!'))
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                store.exact_event(event_id)
            source_path.write_bytes(source_raw)
            # Finalization retains one physical copy in the original plain tar.
            from adapters.artex.lazy_source import finalize_artex_member_range, MEMBER_RANGE_FILE
            native = local / 'native-source.tar'
            with tarfile.open(native, 'w') as archive:
                member = tarfile.TarInfo('database/llm_records.ndjson')
                member.size = len(source_raw)
                archive.addfile(member, io.BytesIO(source_raw))
            with tarfile.open(native) as archive:
                member_offset = archive.getmember('database/llm_records.ndjson').offset_data
            native_raw = native.read_bytes()
            source_receipt = {'name': 'native-recording.tar', 'bytes': len(native_raw),
                              'sha256': hashlib.sha256(native_raw).hexdigest()}
            member_row = {'path': 'database/llm_records.ndjson', 'bytes': len(source_raw),
                          'sha256': hashlib.sha256(source_raw).hexdigest()}
            bundle['manifest']['source']['archive_inventory'] = [member_row]
            receipt['source_file'] = source_receipt
            (target / MEMBER_RANGE_FILE).write_text(json.dumps({'version': 1, 'offset': member_offset,
                'bytes': len(source_raw), 'sha256': member_row['sha256']}))
            finalize_artex_member_range(target, source_receipt)
            self.assertFalse(source_path.exists())
            write_binding(local, bundle, fingerprint, receipt=receipt)
            ranged = ArtifactStore(state, bundle, fingerprint)
            self.assertEqual(ranged.event_record(event_id), next(e for e in bundle['events'] if e['id'] == event_id))
            self.assertTrue(ranged.listing()['artifacts'][0]['available'])
            artifact_id = ranged.listing()['artifacts'][0]['artifact_id']
            self.assertEqual(ranged.read(artifact_id)[1], source_raw)
            with ranged.source_download() as (_, stream):
                self.assertEqual(stream.read(), native_raw)
            # Descriptor offsets and native member edits cannot change logical evidence.
            descriptor = json.loads((target / MEMBER_RANGE_FILE).read_bytes())
            descriptor['offset'] += 1
            (target / MEMBER_RANGE_FILE).write_text(json.dumps(descriptor))
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                ranged.exact_event(event_id)
            descriptor['offset'] -= 1
            (target / MEMBER_RANGE_FILE).write_text(json.dumps(descriptor))
            native.write_bytes(native_raw[:member_offset] + b'!' + native_raw[member_offset + 1:])
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                ranged.exact_event(event_id)
            native.write_bytes(native_raw)
            physical[event_id][-1] = '0' * 64
            (target / 'event-storage-index.json').write_text(json.dumps(physical))
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                ArtifactStore(state, bundle, fingerprint).exact_event(event_id)
