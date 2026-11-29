"""Evidence-preserving display geometry for recorded storyline time."""

import math

from adapters.registry import source_identity
from web.storyline import _time


MIN_IDLE_MS = 30_000
COMPACT_IDLE_MS = 5_000
_ACTIVITY_TIMESTAMP_BASES = {
    'model.request': 'recorded_request_started_at',
    'model.response': 'recorded_response_ended_at',
    'tool.start': 'recorded_activity_observed_at',
    'tool.end': 'recorded_activity_observed_at',
}


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def build_activity_window(bundle, *, origin_timestamp, duration_ms, time_mode):
    """Locate the first and last observed Artex model or tool records."""
    if (time_mode != 'recorded' or not _number(duration_ms)
            or source_identity(bundle)['adapter_id'] != 'artex'):
        return None
    origin = _time(origin_timestamp)
    if origin is None:
        return None
    first = last = None
    for event in bundle.get('events', []):
        kind = event.get('kind') if isinstance(event, dict) else None
        basis = _ACTIVITY_TIMESTAMP_BASES.get(kind) if isinstance(kind, str) else None
        if basis is None:
            continue
        data = event.get('data')
        if not isinstance(data, dict) or data.get('timestamp_basis') != basis:
            continue
        stamp = _time(event.get('timestamp'))
        if stamp is None or not isinstance(event.get('id'), str):
            continue
        endpoint = ((stamp - origin).total_seconds() * 1000, event['id'])
        first = endpoint if first is None else min(first, endpoint)
        last = endpoint if last is None else max(last, endpoint)
    if first is None or not 0 <= first[0] < last[0] <= duration_ms:
        return None
    if max(first[0], duration_ms - last[0]) < MIN_IDLE_MS:
        return None
    return {'start_ms': first[0], 'end_ms': last[0],
            'start_event_id': first[1], 'end_event_id': last[1]}


def update_activity_window(bundle, flow):
    """Recompute the alternate clock from source evidence for this flow."""
    window = build_activity_window(bundle, origin_timestamp=flow.get('origin_timestamp'),
                                   duration_ms=flow.get('duration_ms'), time_mode=flow.get('time_mode'))
    if window is None:
        flow.pop('activity_window', None)
    else:
        flow['activity_window'] = window


def _unique(values):
    if isinstance(values, (str, bytes, dict)):
        return []
    try:
        return list(dict.fromkeys(value for value in values if isinstance(value, str)))
    except TypeError:
        return []


def _activity_coverage(storyline, flow):
    """Return merged occupied spans with exact endpoint evidence references."""
    units = []
    events_by_activity = {}

    def unit(start, end, activity_ids=(), event_ids=()):
        units.append({'start': max(0, start), 'end': max(0, end),
                      'ids': dict.fromkeys(activity_ids),
                      'event_ids': dict.fromkeys(event_ids)})

    def point(value, activity_ids=(), event_ids=()):
        if _number(value):
            unit(value, value, activity_ids, event_ids)

    activities = storyline.get('activities', [])
    for activity in activities if isinstance(activities, list) else []:
        if not isinstance(activity, dict) or not isinstance(activity.get('id'), str):
            continue
        activity_id = activity['id']
        events_by_activity[activity_id] = _unique(activity.get('event_ids', []))
        start, end = activity.get('start_ms'), activity.get('end_ms')
        if (activity.get('timing') == 'interval' and _number(start) and _number(end)
                and end >= start):
            unit(start, end, [activity_id], events_by_activity[activity_id])
            continue
        # Incomplete and conflicting endpoints are separate observations. They
        # must not create an apparently occupied interval between the two.
        for position in _unique_numbers(start, end):
            unit(position, position, [activity_id], events_by_activity[activity_id])

    messages = flow.get('messages', [])
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        activity_id = message.get('activity_id')
        activity_ids = [activity_id] if isinstance(activity_id, str) else []
        event_ids = _unique(message.get('event_ids', []))
        event_ids += [event_id for aid in activity_ids
                      for event_id in events_by_activity.get(aid, [])]
        point(message.get('offset_ms'), activity_ids, event_ids)

    edges = storyline.get('edges', [])
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, dict):
            continue
        for prefix in ('source', 'target'):
            activity_id, event_id = edge.get(prefix + '_activity_id'), edge.get(prefix + '_event_id')
            activity_ids = [activity_id] if isinstance(activity_id, str) else []
            event_ids = ([event_id] if isinstance(event_id, str) else [])
            event_ids += [item for aid in activity_ids for item in events_by_activity.get(aid, [])]
            point(edge.get(prefix + '_ms'), activity_ids, event_ids)

    logical = flow.get('logical_storyline')
    associations = logical.get('activity_entities', {}) if isinstance(logical, dict) else {}
    for activity_id, association in associations.items() if isinstance(associations, dict) else []:
        if not isinstance(activity_id, str) or not isinstance(association, dict):
            continue
        point(association.get('target_ms'), [activity_id],
              events_by_activity.get(activity_id, []))

    units.sort(key=lambda unit: (unit['start'], unit['end']))
    merged = []
    for unit in units:
        # Keep insertion order within each endpoint and accumulate ties in place.
        if not merged or unit['start'] > merged[-1]['end']:
            merged.append({'start': unit['start'], 'end': unit['end'],
                           'start_ids': unit['ids'].copy(), 'end_ids': unit['ids'],
                           'start_event_ids': unit['event_ids'].copy(),
                           'end_event_ids': unit['event_ids']})
            continue
        current = merged[-1]
        if unit['start'] == current['start']:
            current['start_ids'].update(unit['ids'])
            current['start_event_ids'].update(unit['event_ids'])
        if unit['end'] > current['end']:
            current['end'] = unit['end']
            current['end_ids'] = unit['ids']
            current['end_event_ids'] = unit['event_ids']
        elif unit['end'] == current['end']:
            current['end_ids'].update(unit['ids'])
            current['end_event_ids'].update(unit['event_ids'])
    return merged


def _unique_numbers(*values):
    result = []
    for value in values:
        if _number(value) and value not in result:
            result.append(value)
    return result


def build_story_axis(storyline, flow, *, min_idle_ms=MIN_IDLE_MS,
                     compact_idle_ms=COMPACT_IDLE_MS):
    """Build an additive display-time map without rewriting recorded time.

    Long spaces are eligible only when no source activity occupies them. The
    returned map is presentation metadata: all recorded timestamps, offsets,
    activity bounds, dependencies, and playback pacing remain authoritative.
    """
    storyline = storyline if isinstance(storyline, dict) else {}
    flow = flow if isinstance(flow, dict) else {}
    if not _number(min_idle_ms) or min_idle_ms < 0:
        raise ValueError('story axis idle threshold must be a finite nonnegative number')
    if not _number(compact_idle_ms) or compact_idle_ms < 0:
        raise ValueError('story axis compact width must be a finite nonnegative number')
    durations = [value for value in (storyline.get('duration_ms'), flow.get('duration_ms'))
                 if _number(value) and value >= 0]
    duration = max(durations, default=0)
    base = {'version': 1, 'mode': 'recorded',
            'recorded_duration_ms': duration, 'display_duration_ms': duration,
            'threshold_ms': min_idle_ms, 'compact_idle_ms': compact_idle_ms,
            'segments': []}
    if duration <= 0:
        return base
    if flow.get('time_mode') != 'recorded':
        base['mode'] = 'review_sequence'
        base['segments'].append(_segment('recorded', 0, duration, 0, duration))
        return base

    # A message timestamp occupies its point on the axis. If even those
    # points alone leave no eligible gap, adding activities and edges cannot
    # open one. Avoid assembling endpoint evidence for an unbroken segment.
    offsets = sorted({point for message in (flow['messages'] if isinstance(flow.get('messages'), list) else ())
                      if isinstance(message, dict)
                      and _number(point := message.get('offset_ms')) and 0 <= point <= duration})
    previous = 0
    for point in (*offsets, duration):
        gap = point - previous
        if gap >= min_idle_ms and gap > compact_idle_ms:
            break
        previous = point
    else:
        base['segments'].append(_segment('recorded', 0, duration, 0, duration))
        return base

    coverage = _activity_coverage(storyline, flow)
    coverage = [unit for unit in coverage if unit['start'] <= duration and unit['end'] >= 0]
    gaps = []
    for left, right in zip(coverage, coverage[1:]):
        start, end = min(duration, left['end']), min(duration, right['start'])
        if end - start < min_idle_ms or end - start <= compact_idle_ms:
            continue
        boundary_activities = list(left['end_ids'] | right['start_ids'])
        boundary_events = list(left['end_event_ids'] | right['start_event_ids'])
        gaps.append({'start': start, 'end': end,
                     'boundary_activity_ids': boundary_activities,
                     'boundary_event_ids': boundary_events})

    if not gaps:
        base['segments'].append(_segment('recorded', 0, duration, 0, duration))
        return base

    base['mode'] = 'condensed_idle'
    recorded_cursor = display_cursor = 0
    for gap in gaps:
        if gap['start'] > recorded_cursor:
            length = gap['start'] - recorded_cursor
            base['segments'].append(_segment(
                'recorded', recorded_cursor, gap['start'], display_cursor,
                display_cursor + length))
            display_cursor += length
        recorded_span = gap['end'] - gap['start']
        break_end = display_cursor + compact_idle_ms
        item = _segment('idle_break', gap['start'], gap['end'],
                        display_cursor, break_end)
        item.update({'omitted_ms': recorded_span - compact_idle_ms,
                     'label': _duration_label(recorded_span) + ' with no recorded activity · condensed',
                     'boundary_activity_ids': gap['boundary_activity_ids'],
                     'boundary_event_ids': gap['boundary_event_ids']})
        base['segments'].append(item)
        recorded_cursor, display_cursor = gap['end'], break_end
    if recorded_cursor < duration:
        length = duration - recorded_cursor
        base['segments'].append(_segment(
            'recorded', recorded_cursor, duration, display_cursor,
            display_cursor + length))
        display_cursor += length
    base['display_duration_ms'] = display_cursor
    return base


def _segment(kind, recorded_start, recorded_end, display_start, display_end):
    return {'kind': kind, 'recorded_start_ms': recorded_start,
            'recorded_end_ms': recorded_end, 'display_start_ms': display_start,
            'display_end_ms': display_end}


def _duration_label(milliseconds):
    seconds = int(round(milliseconds / 1000))
    minutes, seconds = divmod(seconds, 60)
    if minutes:
        return f'{minutes:02d}:{seconds:02d}'
    return f'{seconds}s'
