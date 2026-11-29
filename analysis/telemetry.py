"""Conservative, reproducible attachment of supplemental model telemetry.

Neither source is mutated. Session labels, clocks and model names are never
identity evidence; matching is one-to-one and requires recorded content or IDs.
"""
from copy import deepcopy
import hashlib
import json
import re

from .explanations import recording_fingerprint


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            pass
    return value


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def _object(value):
    return value if isinstance(value, dict) else {}


def _response(event):
    d = _object(event.get('data'))
    row = _object(d.get('source_record'))
    raw = row.get('raw_response') or d.get('resolved_payload')
    if isinstance(raw, str) and raw.startswith('data:'):
        chunks = []
        ids = set()
        for line in raw.splitlines():
            if not line.startswith('data:'):
                continue
            item = _json(line[5:].strip())
            if not isinstance(item, dict):
                continue
            if isinstance(item.get('id'), str) and item['id']:
                ids.add(item['id'])
            # Preserve every semantic chunk and its ordering, ignoring envelope clocks.
            choices = item.get('choices')
            if choices:
                chunks.append(choices)
        return (_canonical(chunks) if chunks else None), ids
    value = _json(row.get('response_body')) or d.get('response')
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if k not in ('usage', 'model', 'id', 'created')}
    return (_canonical(value) if value else None), set()


def _request(event):
    d = _object(event.get('data'))
    row = _object(d.get('source_record'))
    value = _json(row.get('raw_request'))
    if not isinstance(value, dict):
        value = d.get('request')
    if not isinstance(value, dict):
        value = _json(row.get('request_body'))
    if not isinstance(value, dict) or not isinstance(value.get('messages'), list) or not value['messages']:
        return None
    if any(not isinstance(m, dict) for m in value['messages']):
        return None
    messages = list(value['messages'])
    # String and singleton text-block content have identical semantics.
    for i, message in enumerate(messages):
        content = message.get('content')
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get('type') == 'text':
            messages[i] = dict(message, content=content[0].get('text', ''))
    system = value.get('system')
    if system:
        if isinstance(system, list) and all(isinstance(s, str) for s in system):
            system = '\n\n'.join(system)
        messages.insert(0, {'role': 'system', 'content': system})
    return _canonical(messages)


_MODEL_KINDS = ('model.request', 'model.response')
_EVIDENCE = 'telemetry_match_evidence'


def require_match_evidence(bundle):
    extensions = bundle['manifest'].get('extensions', {})
    if extensions.get('native_source_evidence') and _EVIDENCE not in extensions:
        raise ValueError('This compact recording predates exact telemetry matching. '
                         'Re-import the original native recording before attaching OrcaRouter telemetry.')


def _event_signature(event):
    data = _object(event.get('data'))
    row = _object(data.get('source_record'))
    ids = set()
    session = _object(data.get('source_session'))
    fields = {'session': session.get('id')}
    if event['kind'] == 'model.request':
        content = _request(event)
        request = data.get('request')
        model = (_object(data.get('model_identity')).get('model') or row.get('model')
                 or (request.get('model') if isinstance(request, dict) else None))
        fields.update(model=model.rsplit('/', 1)[-1] if isinstance(model, str) else None,
                      sequence=session.get('sequence'))
    else:
        content, ids = _response(event)
        fields['causes'] = _object(data.get('source_causes')).get('sequences', [])
    rid = _object(row.get('attrs')).get('request_id')
    if isinstance(rid, str) and rid:
        ids.add(rid.removeprefix('chatcmpl-'))
    fields['request_ids'] = sorted({value.removeprefix('chatcmpl-') for value in ids})
    fields['sha256'] = hashlib.sha256(content.encode()).hexdigest() if content else None
    return fields


def compact_match_evidence(bundle):
    """Capture only the exact fields needed for matching, before source previews are made."""
    return {'version': 1, 'events': {e['id']: _event_signature(e) for e in bundle['events']
                                     if e['kind'] in _MODEL_KINDS}}


def _index(bundle, *, historical=False):
    extensions = bundle['manifest'].get('extensions', {})
    if not extensions.get('native_source_evidence'):
        return None
    if _EVIDENCE not in extensions:
        if not historical:
            require_match_evidence(bundle)
        return None
    index = extensions[_EVIDENCE]
    events = {e['id']: e['kind'] for e in bundle['events'] if e['kind'] in _MODEL_KINDS}
    error = 'Invalid compact telemetry matching evidence'
    if (not isinstance(index, dict) or set(index) != {'version', 'events'}
            or type(index['version']) is not int or index['version'] != 1
            or not isinstance(index['events'], dict) or index['events'].keys() != events.keys()):
        raise ValueError(error)
    for eid, row in index['events'].items():
        request = events[eid] == 'model.request'
        expected = {'session', 'request_ids', 'sha256'} | ({'model', 'sequence'} if request else {'causes'})
        if not isinstance(row, dict) or set(row) != expected:
            raise ValueError(error)
        digest, ids = row['sha256'], row['request_ids']
        if (digest is not None and (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest))
                or not isinstance(ids, list) or not all(isinstance(value, str) for value in ids)
                or ids != sorted(set(ids))
                or row['session'] is not None and not isinstance(row['session'], str)):
            raise ValueError(error)
        if request:
            if (row['model'] is not None and not isinstance(row['model'], str)
                    or row['sequence'] is not None and type(row['sequence']) is not int):
                raise ValueError(error)
        elif not isinstance(row['causes'], list) or not all(type(seq) is int for seq in row['causes']):
            raise ValueError(error)
    return index['events']


def _exchanges(bundle, *, historical=False):
    signatures = _index(bundle, historical=historical)
    if signatures is None:
        signatures = compact_match_evidence(bundle)['events']
    requests = [e for e in bundle['events'] if e['kind'] == 'model.request']
    responses = [e for e in bundle['events'] if e['kind'] == 'model.response']
    result = []
    for req in requests:
        q = signatures[req['id']]
        session = q['session']
        linked = [r for r in responses if r.get('parent_id') == req['id'] or
                  (req.get('call_id') and r.get('call_id') == req['call_id']) or
                  (session and signatures[r['id']]['session'] == session and
                   q['sequence'] in signatures[r['id']]['causes'])]
        resp = linked[0] if len(linked) == 1 else None
        answer = signatures[resp['id']] if resp else {}
        result.append({'request': req, 'response': resp, 'session': session, 'model': q['model'],
                       'body': answer.get('sha256'), 'messages': q['sha256'],
                       'ids': set(q['request_ids']).union(answer.get('request_ids', []))})
    return result


def build_telemetry_attachment(artex_bundle, orca_bundle):
    """Build an evidence map. Ambiguity is retained instead of tie-broken."""
    return _build_attachment(artex_bundle, orca_bundle, historical=False)


def _build_attachment(artex_bundle, orca_bundle, *, historical):
    primary, telemetry = (_exchanges(b, historical=historical) for b in (artex_bundle, orca_bundle))
    candidates, conflicts = {}, []
    for oi, o in enumerate(telemetry):
        candidates[oi] = []
        for ai, a in enumerate(primary):
            equal = [field for field in ('body', 'messages') if a[field] and a[field] == o[field]]
            shared = sorted(a['ids'] & o['ids'])
            differing = [field for field in ('body', 'messages') if a[field] and o[field] and a[field] != o[field]]
            if not equal and not shared:
                continue
            if a['model'] and o['model'] and a['model'] != o['model']:
                differing.append('model')
            if differing:
                conflicts.append({'orca_request_id': o['request']['id'], 'artex_request_id': a['request']['id'],
                                  'fields': differing, 'reason': 'Recorded content disagrees'})
                continue
            candidates[oi].append((ai, equal, shared))
    reverse = {}
    for oi, choices in candidates.items():
        for ai, _, _ in choices:
            reverse.setdefault(ai, []).append(oi)
    matches, unmatched, ambiguous = [], [], []
    conflict_ids = {c['orca_request_id'] for c in conflicts}
    for oi, o in enumerate(telemetry):
        choices = candidates[oi]
        if len(choices) != 1 or len(reverse[choices[0][0]]) != 1:
            (ambiguous if choices else unmatched).append(o['request']['id'])
            continue
        ai, equal, shared = choices[0]
        a = primary[ai]
        matches.append({'artex_request_id': a['request']['id'],
                        'artex_response_id': a['response']['id'] if a['response'] else None,
                        'orca_request_id': o['request']['id'],
                        'orca_response_id': o['response']['id'] if o['response'] else None,
                        'session_id': o['session'], 'basis': 'exact_recorded_content' if equal else 'shared_request_id',
                        'evidence': {'equal_fields': equal, 'shared_request_ids': shared,
                                     'content_sha256': {f: a[f] for f in equal}}})
    matched_ids = {m['orca_request_id'] for m in matches}
    unresolved = {o['session'] for o in telemetry if o['session'] and o['request']['id'] not in matched_ids}
    indexed = any(_EVIDENCE in b['manifest'].get('extensions', {}) for b in (artex_bundle, orca_bundle))
    return {'version': 2 if indexed else 1, 'primary_fingerprint': recording_fingerprint(artex_bundle),
            'telemetry_fingerprint': recording_fingerprint(orca_bundle), 'bundle': deepcopy(orca_bundle),
            'matches': matches, 'unmatched_orca_request_ids': unmatched,
            'ambiguous_orca_request_ids': ambiguous, 'conflicts': conflicts,
            'summary': {'matched_exchanges': len(matches), 'orca_only_exchanges': len(unmatched),
                        'ambiguous_exchanges': len(ambiguous), 'conflicting_exchanges': len(conflict_ids),
                        'unresolved_sessions': len(unresolved)}}


def validate_telemetry_attachment(artex_bundle, attachment):
    """Reject stale bindings or forged maps; return the independently rebuilt map."""
    if not isinstance(attachment, dict) or not isinstance(attachment.get('bundle'), dict):
        raise ValueError('Invalid telemetry attachment')
    # Saved compact v1 maps must still reproduce their original preview-based result.
    # Only the reopen path may use that historical evidence.
    if type(attachment.get('version')) is not int or attachment['version'] not in (1, 2):
        raise ValueError('Invalid telemetry attachment version')
    expected = _build_attachment(artex_bundle, attachment['bundle'], historical=attachment['version'] == 1)
    if attachment != expected:
        raise ValueError('Telemetry attachment does not match its recorded sources')
    return expected
