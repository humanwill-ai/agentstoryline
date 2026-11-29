"""Server-owned chronological index and page-local viewer projections."""
from bisect import bisect_left
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
import tempfile
from weakref import finalize
import zlib

from adapters.registry import source_identity
from analysis.explanation_handoff import LOCAL_MODEL
from web.recording import MAX_BYTES
from web.storyline import _finding_label, _time
from web.time_axis import build_activity_window

PAGE_SIZE = 1000
_INDEX_ENTRY = f"""
    CASE WHEN typeof(size) = 'integer' THEN size END,
    CASE WHEN typeof(digest) = 'blob' AND length(digest) = 32 THEN digest END,
    CASE WHEN typeof(data) = 'blob' AND length(data) <= {MAX_BYTES + 1024 * 1024} THEN data END
"""


def _fields(row, *keys):
    return {key: row[key] for key in keys if key in row}


def _manifest_summary(manifest):
    result = _fields(manifest, 'schema_version', 'run_id', 'started_at')
    result['agent'] = _fields(manifest['agent'], 'name', 'version')
    result['completeness'] = _fields(manifest['completeness'], 'status', 'gaps')
    if 'source' in manifest:
        source = manifest['source']
        result['source'] = {key: value for key, value in _fields(
            source, 'adapter', 'format', 'format_version', 'capture_surface').items()
                            if type(value) in (str, int)}
        if isinstance(source.get('sanitization'), dict):
            result['source']['sanitization'] = _fields(source['sanitization'], 'kind')
    compact = manifest.get('extensions', {}).get('native_source_evidence')
    if isinstance(compact, dict):
        result['extensions'] = {'native_source_evidence': _fields(compact, 'kind', 'event_count')}
    return result


def _recorded_stamp(event):
    if event.get('data', {}).get('timestamp_basis') == 'snapshot_export_fallback':
        return None
    return _time(event.get('timestamp'))


def _suggested_markers(annotation, marker):
    eid = marker['id']
    provenance = annotation.get('provenance', {})
    method = provenance.get('method')
    local_rules = (method == 'offline-development-worker'
                   and provenance.get('model') == LOCAL_MODEL
                   and provenance.get('provider') == 'agentstoryline-local')
    for index, entry in enumerate(annotation.get('milestones', []), 1):
        yield dict(marker, id=f'{eid}:suggested-milestone:{index}', event_id=eid,
                   title=entry['label'], outcome=entry['outcome'], provenance='suggested',
                   method=method, local_rules=local_rules)


def _attach_annotations(result, explanations):
    message_ids = {message['id'] for message in result['flow']['messages']}
    selected = [item for item in explanations.get('annotations', [])
                if item['message_id'] in message_ids]
    if selected:
        result['explanations'] = dict(explanations, annotations=selected)


class PagedRecording:
    def __init__(self, payload, recording_id):
        bundle, flow, story = (payload[key] for key in ('bundle', 'flow', 'storyline'))
        stamps = {event['id']: _recorded_stamp(event) for event in bundle['events']}
        known = [stamp for stamp in stamps.values() if stamp is not None]
        initial = _time(bundle['manifest'].get('started_at'))
        origin = min(known + ([initial] if initial is not None else [])) if known else None
        story_origin = _time(story.get('origin_timestamp'))
        self.story_shift_ms = ((story_origin - origin).total_seconds() * 1000
                               if story_origin is not None and origin is not None else 0)
        self.elapsed = {eid: (stamp - origin).total_seconds() * 1000 if stamp else None
                        for eid, stamp in stamps.items()}
        self.events = sorted(bundle['events'], key=lambda event: (
            stamps[event['id']] is None, stamps[event['id']], event['sequence']))
        self.index_by_id = {event['id']: i for i, event in enumerate(self.events)}
        self.known_offsets = [self.elapsed[event['id']] for event in self.events
                              if self.elapsed[event['id']] is not None]
        self.recording_id = recording_id
        self.total_pages = (len(self.events) + PAGE_SIZE - 1) // PAGE_SIZE
        self.manifest = _manifest_summary(bundle['manifest'])
        self.messages = {message['event_ids'][0]: message for message in flow['messages']}
        self.messages_by_id = {message['id']: message for message in flow['messages']}
        self.activities = {eid: activity for activity in story['activities'] for eid in activity['event_ids']}
        self.complete_activities = set()
        for activity in story['activities']:
            ids = activity['event_ids']
            if ids and all(self.elapsed.get(eid) is not None for eid in ids) and len(
                    {self.index_by_id[eid] // PAGE_SIZE for eid in ids}) == 1:
                self.complete_activities.add(activity['id'])
        self.actors = {actor['id']: actor for actor in flow['actors']}
        self.entities = {entity['id']: _fields(entity, 'id', 'display_name', 'display_role',
                         'kind', 'avatar_kind', 'accent', 'provider', 'display_model_basis',
                         'primary_lane') for entity in flow.get('entities', [])}
        used_entities = {message.get(field) for message in flow['messages']
                         for field in ('entity_id', 'owner_entity_id', 'target_entity_id', 'model_entity_id')}
        self.lanes = {lane['id']: lane for lane in flow['logical_storyline']['lanes']}
        self.local_activity_lanes = flow['logical_storyline']['activity_lanes']
        self.annotation_by_activity = {entry['activity_id']: entry for entry in
                                       flow['logical_storyline'].get('annotations', [])}
        self.activity_entities = flow['logical_storyline'].get('activity_entities', {})
        self.groups_by_page = {}
        for group in flow['logical_storyline'].get('activity_groups', []):
            ids = group.get('event_ids', [])
            if not ids or any(eid not in self.index_by_id for eid in ids):
                continue
            page = self.index_by_id[ids[0]] // PAGE_SIZE + 1
            if (any(self.index_by_id[eid] // PAGE_SIZE + 1 != page for eid in ids) or
                    any(aid not in self.complete_activities for aid in group.get('source_activity_ids', []))):
                continue
            item = _fields(group, 'id', 'entity_id', 'lane_id', 'label', 'kind', 'category',
                           'event_ids', 'source_activity_ids', 'meaningful_activity_ids',
                           'start_ms', 'end_ms', 'timing', 'provenance')
            for key in ('start_ms', 'end_ms'):
                if item.get(key) is not None:
                    item[key] += self.story_shift_ms
            self.groups_by_page.setdefault(page, []).append(item)
        self.sessions_by_activity = {}
        for lane in self.lanes.values():
            for session, activity_ids in lane.get('worker_sessions', {}).items():
                for aid in activity_ids:
                    self.sessions_by_activity[aid] = session

        participants = {}
        for role in ('workers', 'coordinators', 'agents'):
            participants[role] = [_fields(item, 'id', 'identity', 'display_name', 'display_role',
                                          'display_model', 'provider', 'avatar_kind', 'accent',
                                          'source_session_id')
                                  for item in flow['participants'].get(role, [])]
            participants[role[:-1] + '_count'] = len(participants[role])
        participants.update(_fields(flow['participants'], 'notes', 'recorded_worker_slots',
                                    'worker_intent_sessions'))
        collection = flow.get('collection', {})
        if collection:
            participants['session_count'] = len(collection.get('sessions', []))
        findings = []
        if source_identity(bundle)['adapter_id'] == 'artex':
            for event in self.events:
                title = _finding_label(event.get('data', {}))
                if event['kind'] == 'observation' and title:
                    findings.append(dict(self._marker(event['id']), title=title))
        self.reported_milestones = [
            dict(self._marker(eid), id=f'{eid}:source-milestone:{index}', event_id=eid,
                 title=entry['label'], outcome=entry['outcome'], provenance='source_reported')
            for eid, message in self.messages.items()
            for index, entry in enumerate(message.get('milestones', []), 1)
        ]
        self.summary = {
            'duration_ms': self.known_offsets[-1] if self.known_offsets else 0,
            'origin_timestamp': origin.isoformat().replace('+00:00', 'Z') if origin else None,
            'participants': participants, 'findings': findings,
            'participant_entities': [entity for entity in self.entities.values()
                                     if entity['id'] in used_entities and entity.get('primary_lane') is not False],
            'logical_lanes': [_fields(lane, 'id', 'label', 'kind', 'accent', 'avatar_kind', 'detail')
                              for lane in self.lanes.values()],
            'source_lanes': [_fields(lane, 'id', 'label', 'detail') for lane in story['lanes']],
            'intent_sessions': [{'id': session, 'label': session, 'lane_id': lane['id'],
                                 'lane_label': lane['label']}
                                for lane in self.lanes.values()
                                for session in lane.get('worker_sessions', {})],
            'counts': {'events': len(self.events), 'messages': len(flow['messages']),
                       'activities': len(story['activities']), 'findings': len(findings)},
            'page_ranges': [self._page_range(page) for page in range(1, self.total_pages + 1)],
            'full_view_available': all(len(rows) <= 5000 for rows in (
                self.events, flow['messages'], flow['actors'], story['activities'], story['lanes'])),
        }
        window = build_activity_window(bundle, origin_timestamp=self.summary['origin_timestamp'],
                                       duration_ms=self.summary['duration_ms'], time_mode=flow.get('time_mode'))
        if window is not None:
            self.summary['activity_window'] = window
        axis = flow.get('story_axis') or {}
        if (self.story_shift_ms == 0 and flow.get('time_mode') == 'recorded' and
                axis.get('recorded_duration_ms') == self.summary['duration_ms']):
            self.summary['story_axis'] = dict(
                _fields(axis, 'version', 'mode', 'display_duration_ms', 'recorded_duration_ms',
                        'threshold_ms', 'compact_idle_ms'),
                segments=[_fields(seg, 'kind', 'recorded_start_ms', 'recorded_end_ms',
                                  'display_start_ms', 'display_end_ms') for seg in axis.get('segments', [])])
        relationships = story.get('artex_relationships', {}).get('items', [])
        if relationships:
            self.summary['artex_relationship_count'] = len(relationships)
            selected = relationships[:PAGE_SIZE]
            self.summary['artex_relationships'] = [_fields(item, 'id', 'kind', 'label',
                'source_label', 'target_label', 'source_event_id', 'target_event_id',
                'display_source_event_id', 'display_target_event_id', 'display_anchor_basis',
                'evidence_event_ids', 'basis', 'provenance', 'limitations') for item in selected]
            ids = {item['id'] for item in selected}
            self.summary['artex_edges'] = []
            for edge in story.get('edges', []):
                if edge.get('kind') != 'artex_relationship' or edge.get('relationship_id') not in ids:
                    continue
                item = _fields(edge, 'relationship_id', 'relationship_kind', 'source_activity_id',
                               'target_activity_id', 'source_event_id', 'target_event_id', 'kind')
                for endpoint in ('source', 'target'):
                    stamp = edge.get(endpoint + '_ms')
                    if stamp is not None:
                        item[endpoint + '_ms'] = stamp + self.story_shift_ms
                self.summary['artex_edges'].append(item)

    def _marker(self, eid):
        index = self.index_by_id[eid]
        return {'id': eid, 'elapsed_ms': self.elapsed[eid], 'page': index // PAGE_SIZE + 1,
                'event_index': index + 1}

    def _milestones(self, explanations):
        suggestions = []
        for annotation in explanations.get('annotations', []):
            eid = self.messages_by_id[annotation['message_id']]['event_ids'][0]
            suggestions.extend(_suggested_markers(annotation, self._marker(eid)))
        return sorted(self.reported_milestones + suggestions,
                      key=lambda marker: self.index_by_id[marker['event_id']])

    def _page_range(self, page):
        start, end = (page - 1) * PAGE_SIZE, page * PAGE_SIZE
        known = self.known_offsets[start:end]
        return {'page': page, 'start_ms': known[0] if known else None,
                'end_ms': known[-1] if known else None}

    def locate(self, *, event_id=None, elapsed_ms=None):
        if event_id is not None:
            index = self.index_by_id.get(event_id)
            if index is None:
                raise LookupError('Event is unavailable in this recording')
        else:
            if not isfinite(elapsed_ms) or elapsed_ms < 0:
                raise ValueError('Invalid recorded elapsed time')
            if not self.known_offsets:
                raise LookupError('This recording has no timed events')
            # An exact tie selects the earliest event at that time. A position
            # between observations resolves to the latest preceding observation.
            index = bisect_left(self.known_offsets, elapsed_ms)
            if index == len(self.known_offsets) or self.known_offsets[index] != elapsed_ms:
                index = max(0, index - 1)
        return index // PAGE_SIZE + 1, self.events[index]['id']

    def view(self, package, page=1, target=None):
        packet = self._project_page(package, page)
        annotations = package['payload'].get('explanations') or {}
        _attach_annotations(packet['payload'], annotations)
        packet['paging']['summary'] = dict(self.summary, milestones=self._milestones(annotations))
        if target is not None:
            packet['paging']['target_event_id'] = target
        return packet

    def _project_page(self, package, page):
        if not 1 <= page <= self.total_pages:
            raise LookupError('Page is unavailable in this recording')
        payload = package['payload']
        start = (page - 1) * PAGE_SIZE
        events = self.events[start:start + PAGE_SIZE]
        elapsed = {event['id']: self.elapsed[event['id']] for event in events}
        # Original events retain their sequence, exact data and cross-page links.
        result = {'bundle': {'manifest': self.manifest, 'events': events}}
        if page == 1 and payload.get('notification_sound'):
            result['notification_sound'] = payload['notification_sound']
        if isinstance(payload.get('native_source_receipt'), dict):
            result['native_source_receipt'] = _fields(payload['native_source_receipt'],
                                                      'version', 'event_count', 'events_bytes')
        result['evidence_text'] = {eid: payload['evidence_text'][eid] for eid in elapsed
                                   if eid in payload.get('evidence_text', {})}
        story, logical = self._story(events)
        logical['activity_groups'] = self.groups_by_page.get(page, [])
        flow = self._flow(payload['flow'], events)
        flow['logical_storyline'] = logical
        result.update(flow=flow, storyline=story)
        paging = dict(self._page_range(page), recording_id=self.recording_id, page_size=PAGE_SIZE,
                      total_events=len(self.events), total_pages=self.total_pages,
                      start_index=start + 1, end_index=start + len(events), event_elapsed_ms=elapsed)
        return dict(_fields(package, 'format', 'version'), attachments=[], payload=result, paging=paging)

    def _story(self, events):
        activities, activity_lanes, used, lane_sessions, annotations = [], {}, set(), {}, []
        associations = {}
        for event in events:
            eid = event['id']
            activity = self.activities.get(eid)
            if activity is None:
                continue
            aid = activity['id']
            lane = self.local_activity_lanes.get(aid)
            known_time = self.elapsed[eid]
            if aid in self.complete_activities:
                if aid in used:
                    continue
                used.add(aid)
                row = _fields(activity, 'id', 'event_ids', 'label', 'category', 'kind',
                              'lane_id', 'start_ms', 'end_ms', 'timing')
                for key in ('start_ms', 'end_ms'):
                    if row.get(key) is not None:
                        row[key] += self.story_shift_ms
            else:
                # A page edge must not expose an off-page endpoint or imply that
                # the one retained observation establishes an interval.
                row = {'id': 'page-observation:' + eid, 'event_ids': [eid],
                       'label': event.get('tool') or event['kind'], 'kind': event['kind'],
                       'category': activity['category'], 'lane_id': activity['lane_id'],
                       'start_ms': known_time, 'end_ms': known_time,
                       'timing': 'incomplete' if known_time is not None else 'unknown'}
            activities.append(row)
            if aid in self.complete_activities and aid in self.activity_entities:
                association = self.activity_entities[aid]
                associations[aid] = _fields(association, 'entity_id', 'owner_entity_id', 'target_entity_id',
                                            'source_lane_id', 'target_basis')
                if association.get('target_ms') is not None:
                    associations[aid]['target_ms'] = association['target_ms'] + self.story_shift_ms
            if aid in self.annotation_by_activity:
                annotation = _fields(self.annotation_by_activity[aid], 'entity_id', 'kind', 'label')
                annotations.append(dict(annotation, activity_id=row['id'], event_ids=row['event_ids']))
            if lane:
                activity_lanes[row['id']] = lane
                session = self.sessions_by_activity.get(aid)
                if session is not None:
                    lane_sessions.setdefault(lane, {}).setdefault(session, []).append(row['id'])
        used_lanes = set(activity_lanes.values())
        lanes = []
        for lane_id in self.lanes.keys() & used_lanes:
            original = self.lanes[lane_id]
            row = _fields(original, 'id', 'label', 'kind', 'accent', 'avatar_kind')
            row['worker_sessions'] = lane_sessions.get(lane_id, {})
            lanes.append(row)
        lanes.sort(key=lambda lane: lane['id'])
        story = {'activities': activities, 'duration_ms': self.summary['duration_ms'],
                 'origin_timestamp': self.summary['origin_timestamp']}
        return story, {'lanes': lanes, 'activity_lanes': activity_lanes, 'annotations': annotations,
                       'activity_entities': associations}

    def _flow(self, source, events):
        messages, actors, entities = [], {}, {}
        for event in events:
            eid = event['id']
            original = self.messages.get(eid)
            if original is None:
                continue
            message = _fields(original, 'id', 'actor_id', 'event_ids', 'title', 'text', 'compact_text',
                              'kind', 'timestamp', 'timing_basis', 'description', 'semantic_tags',
                              'milestones', 'activity_id', 'compact_hidden', 'bookkeeping', 'action_label',
                              'entity_id', 'owner_entity_id', 'model_entity_id', 'target_entity_id',
                              'call_id', 'parent_id', 'execution_status', 'parameters_text')
            message['recorded_offset_ms'] = self.elapsed[eid]
            messages.append(message)
            for field in ('entity_id', 'owner_entity_id', 'model_entity_id', 'target_entity_id'):
                entity_id = message.get(field)
                if entity_id in self.entities:
                    entities[entity_id] = self.entities[entity_id]
            aid = message['actor_id']
            if aid not in actors:
                actors[aid] = _fields(self.actors[aid], 'id', 'name', 'display_name', 'display_role',
                                      'avatar_kind', 'accent', 'source_session_id', 'role', 'provider',
                                      'model', 'participant_identity', 'associated_worker_name',
                                      'associated_coordinator_name', 'display_model_basis')
        return dict(_fields(source, 'version', 'title'), messages=messages, actors=list(actors.values()),
                    entities=list(entities.values()),
                    duration_ms=self.summary['duration_ms'], origin_timestamp=self.summary['origin_timestamp'])


def _encode(value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_BYTES:
        raise ValueError('viewer index entry exceeds size limit')
    compressed = zlib.compress(raw, level=3)
    return len(raw), sha256(compressed).digest(), compressed


def _decode_bytes(row):
    if row is None:
        raise ValueError('viewer index entry is unavailable')
    size, digest, compressed = row
    if (type(size) is not int or not 0 < size <= MAX_BYTES or not isinstance(compressed, bytes)
            or sha256(compressed).digest() != digest):
        raise ValueError('viewer index entry failed integrity checks')
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(compressed, size + 1)
    except zlib.error as exc:
        raise ValueError('viewer index entry contains invalid compressed data') from exc
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        raise ValueError('viewer index entry size does not match its contents')
    return raw


def _decode(row):
    return json.loads(_decode_bytes(row))


def _encode_wire(packet):
    # Keep the legacy page row a complete JSON object, with paging last. The
    # large prefix is encoded once; compression does not require a joined copy.
    paging = dict(packet['paging'])
    paging.pop('summary', None)
    prefix = json.dumps({key: value for key, value in packet.items() if key != 'paging'},
                        ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    header = json.dumps(paging, ensure_ascii=False, allow_nan=False,
                        separators=(',', ':')).encode('utf-8')
    boundary = len(prefix) - 1
    size = boundary + len(b',"paging":') + len(header) + 1
    if size > MAX_BYTES:
        raise ValueError('viewer index entry exceeds size limit')
    compressor = zlib.compressobj(level=3)
    compressed = b''.join((compressor.compress(memoryview(prefix)[:-1]),
                           compressor.compress(b',"paging":'),
                           compressor.compress(header), compressor.compress(b'}'), compressor.flush()))
    digest = sha256(compressed).digest()
    return (size, digest, compressed), {'boundary': boundary, 'page_digest': digest.hex()}


class DiskPagedRecording:
    """Private, immutable viewer projection derived from an accepted package."""

    def __init__(self, path):
        self.path = Path(path).absolute()
        with self._read() as database:
            row = database.execute(f'SELECT {_INDEX_ENTRY} FROM overview LIMIT 1').fetchone()
        overview = _decode(row)
        self.recording_id = overview['recording_id']
        self.total_pages = overview['total_pages']
        self.summary = overview['summary']
        self._reported_milestones = overview['reported_milestones']

    @contextmanager
    def _read(self):
        # Each request has its own connection, also when concurrent requests
        # retain a reader from the previously activated recording.
        try:
            with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro&immutable=1', uri=True)) as database:
                database.execute('PRAGMA trusted_schema=OFF')
                yield database
        except sqlite3.DatabaseError as exc:
            raise ValueError('viewer index is unavailable or corrupt') from exc

    @classmethod
    def create_in(cls, directory, package, recording_id):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix='.viewer-index-', dir=directory)
        try:
            reader = cls.create(Path(temporary.name) / 'pages.sqlite3', package, recording_id)
        except BaseException:
            temporary.cleanup()
            raise
        finalize(reader, temporary.cleanup)
        return reader

    @classmethod
    def create(cls, path, package, recording_id, *, projection=None):
        index = projection.index if projection is not None else PagedRecording(package['payload'], recording_id)
        path = Path(path)
        # Publish only a committed database, without overwriting an active
        # reader's index. The staging directory is on the same filesystem.
        with tempfile.TemporaryDirectory(prefix='.viewer-index-write-', dir=path.parent) as temporary:
            staged = Path(temporary) / 'pages.sqlite3'
            staged.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(staged)) as database, database:
                database.executescript("""
                    CREATE TABLE overview (size INTEGER NOT NULL, digest BLOB NOT NULL, data BLOB NOT NULL);
                    CREATE TABLE page (
                        number INTEGER PRIMARY KEY,
                        size INTEGER NOT NULL,
                        digest BLOB NOT NULL,
                        data BLOB NOT NULL
                    );
                    CREATE TABLE event (
                        event_index INTEGER PRIMARY KEY,
                        event_id TEXT NOT NULL UNIQUE,
                        elapsed_ms REAL,
                        message_id TEXT UNIQUE
                    );
                    CREATE INDEX timed_event ON event (elapsed_ms, event_index)
                        WHERE elapsed_ms IS NOT NULL;
                """)
                overview = {
                    'recording_id': recording_id,
                    'total_pages': index.total_pages,
                    'summary': index.summary,
                    'reported_milestones': index.reported_milestones,
                }
                database.execute('INSERT INTO overview VALUES (?, ?, ?)', _encode(overview))
                database.executemany('INSERT INTO event VALUES (?, ?, ?, ?)', (
                    (position, event['id'], index.elapsed[event['id']],
                     index.messages.get(event['id'], {}).get('id'))
                    for position, event in enumerate(index.events, 1)
                ))
                wire = projection is not None and getattr(projection, 'indexed', False)
                if wire:
                    database.execute('CREATE TABLE page_wire (number INTEGER PRIMARY KEY, '
                                     'size INTEGER NOT NULL, digest BLOB NOT NULL, data BLOB NOT NULL)')
                for page in range(1, index.total_pages + 1):
                    packet = (projection.view(None, page) if projection is not None
                              else index._project_page(package, page))
                    if wire:
                        encoded, metadata = _encode_wire(packet)
                        database.execute('INSERT INTO page_wire VALUES (?, ?, ?, ?)',
                                         (page, *_encode(metadata)))
                    else:
                        encoded = _encode(packet)
                    database.execute('INSERT INTO page VALUES (?, ?, ?, ?)', (page, *encoded))
            reader = cls(staged)
            os.link(staged, path)
            reader.path = path.absolute()
        return reader

    def read_bundle(self, manifest):
        """Reconstruct the normalized bundle for explicit whole-recording use."""
        events = []
        with self._read() as database:
            for row in database.execute(f'SELECT {_INDEX_ENTRY} FROM page ORDER BY number'):
                events.extend(_decode(row)['payload']['bundle']['events'])
        events.sort(key=lambda event: event['sequence'])
        if len(events) != self.summary['counts']['events']:
            raise ValueError('viewer index event count does not match its contents')
        return {'manifest': manifest, 'events': events}

    def locate(self, *, event_id=None, elapsed_ms=None):
        with self._read() as database:
            if event_id is not None:
                row = database.execute(
                    'SELECT event_index, event_id FROM event WHERE event_id = ?', (event_id,)
                ).fetchone()
                if row is None:
                    raise LookupError('Event is unavailable in this recording')
            else:
                if not isfinite(elapsed_ms) or elapsed_ms < 0:
                    raise ValueError('Invalid recorded elapsed time')
                row = database.execute("""
                    SELECT event_index, event_id, elapsed_ms FROM event
                    WHERE elapsed_ms >= ? ORDER BY elapsed_ms, event_index LIMIT 1
                """, (elapsed_ms,)).fetchone()
                if row is not None and row[2] != elapsed_ms and row[0] > 1:
                    row = database.execute('SELECT event_index, event_id FROM event WHERE event_index = ?',
                                           (row[0] - 1,)).fetchone()
                elif row is None:
                    row = database.execute("""
                        SELECT event_index, event_id FROM event WHERE elapsed_ms IS NOT NULL
                        ORDER BY elapsed_ms DESC, event_index DESC LIMIT 1
                    """).fetchone()
                if row is None:
                    raise LookupError('This recording has no timed events')
        return (row[0] - 1) // PAGE_SIZE + 1, row[1]

    def _milestones(self, database, annotations):
        suggested = [item for item in annotations.get('annotations', []) if item.get('milestones')]
        markers = {}
        for offset in range(0, len(suggested), 500):
            ids = [item['message_id'] for item in suggested[offset:offset + 500]]
            placeholders = ','.join('?' for _ in ids)
            for position, eid, elapsed, message_id in database.execute(
                    'SELECT event_index, event_id, elapsed_ms, message_id FROM event '
                    f'WHERE message_id IN ({placeholders})', ids):
                markers[message_id] = {'id': eid, 'event_index': position, 'elapsed_ms': elapsed,
                                       'page': (position - 1) // PAGE_SIZE + 1}
        result = list(self._reported_milestones)
        for item in suggested:
            result.extend(_suggested_markers(item, markers[item['message_id']]))
        return sorted(result, key=lambda marker: marker['event_index'])

    def view(self, package, page=1, target=None):
        annotations = package['payload'].get('explanations') or {}
        with self._read() as database:
            row = database.execute(f'SELECT {_INDEX_ENTRY} FROM page WHERE number = ?', (page,)).fetchone()
            if row is None:
                raise LookupError('Page is unavailable in this recording')
            milestones = self._milestones(database, annotations)
        packet = _decode(row)
        _attach_annotations(packet['payload'], annotations)
        packet['paging']['summary'] = dict(self.summary, milestones=milestones)
        if target is not None:
            packet['paging']['target_event_id'] = target
        return packet

    def wire_page(self, recording_id, page=1, target=None):
        """Return an annotation-free wire packet without decoding its payload."""
        if (not isinstance(recording_id, str) or not recording_id
                or (target is not None and not isinstance(target, str)) or type(page) is not int):
            raise ValueError('Invalid wire page metadata')
        if not 1 <= page <= self.total_pages:
            raise LookupError('Page is unavailable in this recording')
        with self._read() as database:
            if database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_wire'").fetchone() is None:
                return None
            metadata_row = database.execute(
                f'SELECT {_INDEX_ENTRY} FROM page_wire WHERE number = ? AND size BETWEEN 1 AND 512 AND length(data) <= 1024', (page,)).fetchone()
            row = database.execute(f'SELECT {_INDEX_ENTRY} FROM page WHERE number = ?', (page,)).fetchone()
        if metadata_row is None:
            raise ValueError('viewer wire metadata is unavailable or corrupt')
        metadata = _decode(metadata_row)
        if (not isinstance(metadata, dict) or set(metadata) != {'boundary', 'page_digest'}
                or type(metadata['boundary']) is not int
                or row is None or not isinstance(row[1], bytes)
                or metadata['page_digest'] != row[1].hex()):
            raise ValueError('viewer wire metadata failed integrity checks')
        raw = _decode_bytes(row)
        boundary = metadata['boundary']
        marker = b',"paging":'
        if (not 0 < boundary < len(raw) or not raw.startswith(b'{') or not raw.endswith(b'}')
                or not raw.startswith(marker, boundary)):
            raise ValueError('viewer wire boundary is invalid')
        paging = json.loads(raw[boundary + len(marker):-1])
        if (not isinstance(paging, dict) or paging.get('page') != page or paging.get('recording_id') != self.recording_id
                or paging.get('page_size') != PAGE_SIZE
                or paging.get('total_pages') != self.total_pages
                or paging.get('total_events') != self.summary['counts']['events']
                or paging.get('start_index') != (page - 1) * PAGE_SIZE + 1
                or paging.get('end_index') != min(page * PAGE_SIZE, self.summary['counts']['events'])
                or not isinstance(paging.get('event_elapsed_ms'), dict) or 'summary' in paging
                or 'target_event_id' in paging):
            raise ValueError('viewer wire paging metadata is invalid')
        paging = dict(paging, recording_id=recording_id,
                      summary=dict(self.summary, milestones=sorted(
                          self._reported_milestones, key=lambda marker: marker['event_index'])))
        if target is not None:
            paging['target_event_id'] = target
        header = json.dumps(paging, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        return b''.join((memoryview(raw)[:boundary], b',"paging":', header, b'}'))
