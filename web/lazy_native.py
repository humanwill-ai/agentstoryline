"""Experimental native page projection without portable payload construction.

The global storyline and flow establish relationships across pages. Page packets
and formatted tool parameters are constructed when the viewer requests them.
"""
import json

from analysis.narrative import build_observed_timeline
from adapters.registry import source_identity
from web.flow import build_flow, materialize_message_presentation
from web.paged_recording import PagedRecording
from web.storyline import build_storyline
from web.time_axis import build_story_axis


class NativeProjection:
    """Reuse one exact global semantic projection for lazily requested pages.

    Unlike build_payload this does not serialize manifest/evidence text or build
    the full recording's reading schedule. Native source evidence must already
    be retained externally. Global worker identities, findings, relationships,
    milestone markers and compressed time axis retain the existing definitions.
    Visible message and activity metadata still spans the whole recording.
    Recorded request histories are retained in the bundle for detail access.
    """

    def __init__(self, bundle, narrative, recording_id, *, indexed=False):
        marker = bundle.get('manifest', {}).get('extensions', {}).get('native_source_evidence')
        if not isinstance(marker, dict):
            raise ValueError('Native projection requires externally retained source evidence')
        self.indexed = indexed
        self.adapter_id = source_identity(bundle)['adapter_id']
        story = build_storyline(bundle, narrative)
        flow = build_flow(bundle, narrative, story, page_overview=True, indexed_presentation=indexed)
        flow['story_axis'] = build_story_axis(story, flow)
        payload = {'bundle': bundle, 'storyline': story, 'flow': flow}
        self.package = {'format': 'traceforge-recording', 'version': 1,
                        'attachments': [], 'payload': payload}
        self.index = PagedRecording(payload, recording_id)
        self.recording_id = recording_id
        self.total_pages = self.index.total_pages
        self.summary = self.index.summary
        if indexed:
            # The page index owns the relationship, timing and participant fields
            # it serves. Full analysis later derives its own complete payload.
            flow = {key: flow[key] for key in ('version', 'title', 'messages', 'actors')}
            payload['flow'] = flow
            payload['storyline'] = {key: story[key] for key in ('activities', 'lanes')}
        self.flow = flow

    def view(self, package=None, page=1, target=None):
        # Match DiskPagedRecording's caller-supplied annotations while retaining
        # the server-owned global presentation rather than rebuilding it.
        source = self.package
        if package is not None:
            source = dict(source, payload=dict(source['payload'], explanations=
                          package['payload'].get('explanations') or {}))
        result = self.index.view(source, page, target)
        for message in result['payload']['flow']['messages']:
            if self.indexed:
                event_id = message['event_ids'][0]
                event = self.index.events[self.index.index_by_id[event_id]]
                materialize_message_presentation(event, message, self.adapter_id)
                continue
            original = self.index.messages_by_id[message['id']]
            parameters = original.get('parameters')
            message['parameters_text'] = (json.dumps(parameters, ensure_ascii=False, indent=2)
                                          if parameters is not None else '')
        return result

    def read_bundle(self, manifest):
        return {'manifest': manifest, 'events': sorted(
            self.package['payload']['bundle']['events'], key=lambda event: event['sequence'])}

    def locate(self, *, event_id=None, elapsed_ms=None):
        return self.index.locate(event_id=event_id, elapsed_ms=elapsed_ms)


def build_native_projection(bundle, recording_id, *, indexed=False):
    """Construct the opt-in prototype reader and its global annotation flow."""
    # Indexed pages never display full-analysis chapters. Their native bundle
    # was validated before compaction and is checked again during verification.
    narrative = {} if indexed else build_observed_timeline(bundle)
    reader = NativeProjection(bundle, narrative, recording_id, indexed=indexed)
    return reader, reader.flow
