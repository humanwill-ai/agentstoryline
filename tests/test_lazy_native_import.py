"""Exercise the opt-in browser import through the normal local service."""
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from adapters.artex.importer import STREAM_PATH
from analysis.explanation_service import ExplanationService
from analysis.explanation_workflow import load_portable
from tests.test_explanation_workflow import synthetic_bundle
from web.recording import write_recording
from web.render import build_payload


class LazyNativeImportTests(unittest.TestCase):
    def test_evidence_and_export_are_lazy_and_reopen_detached(self):
        stamp = '2026-01-01T00:00:00Z'
        snapshot = {'format_version': 3, 'task_id': 11, 'created_at': stamp,
                    'tables': {'notes': [{'id': i, 'ts': stamp} for i in range(1000)]},
                    'streamed_tables': {'llm_records': STREAM_PATH}}
        message = {'messages': [{'role': 'user', 'content': 'synthetic prompt ' * 22000}]}
        rows = [json.dumps({'id': i, 'ts': stamp, 'request_body': message,
                            'response_body': {'text': 'synthetic response'}}) for i in range(24)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            seed = root / 'seed.json'
            write_recording(build_payload(synthetic_bundle(), {}), seed)
            state = root / 'state'
            service = ExplanationService(seed, state)
            source = root / 'synthetic.tar'
            with tarfile.open(source, 'w') as tar:
                for name, raw in [('manifest.json', json.dumps(snapshot).encode()),
                                  (STREAM_PATH, ('\n'.join(rows) + '\n').encode())]:
                    member = tarfile.TarInfo(name)
                    member.size = len(raw)
                    tar.addfile(member, io.BytesIO(raw))
            with patch.dict(os.environ, AGENTSTORYLINE_EXPERIMENTAL_LAZY_IMPORT='1'), source.open('rb') as f:
                service.import_native_stream(f, source.stat().st_size, source.name, service.recording_id)
            export = state / service.recording_id / 'recording.json'
            self.assertTrue(service._deferred_portable)
            self.assertFalse(export.exists())
            self.assertEqual(service.viewer()['paging']['total_events'], 1049)
            self.assertIsNone(service._cached_package)
            store = service.artifacts
            self.assertFalse((store.root / STREAM_PATH).exists())
            exact = store.event_record('artex.llm_records.0.request')
            self.assertEqual(exact['data']['request'], message)
            self.assertIsNone(service._cached_package)
            self.assertFalse(export.exists())
            package = service.package
            self.assertEqual(load_portable(export, local_viewer=True), package)
            self.assertEqual(ExplanationService(export, root / 'detached').recording_id,
                             service.recording_id)
