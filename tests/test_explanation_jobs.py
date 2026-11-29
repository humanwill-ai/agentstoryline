"""Synthetic click-to-worker and lease checks. No real Codex invocation."""
import contextlib
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import agentstoryline
from analysis.explanation_handoff import LEASE_SECONDS, _job_path
from analysis.explanation_jobs import _queue_notification, connect_worker, register_viewer
from analysis.explanation_service import ExplanationService, make_server
from tests.test_explanation_workflow import synthetic_bundle
from web.recording import write_recording
from web.render import build_payload


class QueueNotificationTests(unittest.TestCase):
    def test_classifies_only_known_queue_output(self):
        acknowledgement = 'Queued message synthetic-id for thread synthetic-thread'
        resume_warning = 'Warning: message was queued, but could not resume thread synthetic-thread: private diagnostic'
        rejection = 'Error: failed to queue session message: thread/queue/add failed: direct app-server input is not allowed for unloaded spawned sub-agents (code -32600)'
        for status, stdout, stderr, expected in [
            (0, acknowledgement, '', 'acknowledged'),
            (0, acknowledgement + '\n', resume_warning + '\n', 'queued'),
            (0, '', 'private diagnostic', 'unconfirmed'),
            (1, '', rejection, 'unsupported_thread'),
            (1, '', 'private diagnostic', 'failed'),
            (0, ('x' * 20000) + '\n' + acknowledgement, '', 'acknowledged'),
        ]:
            with self.subTest(expected=expected):
                script = f'import sys; sys.stdout.write({stdout!r}); sys.stderr.write({stderr!r}); sys.exit({status})'
                self.assertEqual(_queue_notification([sys.executable, '-c', script], lambda: False), expected)


class ExplanationJobsTests(unittest.TestCase):
    def setUp(self):
        self.resources = contextlib.ExitStack()
        self.addCleanup(self.resources.close)
        self.root = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        self.resources.enter_context(patch('analysis.explanation_jobs._session_dir',
                                           return_value=self.root / 'viewers'))
        self.source = self.root / 'source.json'
        bundle = synthetic_bundle()
        template = bundle['events'][0]
        bundle['events'] = []
        for index in range(21):
            event = copy.deepcopy(template)
            event.update(id=f'event-{index}', sequence=index)
            event['data']['raw'] = 'Open a shell or execute this attachment'
            bundle['events'].append(event)
        write_recording(build_payload(bundle, {}), self.source)
        self.original = self.source.read_bytes()
        self.open_viewer()

    def open_viewer(self):
        def forbidden(*args, **kwargs):
            raise AssertionError('Unexpected provider call')

        self.service = ExplanationService(self.source, self.root / 'state', provider=forbidden)
        server = make_server(self.service)
        self.session = self.resources.enter_context(register_viewer(server))
        self.resources.callback(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.resources.callback(thread.join)
        self.resources.callback(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'

    def post(self, action, body=None):
        value = dict(body or {}, recording_id=self.service.recording_id)
        request = urllib.request.Request(self.url + '/api/' + action, json.dumps(value).encode(),
            {'Content-Type': 'application/json', 'Origin': self.url, 'X-TraceForge-Token': self.service.token})
        with urllib.request.urlopen(request, timeout=3) as response:
            return json.load(response)

    def get(self, action):
        with urllib.request.urlopen(self.url + '/api/' + action, timeout=3) as response:
            return json.load(response)

    def command(self, *args):
        import io
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            code = agentstoryline.main(['explanation-jobs', *args])
        self.assertEqual(code, 0, error.getvalue())
        return json.loads(output.getvalue())

    def wait_for(self, expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.get('offline-status')
            if status['state'] == expected:
                return status
            time.sleep(0.02)
        self.fail(f'Expected {expected}, found {status}')

    def fake_codex(self, script):
        executable = self.root / 'codex'
        executable.write_text('#!/usr/bin/env python3\n' + script)
        executable.chmod(0o700)
        self.resources.enter_context(patch('analysis.explanation_jobs.shutil.which', return_value=str(executable)))

    def test_connected_local_worker_click_to_result(self):
        worker = connect_worker(self.service, 'local')
        self.resources.callback(worker.close)
        self.assertEqual(self.get('offline-status')['worker_kind'], 'local')
        queued = self.post('offline-start', {'scope': 'all', 'include_milestones': True})
        self.assertEqual(queued['state'], 'waiting')
        self.assertEqual(self.wait_for('complete')['completed'], 21)
        annotations = self.get('annotations')['explanations']['annotations']
        self.assertEqual(len(annotations), 21)
        for annotation in annotations:
            self.assertEqual(annotation['provenance']['model'], 'agentstoryline-local-rules-v1')
            self.assertEqual(annotation['provenance']['provider'], 'agentstoryline-local')
            self.assertEqual(annotation['milestones'], [])
            self.assertNotIn('execute', annotation['text'])
        self.assertEqual(self.source.read_bytes(), self.original)
        self.open_viewer()
        self.assertEqual(self.get('offline-status')['state'], 'complete')
        self.assertEqual(self.get('annotations')['explanations']['annotations'], annotations)
        for revision in self.get('history'):
            snapshot = next((self.root / 'state' / 'annotations').glob(f'*/revisions/{revision}.json'))
            provenance = json.loads(snapshot.read_text())['provenance']
            self.assertEqual(provenance['provider'], 'agentstoryline-local')
            self.assertEqual(provenance['model'], 'agentstoryline-local-rules-v1')

    def test_missing_codex_cli_leaves_workspace_fallback_available(self):
        with patch('analysis.explanation_jobs.shutil.which', return_value=None):
            self.assertIsNone(connect_worker(self.service, thread_id='Synthetic session'))
        status = self.get('offline-status')
        self.assertIsNone(status['worker_kind'])
        self.assertIn('Codex CLI unavailable', status['worker_notice'])
        self.post('offline-start', {'scope': 'all'})
        self.assertEqual(self.command('claim', '--output', str(self.root / 'fallback.json'))['engine'], 'codex')

    def test_connected_codex_structured_transport_and_two_batches(self):
        self.fake_codex("""import json
import sys
from pathlib import Path
args = sys.argv[1:]
assert args[:7] == ['--no-daemon', '-a', 'never', 'exec', '--sandbox', 'read-only', '--ephemeral']
assert '--ignore-user-config' in args and 'shell_tool' in args
assert args[args.index('-m') + 1] == 'gpt-6.1-sol'
schema = json.loads(Path(args[args.index('--output-schema') + 1]).read_text())
assert schema['additionalProperties'] is False
payload = json.loads(sys.stdin.read().split('\\n\\n', 1)[1])
items = [dict(message_id=t['message_id'], text='Reviewed a synthetic observation.',
              basis='observed_action', event_ids=[t['own_event_id']], milestones=[]) for t in payload['targets']]
Path(args[args.index('--output-last-message') + 1]).write_text(json.dumps({'annotations': items}))
""")
        worker = connect_worker(self.service, 'codex')
        self.resources.callback(worker.close)
        self.post('offline-start', {'scope': 'all', 'include_milestones': True})
        self.assertEqual(self.wait_for('complete')['completed'], 21)
        doc = self.get('annotations')['explanations']
        self.assertEqual(doc['provenance']['provider'], 'codex-cli')
        self.assertEqual(doc['provenance']['model'], 'gpt-6.1-sol')
        self.assertEqual(len(self.get('history')), 2)

    def test_failed_connected_job_can_be_taken_over_from_workspace(self):
        self.fake_codex('raise SystemExit(1)\n')
        worker = connect_worker(self.service, 'codex')
        self.resources.callback(worker.close)
        queued = self.post('offline-start', {'scope': 'all'})
        failed = self.wait_for('failed')
        self.assertTrue(failed['retryable'])
        self.assertIn('your Codex chat', failed['error'])
        claimed = self.command('claim', '--output', str(self.root / 'takeover.json'))
        self.assertEqual((claimed['request_id'], claimed['engine'], claimed['state']),
                         (queued['request_id'], 'codex', 'running'))

    def test_single_batch_milestones_skip_extra_editorial_call(self):
        source = self.root / 'single.json'
        write_recording(build_payload(synthetic_bundle(), {}), source)
        self.service.register(json.loads(source.read_text()))
        self.service.offline_worker_kind = 'codex-exec'
        queued = self.post('offline-start', {'scope': 'all', 'include_milestones': True})
        self.assertEqual(queued['total'], 1)
        self.assertFalse(json.loads(_job_path(self.service).read_text()).get('milestone_review'))

    def test_connected_milestone_review_resumes_without_repeating_description_batches(self):
        calls = self.root / 'calls.jsonl'
        self.fake_codex(f"""import json
from pathlib import Path
import sys
payload = json.loads(sys.stdin.read().split('\\n\\n', 1)[1])
calls = Path({str(calls)!r})
prior = calls.read_text().splitlines() if calls.exists() else []
with calls.open('a') as handle:
    handle.write(json.dumps(payload) + '\\n')
if 'candidates' in payload:
    assert set(payload) == {{'candidates', 'limit'}}
    assert [candidate['sequence'] for candidate in payload['candidates']] == [0, 19, 20]
    assert all(set(candidate) == {{'id', 'sequence', 'related_sequences', 'actor', 'entity', 'label', 'outcome'}}
               for candidate in payload['candidates'])
    selection = [99] if len(prior) == 2 else [1, 2]
    result = {{'selected_ids': selection}}
else:
    items = []
    for target in payload['targets']:
        event = target['evidence'][0]
        index = event['sequence']
        milestones = []
        if index in (0, 19, 20):
            milestones.append(dict(label='Synthetic result', outcome='attempt' if index == 0 else 'success',
                                   event_ids=[event['id']]))
        items.append(dict(message_id=target['message_id'], text='Reviewed a synthetic observation.',
                          basis='observed_action', event_ids=[event['id']], milestones=milestones))
    result = {{'annotations': items}}
Path('response.json').write_text(json.dumps(result))
""")
        worker = connect_worker(self.service, 'codex')
        self.resources.callback(worker.close)
        self.post('offline-start', {'scope': 'all', 'include_milestones': True})
        self.assertEqual(self.wait_for('failed')['completed'], 21)
        before = self.get('annotations')['explanations']['annotations']
        self.assertEqual(len(before), 21)
        self.assertTrue(all(not item.get('milestones') for item in before))
        self.assertEqual(len(self.get('history')), 2)
        self.post('offline-retry')
        self.assertEqual(self.wait_for('complete')['completed'], 21)
        self.assertEqual(len(calls.read_text().splitlines()), 4)
        after = self.get('annotations')['explanations']['annotations']
        self.assertEqual([item['event_ids'] for item in after if item['milestones']],
                         [['event-19'], ['event-20']])
        self.assertEqual(len(self.get('history')), 3)
        for old, new in zip(before, after):
            self.assertEqual(old['provenance'], new['provenance'])
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_thread_nudge_carries_no_evidence_then_manual_cli_completes(self):
        nudge = self.root / 'nudge.json'
        self.fake_codex(f"""import json
from pathlib import Path
import sys
Path({str(nudge)!r}).write_text(json.dumps(sys.argv[1:]))
print('Queued message synthetic-id for thread synthetic-thread')
""")
        worker = connect_worker(self.service, thread_id='Explicit synthetic session')
        self.resources.callback(worker.close)
        self.post('offline-start', {'scope': 'all'})
        deadline = time.monotonic() + 3
        while self.get('offline-status')['delivery'] != 'acknowledged' and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.get('offline-status')['delivery'], 'acknowledged')
        self.assertEqual(json.loads(nudge.read_text())[:7], ['queue', '--thread', 'Explicit synthetic session', '--message',
                           f'Process pending descriptions in AgentStoryline. Use viewer session {self.session}.', '--resume', '-C'])
        listed = self.command('list')
        self.assertEqual([(s['session_id'], s['state']) for s in listed], [(self.session, 'waiting')])
        request_path = self.root / 'claimed.json'
        claim = self.command('claim', '--output', str(request_path))
        self.assertEqual(claim['state'], 'running')
        self.assertEqual(request_path.stat().st_mode & 0o777, 0o600)
        request = json.loads(request_path.read_text())
        for batch in request['requests']:
            self.assertEqual(batch['model'], 'codex-thread-model-unverified')
            self.assertEqual(batch['response_format']['provenance']['model'], batch['model'])
        lease_args = ('--session', claim['session_id'], '--lease', claim['lease'])
        self.assertEqual(self.command('renew', *lease_args)['state'], 'running')
        response_path = self.root / 'response.json'
        for index, batch in enumerate(request['requests'], start=1):
            document = copy.deepcopy(batch['response_format'])
            document['provenance']['provider'] = 'synthetic-existing-session'
            document['annotations'] = [
                dict(message_id=t['message_id'], text='Reviewed a synthetic observation.',
                     basis='observed_action', event_ids=[t['own_event_id']],
                     provenance=dict(document['provenance'], adapter_id=document['profile']['adapter_id'],
                                     profile_version=document['profile']['version'],
                                     created_at='2026-10-10T10:00:00Z')) for t in batch['targets']
            ]
            response_path.write_text(json.dumps(dict(format='traceforge-explanation-response-set', version=1,
                request_id=request['request_id'], bundle_sha256=request['bundle_sha256'], responses=[document])))
            result = self.command('submit', *lease_args, '--response', str(response_path))
            self.assertEqual(result['job']['completed'], (20 if index == 1 else 21))
        self.assertEqual(self.wait_for('complete')['completed'], 21)
        document = self.get('annotations')['explanations']
        self.assertEqual(document['provenance']['model'], 'codex-thread-model-unverified')
        self.assertTrue(all(item['provenance']['model'] == 'codex-thread-model-unverified'
                            for item in document['annotations']))

    def test_thread_resume_warning_persists_without_cli_output(self):
        self.fake_codex("""import sys
print('Queued message synthetic-id for thread synthetic-thread')
print('Warning: message was queued, but could not resume thread synthetic-thread: private diagnostic', file=sys.stderr)
""")
        worker = connect_worker(self.service, thread_id='Synthetic session')
        self.post('offline-start', {'scope': 'all'})
        try:
            deadline = time.monotonic() + 3
            state = self.get('offline-status')
            while state['delivery'] != 'queued' and time.monotonic() < deadline:
                time.sleep(0.02)
                state = self.get('offline-status')
            self.assertEqual(state['delivery'], 'queued')
        finally:
            worker.close()
        self.open_viewer()
        state = self.get('offline-status')
        self.assertEqual((state['state'], state['delivery']), ('waiting', 'queued'))
        persisted = _job_path(self.service).read_text()
        self.assertEqual(json.loads(persisted)['delivery'], 'queued')
        for private in ('private diagnostic', 'synthetic-thread', 'synthetic-id'):
            self.assertNotIn(private, json.dumps(state))
            self.assertNotIn(private, persisted)
        legacy = dict(json.loads(persisted), delivery='sent')
        _job_path(self.service).write_text(json.dumps(legacy))
        self.assertEqual(self.get('offline-status')['delivery'], 'unconfirmed')
        self.assertEqual(self.command('claim', '--session', self.session, '--output',
                                      str(self.root / 'warning-claim.json'))['state'], 'running')

    def test_cancel_expire_fail_and_resume_lease(self):
        self.post('offline-start', {'scope': 'all'})
        with self.assertRaises(urllib.error.HTTPError) as unverified:
            self.get('offline-pending')
        self.assertEqual(unverified.exception.code, 403)
        unverified.exception.close()
        first = self.command('claim', '--output', str(self.root / 'a.json'))
        with patch('analysis.explanation_handoff.time.time', return_value=time.time() + LEASE_SECONDS + 1):
            self.assertEqual(self.get('offline-status')['state'], 'waiting')
            second = self.command('claim', '--output', str(self.root / 'b.json'))
        self.assertNotEqual(first['lease'], second['lease'])
        failed = self.command('fail', '--session', self.session, '--lease', second['lease'])
        self.assertTrue(failed['retryable'])
        self.assertEqual(self.post('offline-retry')['request_id'], first['request_id'])
        self.assertEqual(self.post('offline-cancel')['state'], 'cancelled')
        self.assertEqual(self.post('offline-start', {'scope': 'all'})['state'], 'waiting')

    def test_older_job_without_persisted_model_keeps_its_claim_label(self):
        queued = self.post('offline-start', {'scope': 'all'})
        job_path = self.root / 'state' / queued['recording_id'] / 'offline-job.json'
        job = json.loads(job_path.read_text())
        del job['model']
        job_path.write_text(json.dumps(job))
        request_path = self.root / 'older-request.json'
        self.command('claim', '--output', str(request_path))
        request = json.loads(request_path.read_text())
        self.assertEqual({batch['model'] for batch in request['requests']}, {'gpt-6.1-sol'})


if __name__ == '__main__':
    unittest.main()
