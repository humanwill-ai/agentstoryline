"""Private storage preserves the exact bytes of a public Artex conversion."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from adapters.artex.importer import import_artex, import_artex_for_viewer
from analysis.explanations import recording_fingerprint
from web.artifacts import (
    ArtifactStore, EVENT_STORAGE_FILE, EVENT_STORAGE_INDEX, MODEL_ROWS_FILE,
    write_artex_event_storage, write_binding, write_event_index,
)


class ArtexSharedEventStorageTests(unittest.TestCase):
    def test_shared_rows_keep_logical_bytes_and_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve()
            source = state / 'source.json'
            model_rows = [
                {'id': row_id, 'ts': '2026-11-01T00:00:00Z',
                 'request_body': {'traceforge': {'version': 1, 'started_at': f'2026-11-01T00:00:0{row_id}Z'},
                                  'source_record': None},
                 'response_body': {'traceforge': {'version': 1, 'ended_at': f'2026-11-01T00:00:1{row_id}Z'}},
                 'raw_request': ('synthetic élève 🐙\n' + str(row_id)) * 1024}
                for row_id in (1, 2)
            ]
            source.write_text(json.dumps({'format_version': 3, 'created_at': '2026-11-01T00:00:00Z',
                                          'task_id': 1, 'tables': {'llm_records': model_rows}}))
            legacy = state / 'imports' / ('b' * 32)
            legacy.mkdir(parents=True)
            public = import_artex(source, legacy / 'bundle')
            write_event_index(legacy, public['events'])
            exact_events = (legacy / 'bundle' / 'events.jsonl').read_bytes()
            logical_index = (legacy / 'event-index.json').read_bytes()

            local = state / 'imports' / ('a' * 32)
            local.mkdir()
            private, receipt = import_artex_for_viewer(source, local / 'bundle', write_artex_event_storage)
            (local / 'bundle' / 'event-index.json').rename(local / 'event-index.json')
            self.assertEqual(public, private)
            self.assertEqual(receipt['events_bytes'], len(exact_events))
            self.assertEqual(receipt['events_sha256'], hashlib.sha256(exact_events).hexdigest())
            self.assertEqual(receipt['event_index_sha256'], hashlib.sha256(logical_index).hexdigest())
            self.assertEqual((local / 'event-index.json').read_bytes(), logical_index)
            rows_file = local / 'bundle' / MODEL_ROWS_FILE
            row_bytes = rows_file.read_bytes()
            self.assertEqual([json.loads(line) for line in row_bytes.splitlines()], model_rows)
            self.assertFalse((local / 'bundle' / 'events.jsonl').exists())
            self.assertLess((local / 'bundle' / EVENT_STORAGE_FILE).stat().st_size + len(row_bytes), len(exact_events))

            fingerprint = recording_fingerprint(private)
            write_binding(local, private, fingerprint, receipt=receipt)
            store = ArtifactStore(state, private, fingerprint)
            for event, line in zip(public['events'], exact_events.splitlines(keepends=True), strict=True):
                self.assertEqual(store.exact_event(event['id']), line)
                self.assertEqual(store.event_record(event['id']), event)

            event_id = 'artex.llm_records.1.response'
            storage_index = local / 'bundle' / EVENT_STORAGE_INDEX
            original_index = storage_index.read_bytes()
            offsets = json.loads(original_index)
            offsets[event_id][2:4] = offsets['artex.llm_records.2.response'][2:4]
            storage_index.write_text(json.dumps(offsets))
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                ArtifactStore(state, private, fingerprint).exact_event(event_id)
            storage_index.write_bytes(original_index)

            rows_file.write_bytes(row_bytes.replace(b'synthetic', b'corrupted'))
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                store.exact_event(event_id)
            rows_file.unlink()
            unchanged = state / 'outside-rows'
            unchanged.write_bytes(row_bytes)
            rows_file.symlink_to(unchanged)
            with self.assertRaisesRegex(ValueError, 'unavailable or changed'):
                store.exact_event(event_id)

            (local / 'artifact-binding.json').unlink()
            write_binding(legacy, public, fingerprint, receipt=receipt)
            store = ArtifactStore(state, private, fingerprint)
            self.assertEqual(store.event_record(event_id), next(event for event in public['events']
                                                                 if event['id'] == event_id))
