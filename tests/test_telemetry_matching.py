"""Synthetic offline attachment evidence checks."""
import copy
import json
import unittest

from analysis.telemetry import build_telemetry_attachment, validate_telemetry_attachment


def bundle(prefix, text='Synthetic prompt', reply='Synthetic answer', request_id=None):
    request = {'id': prefix + '-q', 'kind': 'model.request', 'data': {
        'request': {'messages': [{'role': 'user', 'content': text}]},
        'source_session': {'id': 'session-' + prefix, 'sequence': 1}}}
    response = {'id': prefix + '-a', 'kind': 'model.response', 'parent_id': request['id'],
                'data': {'response': {'text': reply}, 'source_record': {'attrs': {}}}}
    if request_id:
        response['data']['source_record']['attrs']['request_id'] = request_id
    return {'manifest': {'run_id': prefix}, 'events': [request, response]}


class TelemetryMatchingTests(unittest.TestCase):
    def compact(self, source):
        from web.render import compact_native_bundle
        source = copy.deepcopy(source)
        source['manifest']['source'] = {'adapter': 'orcareplay' if source['manifest']['run_id'] == 'o' else 'artex'}
        source['manifest']['completeness'] = {'status': 'complete', 'gaps': []}
        return compact_native_bundle(source, {'kind': 'compact-native-view', 'event_count': len(source['events'])})

    def test_compact_and_full_sources_retain_identical_matching_evidence(self):
        a = bundle('a', text='x' * 600, reply='y' * 600)
        o = bundle('o', text='x' * 600, reply='y' * 600)
        expected = build_telemetry_attachment(a, o)
        for primary, telemetry in ((self.compact(a), o), (a, self.compact(o)),
                                   (self.compact(a), self.compact(o))):
            with self.subTest(primary_compact=primary is not a, telemetry_compact=telemetry is not o):
                original = copy.deepcopy((primary, telemetry))
                result = build_telemetry_attachment(primary, telemetry)
                self.assertEqual(result['version'], 2)
                self.assertEqual(result['matches'], expected['matches'])
                self.assertEqual(result['summary'], expected['summary'])
                self.assertEqual(validate_telemetry_attachment(primary, result), result)
                with self.assertRaises(ValueError):
                    validate_telemetry_attachment(primary, dict(result, version=1))
                self.assertEqual((primary, telemetry), original)

    def test_compact_repeated_exact_content_remains_ambiguous(self):
        a, o = bundle('a', text='x' * 600), bundle('o', text='x' * 600)
        a['events'].extend(bundle('duplicate', text='x' * 600)['events'])
        result = build_telemetry_attachment(self.compact(a), self.compact(o))
        self.assertEqual(result['matches'], [])
        self.assertEqual(result['ambiguous_orca_request_ids'], ['o-q'])

    def test_compact_different_tails_conflict_despite_shared_id_and_equal_previews(self):
        a = self.compact(bundle('a', text='x' * 600 + ' primary', reply='y' * 600 + ' primary', request_id='same'))
        o = self.compact(bundle('o', text='x' * 600 + ' telemetry', reply='y' * 600 + ' telemetry', request_id='same'))
        self.assertEqual(a['events'][0]['data']['request'], o['events'][0]['data']['request'])
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['matches'], [])
        self.assertEqual(result['summary']['conflicting_exchanges'], 1)
        self.assertEqual(set(result['conflicts'][0]['fields']), {'body', 'messages'})

    def test_malformed_compact_evidence_index_is_rejected(self):
        a, o = self.compact(bundle('a')), bundle('o')
        original_index = a['manifest']['extensions']['telemetry_match_evidence']
        for index in (None, {}, {'version': 99, 'events': {}},
                      dict(original_index, events=[]), dict(original_index, events={})):
            with self.subTest(index=index):
                bad = copy.deepcopy(a)
                bad['manifest']['extensions']['telemetry_match_evidence'] = index
                with self.assertRaises(ValueError):
                    build_telemetry_attachment(bad, o)

    def test_older_compact_without_index_refuses_new_matching(self):
        a = self.compact(bundle('a'))
        a['manifest']['extensions'].pop('telemetry_match_evidence', None)
        with self.assertRaisesRegex(ValueError, '(?i)(compact|evidence|reimport|re-import)'):
            build_telemetry_attachment(a, bundle('o'))

    def test_legacy_compact_attachment_reopens_unchanged(self):
        from analysis.explanations import recording_fingerprint
        a = self.compact(bundle('a', text='x' * 600, reply='y' * 600))
        a['manifest']['extensions'].pop('telemetry_match_evidence', None)
        o = bundle('o', text=a['events'][0]['data']['request']['messages'][0]['content'],
                   reply=a['events'][1]['data']['response']['text'])
        historical = {
            'version': 1, 'primary_fingerprint': recording_fingerprint(a),
            'telemetry_fingerprint': recording_fingerprint(o), 'bundle': o,
            'matches': [{'artex_request_id': 'a-q', 'artex_response_id': 'a-a',
                         'orca_request_id': 'o-q', 'orca_response_id': 'o-a', 'session_id': 'session-o',
                         'basis': 'exact_recorded_content', 'evidence': {
                             'equal_fields': ['body', 'messages'], 'shared_request_ids': [],
                             'content_sha256': {
                                 'body': 'fa7ba90bbfd359cc0f8da280762fb5fd36937faed17e4f1fa94281c0fd8ecf63',
                                 'messages': '768b3b505487280e4ad074c4996306219e81eb36fc0a3307cae0adc7068ae143'}}}],
            'unmatched_orca_request_ids': [], 'ambiguous_orca_request_ids': [], 'conflicts': [],
            'summary': {'matched_exchanges': 1, 'orca_only_exchanges': 0,
                        'ambiguous_exchanges': 0, 'conflicting_exchanges': 0, 'unresolved_sessions': 0}}
        before = copy.deepcopy((a, historical))
        self.assertEqual(validate_telemetry_attachment(a, json.loads(json.dumps(historical))), historical)
        self.assertEqual((a, historical), before)
        forged = copy.deepcopy(historical)
        forged['matches'][0]['artex_request_id'] = 'invented'
        with self.assertRaises(ValueError):
            validate_telemetry_attachment(a, forged)

    def test_exact_content_preserves_sources_and_binding(self):
        a, o = bundle('a'), bundle('o')
        originals = copy.deepcopy((a, o))
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['summary']['matched_exchanges'], 1)
        self.assertEqual(result['matches'][0]['artex_response_id'], 'a-a')
        self.assertEqual((a, o), originals)
        self.assertEqual(validate_telemetry_attachment(a, result), result)
        result['bundle']['manifest']['run_id'] = 'changed'
        self.assertEqual(o, originals[1])
        with self.assertRaises(ValueError):
            validate_telemetry_attachment(a, result)

    def test_forgery_and_stale_primary_rejected(self):
        a, o = bundle('a'), bundle('o')
        result = build_telemetry_attachment(a, o)
        forged = copy.deepcopy(result)
        forged['matches'][0]['artex_request_id'] = 'invented'
        with self.assertRaises(ValueError):
            validate_telemetry_attachment(a, forged)
        a['events'][0]['data']['request']['messages'][0]['content'] = 'new'
        with self.assertRaises(ValueError):
            validate_telemetry_attachment(a, result)

    def test_session_model_time_are_not_identity(self):
        a, o = bundle('a', 'one', 'first'), bundle('o', 'two', 'second')
        for b in (a, o):
            b['events'][0].update(timestamp='2026-01-01T00:00:00Z')
            b['events'][0]['data'].update(source_session={'id': 'same'}, model='same')
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['summary']['matched_exchanges'], 0)
        self.assertEqual(result['unmatched_orca_request_ids'], ['o-q'])

    def test_repeated_content_is_ambiguous_in_both_directions(self):
        a, o = bundle('a'), bundle('o')
        a['events'].extend(bundle('a2')['events'])
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['ambiguous_orca_request_ids'], ['o-q'])
        a = bundle('a')
        o['events'].extend(bundle('o2')['events'])
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['summary']['ambiguous_exchanges'], 2)
        self.assertEqual(result['matches'], [])

    def test_shared_id_never_overrides_conflicting_content(self):
        a = bundle('a', reply='one', request_id='shared')
        o = bundle('o', reply='two', request_id='shared')
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['matches'], [])
        self.assertEqual(result['summary']['conflicting_exchanges'], 1)

    def test_sse_normalization_ignores_envelope_clock_only(self):
        a, o = bundle('a'), bundle('o')
        def stream(created):
            return 'data: ' + json.dumps({'id': 'chatcmpl-shared', 'created': created,
                'choices': [{'index': 0, 'delta': {'content': 'Hello'}}]}) + '\n\ndata: [DONE]\n'
        a['events'][1]['data']['source_record']['raw_response'] = stream(1)
        o['events'][1]['data']['resolved_payload'] = stream(2)
        o['events'][0]['data']['request']['messages'][0]['content'] = [{'type': 'text', 'text': 'Synthetic prompt'}]
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['summary']['matched_exchanges'], 1)
        self.assertIn('body', result['matches'][0]['evidence']['equal_fields'])

    def test_shared_id_with_missing_content_and_orca_only_are_explicit(self):
        a, o = bundle('a', request_id='same'), bundle('o', request_id='same')
        for b in (a, o):
            b['events'][0]['data'].pop('request')
            b['events'][1]['data'].pop('response')
        o['events'].extend(bundle('extra', 'different', 'different')['events'])
        result = build_telemetry_attachment(a, o)
        self.assertEqual(result['matches'][0]['basis'], 'shared_request_id')
        self.assertEqual(result['summary']['orca_only_exchanges'], 1)


if __name__ == '__main__':
    unittest.main()
