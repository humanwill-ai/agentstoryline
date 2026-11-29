"""Synthetic review fixtures covering cross-batch selection and evidence bounds."""
import json
import unittest

from analysis.explanation_milestone_review import describe_offline_target, select_offline_milestones
from analysis.explanations import build_explanation_request


def _result(event_id, sequence, text, tool='fixture'):
    return {'id': event_id, 'sequence': sequence, 'kind': 'tool.end', 'tool': tool,
            'data': {'source_table': 'activity', 'source_record': {'kind': 'tool_result'},
                     'result': {'type': 'tool_result', 'content': [{'type': 'text', 'text': text}]}}}


def _response(path, status=200):
    return f'=== GET {path} header=[] ===\nHTTP/1.1 {status}\nFixture body'


def _log(path, status=200):
    return json.dumps({'method': 'GET', 'path': path, 'status': status,
                       'time': '2026-01-01T00:00:00Z', 'client': 'loopback'})


def _requests(events, *, adapter='artex', milestones=True, offline=True):
    bundle = {'manifest': {'source': {'adapter': adapter}}, 'events': events}
    flow = {'messages': [{'id': f'm-{event["id"]}', 'event_ids': [event['id']]} for event in events]}
    return {'profile': {'adapter_id': adapter},
            'requests': [build_explanation_request(bundle, flow, [message['id']], model='local-rules',
                                                   include_milestones=milestones, offline_review=offline)
                         for message in flow['messages']]}


class OfflineMilestoneReviewTests(unittest.TestCase):
    def test_uses_tool_metadata_and_explicit_http_status_even_without_milestones(self):
        events = [
            {'id': 'invoke', 'sequence': 1, 'kind': 'tool.start', 'tool': 'Bash',
             'data': {'arguments': {'command': 'private fixture command'}}},
            _result('return', 2, _response('/fixture', 401), 'Bash'),
            _result('error', 3, 'private fixture detail', 'Read'),
            _result('unknown', 4, 'private fixture detail', '/private/tool'),
        ]
        events[2]['data']['source_record']['is_error'] = True
        evidence = [r['targets'][0]['evidence'][0] for r in _requests(events, milestones=False)['requests']]
        descriptions = [describe_offline_target(item) for item in evidence]
        self.assertEqual(descriptions, [
            ('The recording shows a request to invoke Bash.', 'observed_action'),
            ('The Bash tool result records HTTP status 401.', 'observed_action'),
            ('The Read tool result is marked as an error.', 'observed_action'),
            ('The recording contains a tool result.', 'observed_action'),
        ])

    def test_finding_title_reports_claim_and_omits_route_and_unsafe_words(self):
        titles = ['Missing access control (GET /fixture)', 'Password value SyntheticPrivateValue']
        events = [{'id': str(i), 'sequence': i, 'kind': 'observation', 'data': {'source_table': 'findings',
                   'source_record': {'name': title, 'severity': 'high'}}} for i, title in enumerate(titles)]
        requests = _requests(events, milestones=False)['requests']
        self.assertEqual([describe_offline_target(r['targets'][0]['evidence'][0]) for r in requests], [
            ('Artex recorded a finding claim titled “Missing access control” rated high.', 'observed_action'),
            ('Artex recorded a finding claim rated high.', 'observed_action'),
        ])
        self.assertNotIn('SyntheticPrivateValue', json.dumps(requests))

    def test_uses_recorded_chronology_across_batches_and_own_citations(self):
        completion = 'goal 3 marked met; all goals in this task are met, so the task is automatically completed'
        events = [_result('done', 8, completion, 'prove_goal'),
                  _result('matching-log', 6, _log('/fixture')),
                  _result('duplicate', 4, _response('/fixture')),
                  _result('seen', 3, _response('/fixture')),
                  _result('different', 1, _response('/other'))]
        reviewed = select_offline_milestones(_requests(events))
        self.assertEqual(list(reviewed), ['m-seen', 'm-matching-log', 'm-done'])
        for message_id, milestones in reviewed.items():
            self.assertEqual(milestones[0]['event_ids'], [message_id.removeprefix('m-')])
            self.assertNotIn('/fixture', milestones[0]['label'])
            self.assertEqual(milestones[0]['outcome'], 'success')

    def test_declines_mixed_output_different_status_and_unlinked_claim(self):
        events = [_result('seen', 1, _response('/fixture')),
                  _result('mixed', 2, _log('/fixture') + '\nExtra output'),
                  _result('different-status', 3, _log('/fixture', 201)),
                  _result('claim', 4, 'All goals met')]
        self.assertEqual(select_offline_milestones(_requests(events)), {})

    def test_signals_are_bounded_opaque_and_only_exported_for_opted_in_artex(self):
        events = [_result('seen', 1, _response('/fixture')),
                  _result('truncated', 2, 'x' * 8500 + '\n' + _log('/fixture'))]
        request = _requests(events)
        evidence = request['requests'][0]['targets'][0]['evidence'][0]
        self.assertIn('milestone_signals', evidence)
        self.assertNotIn('/fixture', json.dumps(evidence['milestone_signals']))
        self.assertEqual(select_offline_milestones(request), {})
        for options in ({'milestones': False}, {'adapter': 'generic'}, {'offline': False}):
            self.assertNotIn('milestone_signals', json.dumps(_requests(events, **options)))
