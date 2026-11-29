"""Page requests transport only selected evidence from the active local recording."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from analysis.explanation_service import ExplanationService, make_server
from analysis.narrative import build_observed_timeline
from tests.test_explanation_workflow import synthetic_bundle
from tests.test_orca_flow_presentation import row as orca_event
from web.paged_recording import DiskPagedRecording, PagedRecording
from web.recording import write_recording
from web.render import build_payload


OFF_PAGE = 'synthetic-off-page-evidence'
ATTACHMENT = 'synthetic-inert-script-text'


def recording():
    bundle = synthetic_bundle()
    start = datetime(2026, 10, 10, 10, tzinfo=timezone.utc)
    bundle['manifest']['source'] = {'adapter': 'artex', 'source_rows': [OFF_PAGE]}
    bundle['manifest']['extensions'] = {'unrelated': {'evidence': OFF_PAGE}}
    events = bundle['events'] = []
    for sequence in range(2002):
        elapsed = 1400 if sequence == 0 else sequence // 2
        data = {}
        if sequence == 0:
            data = {'source_table': 'findings', 'source_record': {
                'id': 'synthetic-finding', 'name': 'Saved finding', 'details': OFF_PAGE}}
        if sequence in (5, 6):
            data['timestamp_basis'] = 'snapshot_export_fallback'
        if sequence in (2, 3, 5, 6, 1999):
            data['milestones'] = [{'label': 'Recorded milestone', 'outcome': 'success'}]
        events.append({'id': 'event-' + str(sequence), 'run_id': 'synthetic', 'schema_version': '0.1',
                       'sequence': sequence, 'kind': 'observation',
                       'timestamp': (start + timedelta(seconds=elapsed)).isoformat(), 'data': data})
    events[1]['evidence_refs'] = ['event-0']
    return bundle


class PagedRecordingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        directory = Path(cls.temp.name)
        bundle = recording()
        cls.source = directory / 'source.json'
        write_recording(build_payload(bundle, build_observed_timeline(bundle)), cls.source,
                        attachments=[{'name': 'inert.py', 'language': 'python', 'text': ATTACHMENT}])
        cls.service = ExplanationService(cls.source, directory / 'state')
        cls.server = make_server(cls.service)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def request(self, path, value=None):
        headers = {'Content-Type': 'application/json', 'Origin': self.url,
                   'X-TraceForge-Token': self.service.token}
        data = None if value is None else json.dumps(value).encode()
        request = Request(self.url + path, data, headers)
        with urlopen(request, timeout=8) as response:
            return response.read().decode(), response.headers

    def html_packet(self, path='/'):
        html, _ = self.request(path)
        raw = re.search(r'<script id="recording" type="application/json">(.*?)</script>', html).group(1)
        return json.loads(raw)

    def page(self, **key):
        query = urlencode(dict(recording_id=self.service.recording_id, **key))
        raw, _ = self.request('/api/viewer/page?' + query)
        return json.loads(raw)

    def test_bootstrap_and_pages_exclude_other_evidence_and_keep_global_summary(self):
        first = self.html_packet()
        bootstrap = json.loads(self.request('/api/viewer')[0])
        self.assertEqual(first, bootstrap)
        second, last = self.page(page=2), self.page(page=3)
        ids = [[event['id'] for event in packet['payload']['bundle']['events']]
               for packet in (first, second, last)]
        self.assertEqual([len(items) for items in ids], [1000, 1000, 2])
        self.assertEqual(len(set(sum(ids, []))), 2002)
        self.assertEqual(ids[0][:5], ['event-1', 'event-2', 'event-3', 'event-4', 'event-7'])
        self.assertEqual(ids[-1], ['event-5', 'event-6'])
        self.assertTrue(all(value is None for value in last['paging']['event_elapsed_ms'].values()))
        self.assertEqual(first['payload']['bundle']['events'][0]['evidence_refs'], ['event-0'])
        self.assertNotIn(OFF_PAGE, json.dumps(first))
        self.assertNotIn(ATTACHMENT, json.dumps(first))
        self.assertIn(OFF_PAGE, json.dumps(second))
        for index, packet in enumerate((first, second, last), 1):
            scope = set(ids[index - 1])
            self.assertEqual(packet['paging']['start_index'], (index - 1) * 1000 + 1)
            self.assertEqual(set(packet['payload']['evidence_text']), scope)
            for row in packet['payload']['flow']['messages'] + packet['payload']['storyline']['activities']:
                self.assertTrue(set(row['event_ids']) <= scope)
            self.assertEqual(packet['paging']['summary'], first['paging']['summary'])
        summary = first['paging']['summary']
        self.assertEqual(summary['duration_ms'], 1400000)
        self.assertEqual(summary['findings'][0]['id'], 'event-0')
        self.assertEqual(summary['findings'][0]['page'], 2)
        self.assertEqual(summary['findings'][0]['elapsed_ms'], 1400000)
        self.assertEqual(summary['findings'][0]['event_index'], sum(ids, []).index('event-0') + 1)
        self.assertEqual(
            [(item['event_id'], item['event_index'], item['elapsed_ms']) for item in summary['milestones']],
            [('event-2', 2, 1000), ('event-3', 3, 1000), ('event-1999', 1997, 999000),
             ('event-5', 2001, None), ('event-6', 2002, None)],
        )
        self.assertTrue(all(item['provenance'] == 'source_reported' for item in summary['milestones']))

    def test_bound_lookup_and_explicit_export(self):
        self.assertEqual(self.page(event_id='event-0')['paging']['target_event_id'], 'event-0')
        self.assertEqual(self.page(elapsed_ms=1400000)['paging']['page'], 2)
        self.assertEqual(self.page(elapsed_ms=1000)['paging']['target_event_id'], 'event-2')
        for query, status in [
            ('recording_id=old&page=1', 400),
            (f'recording_id={self.service.recording_id}&page=5', 404),
            (f'recording_id={self.service.recording_id}&elapsed_ms=NaN', 400),
            (f'recording_id={self.service.recording_id}&event_id=missing', 404),
        ]:
            with self.assertRaises(HTTPError) as raised:
                self.request('/api/viewer/page?' + query)
            self.assertEqual(raised.exception.code, status)
            raised.exception.close()
        contents, headers = self.request('/api/viewer/export?recording_id=' + self.service.recording_id)
        exported = json.loads(contents)
        self.assertEqual(headers['Content-Disposition'], 'attachment; filename="recording.agentstoryline.json"')
        self.assertEqual(len(exported['payload']['bundle']['events']), 2002)
        self.assertEqual(exported['payload']['bundle']['events'][0]['id'], 'event-0')
        self.assertEqual(exported['attachments'][0]['text'], ATTACHMENT)
        self.assertEqual(exported, self.html_packet('/?view=full'))

    def test_participant_identity_is_global_and_messages_keep_their_page_local_owner(self):
        bundle = recording()
        payload = build_payload(bundle, build_observed_timeline(bundle))
        flow = payload['flow']
        worker = {'id': 'worker-late', 'display_name': 'Worker 2', 'kind': 'worker',
                  'avatar_kind': 'worker', 'primary_lane': True, 'accent': '#34d399'}
        flow['entities'].append(dict(worker, event_ids=['event-0'], raw=OFF_PAGE))
        late_message = next(message for message in flow['messages'] if message['event_ids'] == ['event-0'])
        late_message['owner_entity_id'] = worker['id']
        late_message['compact_hidden'] = False
        index = PagedRecording(payload, 'synthetic-owner')
        first = index.view({'payload': payload})
        self.assertIn(worker, first['paging']['summary']['participant_entities'])
        self.assertNotIn(worker, first['payload']['flow']['entities'])
        page, eid = index.locate(event_id='event-0')
        late = index.view({'payload': payload}, page)
        message = next(m for m in late['payload']['flow']['messages'] if m['event_ids'] == [eid])
        self.assertEqual(message['owner_entity_id'], worker['id'])
        self.assertFalse(message['compact_hidden'])
        self.assertIn(worker, late['payload']['flow']['entities'])
        self.assertNotIn(OFF_PAGE, json.dumps(first))

    def test_import_response_contains_identity_without_echoing_recording(self):
        raw = self.source.read_bytes()
        request = Request(self.url + '/api/import-native', raw, {
            'Content-Type': 'application/octet-stream',
            'Origin': self.url,
            'X-TraceForge-Token': self.service.token,
            'X-TraceForge-Recording-Id': self.service.recording_id,
            'X-TraceForge-Filename': 'source.json',
        })
        with urlopen(request, timeout=8) as received:
            response = json.load(received)
        self.assertEqual(set(response), {'ok', 'recording_id', 'source', 'paged'})
        self.assertTrue(response['paged'])
        self.assertEqual(response['recording_id'], self.service.recording_id)
        self.assertEqual(self.html_packet()['paging']['page'], 1)

    def test_page_projection_runs_outside_service_lock(self):
        entered, release = threading.Event(), threading.Event()
        view = self.service.paging.view
        results = []

        def hold_projection(*args, **kwargs):
            entered.set()
            if not release.wait(timeout=3):
                raise RuntimeError('Page projection test timed out')
            return view(*args, **kwargs)

        with patch.object(self.service.paging, 'view', hold_projection):
            worker = threading.Thread(target=lambda: results.append(self.page(page=2)))
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=3))
                acquired = self.service.lock.acquire(blocking=False)
                if acquired:
                    self.service.lock.release()
                self.assertTrue(acquired)
            finally:
                release.set()
                worker.join(timeout=5)
        self.assertEqual(results[0]['paging']['page'], 2)


class PageProjectionTests(unittest.TestCase):
    def test_generic_event_order_and_cross_page_citations(self):
        bundle = recording()
        bundle['manifest']['source']['adapter'] = 'generic'
        payload = build_payload(bundle, build_observed_timeline(bundle))
        owning_message = next(message for message in payload['flow']['messages']
                              if message['id'] == 'message:event-1')
        references = ['event-0', 'event-1']
        semantic = {'kind': 'review', 'label': 'Evidence linked', 'event_ids': references}
        owning_message['semantic_tags'] = [semantic]
        local = {'method': 'offline-development-worker', 'model': 'agentstoryline-local-rules-v1',
                 'provider': 'agentstoryline-local'}
        codex = {'method': 'offline-development-worker', 'model': 'gpt-6.1-sol', 'provider': 'Codex'}
        payload['explanations'] = {'annotations': [
            {'message_id': 'message:event-1', 'text': 'Uses an earlier recorded observation.',
             'event_ids': references, 'provenance': local, 'milestones': [
                 {'label': 'Linked evidence', 'outcome': 'unconfirmed', 'event_ids': references}]},
            {'message_id': 'message:event-2', 'text': 'Reviews the next observation.',
             'event_ids': ['event-2'], 'provenance': codex, 'milestones': [
                 {'label': 'Review point', 'outcome': 'attempt', 'event_ids': ['event-2']}]},
        ]}
        index = PagedRecording(payload, 'generic-test')
        package = {'payload': payload}
        first = index.view(package)
        self.assertEqual(first['paging']['summary']['findings'], [])
        self.assertEqual([event['id'] for event in first['payload']['bundle']['events'][:5]],
                         ['event-1', 'event-2', 'event-3', 'event-4', 'event-7'])
        self.assertEqual(first['payload']['flow']['messages'][0]['semantic_tags'], [semantic])
        self.assertEqual(first['payload']['explanations']['annotations'][0]['event_ids'], references)
        self.assertNotIn(OFF_PAGE, json.dumps(first))
        self.assertEqual([item['local_rules'] for item in first['paging']['summary']['milestones']
                          if item['provenance'] == 'suggested'], [True, False])
        self.assertNotIn('explanations', index.view(package, 2)['payload'])

        # Data on disk is exactly the same projection, including dynamic
        # annotations and references whose targets belong to other pages.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pages.sqlite3'
            disk = DiskPagedRecording.create(path, package, 'generic-test')
            self.assertEqual(disk.read_bundle(bundle['manifest']), bundle)
            for page in range(1, index.total_pages + 1):
                self.assertEqual(disk.view(package, page), index.view(package, page))
            for elapsed in (0, 1000, 1001, 999000, 999500, 1400000, 1500000):
                self.assertEqual(disk.locate(elapsed_ms=elapsed), index.locate(elapsed_ms=elapsed))
            page, target = disk.locate(event_id='event-6')
            self.assertEqual(disk.view(package, page, target), index.view(package, page, target))
            without_annotations = {'payload': {}}
            package['payload'].pop('explanations')
            self.assertEqual(disk.view(without_annotations), index.view(package))

    def test_orca_projection_preserves_participants_and_rejects_corrupt_page(self):
        bundle = synthetic_bundle()
        bundle['manifest']['source'] = {'adapter': 'orcareplay'}
        bundle['events'] = [
            orca_event(0, 'run.start'),
            orca_event(1, 'model.request', 'openai/synthetic-model', call_id='synthetic-call'),
            orca_event(2, 'route.decision', 'openai/synthetic-model', [1]),
            orca_event(3, 'model.response', 'synthetic-model', [1], call_id='synthetic-call'),
        ]
        for event in bundle['events']:
            event.update(schema_version=bundle['manifest']['schema_version'], run_id=bundle['manifest']['run_id'])
        payload = build_payload(bundle, build_observed_timeline(bundle))
        package = {'payload': payload}
        expected = PagedRecording(payload, 'orca-test').view(package)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pages.sqlite3'
            disk = DiskPagedRecording.create(path, package, 'orca-test')
            self.assertEqual(disk.view({'payload': {}}), expected)
            self.assertEqual(disk.read_bundle(bundle['manifest']), bundle)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                DiskPagedRecording.create(path, package, 'replacement-test')
            self.assertEqual(disk.view({'payload': {}}), expected)
            connection = sqlite3.connect(path)
            try:
                with connection:
                    connection.execute('UPDATE page SET data = zeroblob(length(data)) WHERE number = 1')
            finally:
                connection.close()
            with self.assertRaisesRegex(ValueError, 'integrity checks'):
                disk.view({'payload': {}})


class WirePageTests(unittest.TestCase):
    def make_reader(self, path, indexed=True):
        from types import SimpleNamespace
        bundle = recording()
        payload = build_payload(bundle, build_observed_timeline(bundle))
        package = {'payload': payload}
        index = PagedRecording(payload, 'wire-test')
        projection = SimpleNamespace(index=index, indexed=indexed,
                                     view=lambda _, page: index.view(package, page))
        return DiskPagedRecording.create(path, package, 'wire-test', projection=projection)

    def test_wire_matches_view_alias_seek_concurrent_and_legacy(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as directory:
            disk = self.make_reader(Path(directory) / 'pages.sqlite3')
            def compare(page):
                target = 'quoted-"-☃'
                expected = disk.view({'payload': {}}, page, target)
                expected['paging']['recording_id'] = 'current-alias'
                self.assertEqual(json.loads(disk.wire_page('current-alias', page, target)), expected)
            with ThreadPoolExecutor(max_workers=3) as executor:
                list(executor.map(compare, range(1, disk.total_pages + 1)))
            # Additive metadata is optional: old indexes retain their normal API.
            with closing(sqlite3.connect(disk.path)) as database, database:
                database.execute('DROP TABLE page_wire')
            self.assertIsNone(disk.wire_page('wire-test'))
            self.assertEqual(disk.view({'payload': {}})['paging']['page'], 1)
            legacy = self.make_reader(Path(directory) / 'legacy.sqlite3', indexed=False)
            self.assertIsNone(legacy.wire_page('wire-test'))

    def test_corrupted_boundary_and_metadata_rejected(self):
        from web.paged_recording import _decode, _encode
        with tempfile.TemporaryDirectory() as directory:
            disk = self.make_reader(Path(directory) / 'pages.sqlite3')
            with closing(sqlite3.connect(disk.path)) as database, database:
                row = database.execute('SELECT size, digest, data FROM page_wire WHERE number=1').fetchone()
                metadata = _decode(row)
                metadata['boundary'] -= 1
                database.execute('UPDATE page_wire SET size=?, digest=?, data=? WHERE number=1',
                                 _encode(metadata))
            with self.assertRaisesRegex(ValueError, 'boundary'):
                disk.wire_page('wire-test')
            with closing(sqlite3.connect(disk.path)) as database, database:
                database.execute('UPDATE page_wire SET data=zeroblob(length(data)) WHERE number=1')
            with self.assertRaisesRegex(ValueError, 'integrity'):
                disk.wire_page('wire-test')
            for args in [('', 1, None), ('wire-test', True, None), ('wire-test', 1, {})]:
                with self.assertRaises(ValueError):
                    disk.wire_page(*args)
