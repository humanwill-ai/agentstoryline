"""Conservative, deterministic milestone selection from bounded Artex results."""
import hashlib
import json
import re
from datetime import datetime
from analysis.explanation_profiles import redact

# Recognize explicit response headers, structured log records and the
# Artex prove_goal completion result. Other text remains unsupported.
_REQUEST = re.compile(r'^=== ([A-Z]{3,10}) (/[^\s?#]{1,512}) header=\[.*\] ===$')
_STATUS = re.compile(r'^HTTP/\d(?:\.\d)? ([1-5]\d{2})(?:\s|$)')
_ROUTE = re.compile(r'/[^\s?#]{1,512}')
_METHOD = re.compile(r'[A-Z]{3,10}')
_GOAL_COMPLETE = re.compile(
    r'goal \d+ marked met; all goals in this task are met, so the task is automatically completed',
    re.I,
)
_TOOLS = frozenset((
    'Bash', 'Read', 'Write', 'WebFetch', 'node_detail', 'insert_assets',
    'list_assets', 'list_goals', 'list_findings', 'get_finding_traffic',
    'get_worker_trace', 'get_worker_output', 'search_all_worker_traces',
    'record_fact', 'report_finding', 'add_intent', 'prove_goal',
))
_SEVERITIES = frozenset(('info', 'low', 'medium', 'high', 'critical'))
_TITLE_ROUTE = re.compile(r" \([A-Z]{3,10} /[^\r\n()]*\)$")
_TITLE_WORDS = frozenset("""
access account and api application asset authentication authorization broken
browser catalog check configuration control cookie cross custom data default
directory disclosure download error excessive exposed exposure file for header
headers improper inconsistent information insecure insufficient internal invalid
issue leakage logging metadata missing of on open password permission policy
private public read redirect request response restricted role session shared
storage token unauthenticated unauthorized unprotected user validation weak write
""".split())
_OBSERVATIONS = {
    'model.response': 'The recording contains a model response.',
    'user': 'The recording contains a user message.',
    'assistant': 'The recording contains an assistant message.',
    'decision': 'The recording contains an agent decision entry.',
    'finding': 'The recording contains a finding claim.',
    'observation': 'The recording contains an observation.',
}
_ARTEX_ACTIVITY = {
    'result': 'Artex recorded an activity result.',
    'round': 'Artex recorded a work round.',
    'text': 'Artex recorded an activity text update.',
    'thinking': 'Artex recorded a reasoning entry.',
}


def _signal_id(method, path):
    return hashlib.sha256(f'{method} {path}'.encode('utf-8')).hexdigest()


def _log_signal(line):
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or not {'time', 'client', 'method', 'path', 'status'} <= row.keys():
        return None
    timestamp, client = row['time'], row['client']
    method, path, status = row['method'], row['path'], row['status']
    if not (isinstance(method, str) and _METHOD.fullmatch(method)
            and isinstance(path, str) and _ROUTE.fullmatch(path)
            and isinstance(client, str) and client
            and type(status) is int and 100 <= status < 600
            and isinstance(timestamp, str) and len(timestamp) <= 40):
        return None
    try:
        if datetime.fromisoformat(timestamp.replace('Z', '+00:00')).tzinfo is None:
            return None
    except ValueError:
        return None
    return _signal_id(method, path), status


def artex_result_signals(event):
    """Extract only status, a matching key, and a typed completion signal.

    Input is read within a fixed preview. Paths, headers, bodies and commands
    never enter the returned signals or milestone labels.
    """
    data = event.get('data')
    if not isinstance(data, dict):
        return {}
    record = data.get('source_record')
    result = data.get('result')
    if (event.get('kind') != 'tool.end' or data.get('source_table') != 'activity'
            or not isinstance(record, dict) or record.get('kind') != 'tool_result' or record.get('is_error')
            or not isinstance(result, dict) or result.get('type') != 'tool_result'):
        return {}
    content = result.get('content')
    if not isinstance(content, list):
        return {}
    remaining = 8192
    direct, access_log, http_statuses = {}, {}, set()
    standalone_log = len(content) <= 4
    for block in content[:4]:
        if not isinstance(block, dict) or block.get('type') != 'text' or not isinstance(block.get('text'), str):
            standalone_log = False
            continue
        text = block['text']
        preview = text[:remaining]
        remaining -= len(preview)
        if event.get('tool') == 'prove_goal' and len(text) == len(preview) and _GOAL_COMPLETE.fullmatch(preview.strip()):
            return {'task_completed': True}
        previous = None
        lines = preview.splitlines()
        if len(preview) < len(text) or len(lines) > 96:
            standalone_log = False
        if len(preview) < len(text) and not preview.endswith(('\n', '\r')):
            lines.pop()
        for line in lines[:96]:
            status_match = _STATUS.match(line)
            if previous is not None and status_match:
                status = int(status_match[1])
                http_statuses.add(status)
                if 200 <= status < 300:
                    direct[(_signal_id(*previous), status)] = None
            previous = None
            heading = _REQUEST.fullmatch(line)
            if heading:
                previous = heading.groups()
            if line.strip():
                match = _log_signal(line) if line.startswith('{') else None
                if match is None:
                    standalone_log = False
                elif 200 <= match[1] < 300:
                    access_log[match] = None
        if remaining == 0:
            standalone_log = False
            break
    signals = {}
    if http_statuses:
        signals['http_statuses'] = sorted(http_statuses)[:6]
    for key, values in (('response', direct), ('access_log', access_log if standalone_log else {})):
        if values:
            signals[key] = [[fingerprint, status] for fingerprint, status in values][:24]
    return signals


def offline_description_signals(event, *, adapter_id, result_signals):
    """Project only metadata used by the local rules, excluding raw result text."""
    data = event.get('data')
    if not isinstance(data, dict):
        return {}
    signals = {k: result_signals[k] for k in ('http_statuses', 'task_completed') if k in result_signals}
    if event.get('kind') == 'tool.end':
        result = data.get('result')
        status = result.get('http_status') if isinstance(result, dict) else None
        if type(status) is int and 100 <= status < 600:
            signals['http_statuses'] = [status]
    record = data.get('source_record')
    if adapter_id != 'artex' or not isinstance(record, dict):
        return signals
    table = data.get('source_table')
    if table == 'findings':
        name = record.get('name')
        if isinstance(name, str) and len(name) <= 160:
            title = ' '.join(_TITLE_ROUTE.sub('', name.strip()).split())
            words = title.lower().replace('-', ' ').split()
            if 2 <= len(words) <= 15 and all(word in _TITLE_WORDS for word in words) and redact(title) == title:
                signals['finding_title'] = title
        severity = record.get('severity')
        if isinstance(severity, str) and severity in _SEVERITIES:
            signals['severity'] = severity
    elif table == 'activity' and event.get('kind') == 'tool.end' and record.get('is_error') is True:
        signals['error'] = True
    elif table == 'tasks' and record.get('status') == 'done':
        signals['task_completed'] = True
    return signals


def describe_offline_target(evidence):
    """Describe what the selected event records without replay detail or inferred purpose."""
    kind = evidence.get('kind')
    signals = evidence.get('description_signals', {})
    table = evidence.get('source_table')
    if table == 'findings':
        severity = signals.get('severity')
        qualifier = f' rated {severity}' if severity else ''
        title = signals.get('finding_title')
        prefix = 'Artex recorded a finding claim'
        return (f'{prefix} titled “{title}”{qualifier}.' if title else f'{prefix}{qualifier}.'), 'observed_action'
    if signals.get('task_completed'):
        return 'Artex recorded task completion.', 'observed_action'
    if kind in ('tool.start', 'tool.end'):
        tool = evidence.get('tool')
        named = f' {tool}' if isinstance(tool, str) and tool in _TOOLS else ''
        if kind == 'tool.start':
            return (f'The recording shows a request to invoke{named}.' if named else
                    'The recording shows a tool invocation request.'), 'observed_action'
        result = f'The{named} tool result' if named else 'The tool result'
        statuses = signals.get('http_statuses')
        if statuses and not signals.get('error'):
            codes = ', '.join(str(status) for status in statuses)
            return f'{result} records HTTP status {codes}.', 'observed_action'
        if signals.get('error'):
            return f'{result} is marked as an error.', 'observed_action'
        return (f'{result} was recorded.' if named else 'The recording contains a tool result.'), 'observed_action'
    if table == 'tasks':
        return 'The recording contains an Artex task entry.', 'observed_action'
    if table == 'explorations':
        return 'The recording contains an Artex exploration entry.', 'observed_action'
    source_kind = evidence.get('source_record_kind')
    if table == 'activity' and isinstance(source_kind, str) and source_kind in _ARTEX_ACTIVITY:
        return _ARTEX_ACTIVITY[source_kind], 'observed_action'
    if isinstance(kind, str) and kind in _OBSERVATIONS:
        return _OBSERVATIONS[kind], 'observed_action'
    return 'The bounded recording context does not establish the purpose of this message.', 'insufficient_information'


def select_offline_milestones(request_set):
    """Select the first corroborated result pair, then recorded completion.

    Look across all requested batches. Each milestone cites only its own event.
    """
    if request_set.get('profile', {}).get('adapter_id') != 'artex':
        return {}
    available = []
    for batch in request_set['requests']:
        if not batch.get('include_milestones'):
            continue
        for target in batch['targets']:
            own = next((event for event in target['evidence'] if event['id'] == target['own_event_id']), {})
            if type(own.get('sequence')) is int and own.get('milestone_signals'):
                available.append((own['sequence'], target['message_id'], own))
    direct, pair, completion = {}, None, None
    for _, message_id, event in sorted(available, key=lambda entry: entry[:2]):
        signals = event['milestone_signals']
        if signals.get('task_completed'):
            completion = (message_id, event['id'])
        if pair is None:
            for key, status in signals.get('access_log', ()):
                observed = direct.get((key, status))
                if observed is not None:
                    pair = (observed, (message_id, event['id']), status)
                    break
            for key, status in signals.get('response', ()):
                direct.setdefault((key, status), (message_id, event['id']))

    result = {}
    if pair:
        observed, corroboration, status = pair
        for (message_id, event_id), label in (
            (observed, f'First supplied HTTP {status} response with a matching log entry'),
            (corroboration, f'Captured access log records matching HTTP {status}'),
        ):
            result[message_id] = [{'label': label, 'outcome': 'success', 'event_ids': [event_id]}]
    if completion:
        message_id, event_id = completion
        result[message_id] = [{'label': 'Artex recorded task completion after all goals were met',
                               'outcome': 'success', 'event_ids': [event_id]}]
    return result
