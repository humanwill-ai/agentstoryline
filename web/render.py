"""Render recordings without fetching remote assets or executing recorded content."""
import json
import base64
import io
import wave
from pathlib import Path

from web.storyline import build_storyline
from web.branding import embed_brand_assets
from web.theme import apply_default_flow_theme


# The same evidence appears in normalized events, exact-text dumps and
# conversation context. Switch before serializing those repeated copies.
NATIVE_INLINE_BYTES = 8 * 1024 * 1024
_PREVIEW_CHARS = 384
_PREVIEW_MEMBERS = 20
_PRIORITY_FIELDS = {
    'id', 'type', 'kind', 'name', 'title', 'label', 'role', 'text', 'description',
    'source_kind', 'source_table', 'source_id', 'source_path', 'source_line', 'goal',
    'timestamp_basis', 'recording_metadata', 'source_record', 'source_session',
    'model_identity', 'model', 'agent', 'worker', 'task_id', 'exploration_id',
    'node_id', 'session_id', 'request', 'response', 'arguments', 'result',
    'block', 'content', 'summary', 'message', 'outcome', 'correlation_basis',
    'execution_status', 'started_at', 'ended_at', 'main_seg',
}


# These fields feed participant identity, grouping and recorded relationships.
# Their values must remain exact even if another field consumed the preview budget.
_IDENTITY_FIELDS = {
    'id', 'source_id', 'source_kind', 'source_table', 'source_path', 'source_line',
    'kind', 'type', 'role', 'task_id', 'session_id', 'sessionId', 'run_id', 'run_key',
    'agent_id', 'agent', 'worker', 'exploration_id', 'node_id', 'main_seg',
    'call_id', 'tool_use_id', 'model_call_id', 'model', 'provider', 'request_id',
    'timestamp_basis', 'status', 'outcome', 'execution_status',
    'from_node_id', 'to_node_id', 'source_node_id', 'target_node_id',
    'predecessor_id', 'successor_id', 'parent_id', 'finding_id', 'traffic_id',
    'evidence_id', 'goal_id', 'finding_node_id', 'snapshot_id', 'src_id', 'dst_id', 'rel',
    'seq', 'is_error', 'method', 'url', 'recording_enabled', 'started_at', 'ended_at', 'observed_at',
}
_IDENTITY_CONTAINERS = {
    'source_record', 'source_session', 'recording_metadata', 'model_identity',
    'attrs', 'traceforge', 'arguments', 'result',
}


def _retain_identities(original, preview, depth=0):
    for key, value in original.items():
        if key in _IDENTITY_FIELDS and type(value) in (str, int, float, bool, type(None)):
            if isinstance(value, str) and len(value) > 4096:
                # Extremely large identity fields stay in exact local evidence.
                # A truncated substring would create a different identity.
                preview.pop(key, None)
            else:
                preview[key] = value
        elif depth < 2 and key in _IDENTITY_CONTAINERS and isinstance(value, dict):
            nested = preview.get(key)
            if not isinstance(nested, dict):
                nested = {}
            _retain_identities(value, nested, depth + 1)
            if nested:
                preview[key] = nested


def _preview(value, budget, depth=0):
    """Keep bounded presentation fields while avoiding full-object serialization."""
    if budget[0] <= 0 or depth > 8:
        return None
    budget[0] -= 16
    if isinstance(value, str):
        size = max(0, min(_PREVIEW_CHARS, budget[0]))
        budget[0] -= min(size, len(value))
        return value if len(value) <= size else value[:size] + '… [source preview]'
    if isinstance(value, dict):
        result = {}
        keys = sorted(value, key=lambda key: key not in _PRIORITY_FIELDS)
        for key in keys[:_PREVIEW_MEMBERS]:
            if budget[0] <= 0:
                break
            if len(key) <= _PREVIEW_CHARS:
                budget[0] -= len(key)
                result[key] = _preview(value[key], budget, depth + 1)
        return result
    if isinstance(value, list):
        result = []
        for child in value[:_PREVIEW_MEMBERS]:
            if budget[0] <= 0:
                break
            result.append(_preview(child, budget, depth + 1))
        return result
    return value


def compact_event_data(data):
    preview = _preview(data, [1536])
    _retain_identities(data, preview)
    return data if preview == data else preview


def compact_native_manifest(bundle, evidence, model_signatures):
    """Bind native receipts and model matching metadata to a presentation view."""
    from adapters.registry import source_identity
    from analysis.telemetry import compact_match_evidence

    manifest = dict(bundle['manifest'])
    manifest['extensions'] = dict(manifest.get('extensions', {}), native_source_evidence=evidence)
    if source_identity(bundle)['adapter_id'] in ('artex', 'orcareplay'):
        if model_signatures is None:
            matching = compact_match_evidence(bundle)
        else:
            # Native model rows can arrive out of chronology. Portable v1 emits
            # these signatures in final event order, also in its manifest text.
            matching = {'version': 1, 'events': {event['id']: model_signatures[event['id']]
                        for event in bundle['events'] if event['id'] in model_signatures}}
        manifest['extensions']['telemetry_match_evidence'] = matching
    completeness = manifest['completeness']
    manifest['completeness'] = {
        **completeness,
        'status': 'partial',
        'gaps': [*completeness['gaps'],
                 'This compact view contains source previews. Exact event records and originals are retained locally by native import.'],
    }
    return manifest


def compact_native_bundle(bundle, evidence, *, model_signatures=None, compacted_model_ids=None):
    """Make a presentation bundle without discarding any event identities."""
    manifest = compact_native_manifest(bundle, evidence, model_signatures)
    events = []
    if compacted_model_ids is None:
        compacted_model_ids = model_signatures or ()
    for event in bundle['events']:
        data = event.get('data')
        if data is None or event['id'] in compacted_model_ids:
            events.append(event)
            continue
        # Preserve whole small events so their source fields and descriptions
        # remain available offline. Large records use bounded previews.
        preview = compact_event_data(data)
        if preview is data:
            events.append(event)
        else:
            events.append(dict(event, data=preview))
    return {'manifest': manifest, 'events': events}


def build_payload(bundle, narrative, *, replay_plan=None, view="flow", notification_sound=None):
    if view not in ("flow", "evidence"):
        raise ValueError("view must be flow or evidence")
    sound_uri = None
    if notification_sound is not None:
        sound_path = Path(notification_sound)
        # Embed a bounded local PCM WAV, never an executable or fetched asset.
        with sound_path.open("rb") as sound_file:
            raw_sound = sound_file.read(2 * 1024 * 1024 + 1)
        if len(raw_sound) > 2 * 1024 * 1024:
            raise ValueError("notification sound must be a WAV smaller than 2 MiB")
        try:
            with wave.open(io.BytesIO(raw_sound), "rb") as audio:
                if audio.getnframes() / audio.getframerate() > 5:
                    raise ValueError("notification sound must be at most 5 seconds")
                if not audio.getnframes():
                    raise ValueError("notification sound must contain audio")
        except (wave.Error, EOFError) as exc:
            raise ValueError("notification sound must be a valid PCM WAV") from exc
        sound_uri = "data:audio/wav;base64," + base64.b64encode(raw_sound).decode("ascii")
    storyline = build_storyline(bundle, narrative)
    replay_view = None
    if replay_plan is not None:
        from web.replay_view import build_replay_view
        replay_view = build_replay_view(bundle, replay_plan, storyline)
        storyline["edges"].extend(replay_view["edges"])
    # Browser JSON numbers cannot represent every JSON integer exactly. Keep
    # separately serialized text for evidence display; JS only indexes events.
    payload = {"bundle": bundle, "narrative": narrative,
               "storyline": storyline, "replay": replay_view,
               "replay_steps_text": {step["id"]: json.dumps(step, indent=2, ensure_ascii=False)
                                     for step in (replay_plan or {}).get("steps", [])},
               "manifest_text": json.dumps(bundle.get("manifest", {}), indent=2, ensure_ascii=False)}
    source_evidence = bundle.get('manifest', {}).get('extensions', {}).get('native_source_evidence')
    if not source_evidence:
        payload['evidence_text'] = {
            event['id']: {'event': json.dumps(event, indent=2, ensure_ascii=False),
                          'data': json.dumps(event.get('data', {}), indent=2, ensure_ascii=False),
                          'sequence': str(event['sequence'])}
            for event in bundle.get('events', [])
        }
    if view == "flow":
        from web.flow import build_flow
        from web.pacing import build_smart_pacing
        from web.time_axis import build_story_axis
        payload["flow"] = build_flow(bundle, narrative, storyline)
        payload["flow"]["story_axis"] = build_story_axis(storyline, payload["flow"])
        payload["flow"]["pacing"] = build_smart_pacing(payload["flow"])
        payload["notification_sound"] = sound_uri
    return payload


def render_timeline(bundle, narrative, destination, *, replay_plan=None, view="flow", notification_sound=None, recording_output=None, replay_scripts=()):
    payload = build_payload(bundle, narrative, replay_plan=replay_plan, view=view, notification_sound=notification_sound)
    return render_payload(payload, destination, view=view, recording_output=recording_output, replay_scripts=replay_scripts)


def render_payload(payload, destination, *, view="flow", recording_output=None, replay_scripts=(), attachments=()):
    """Render a prepared display payload without rebuilding its preserved evidence."""
    if view not in ("flow", "evidence"):
        raise ValueError("view must be flow or evidence")
    if view == "flow" and isinstance(payload.get('flow'), dict):
        from web.time_axis import update_activity_window
        payload = dict(payload, flow=dict(payload['flow']))
        update_activity_window(payload['bundle'], payload['flow'])
    if 'telemetry' in payload:
        from web.telemetry import build_telemetry_views
        payload = build_telemetry_views(payload)
    path = Path(destination)
    outputs = [path] + ([Path(recording_output)] if recording_output is not None else [])
    if len({output.resolve() for output in outputs}) != len(outputs):
        raise ValueError("HTML and portable recording destinations must be different")
    for output in outputs:
        if output.exists() or output.is_symlink():
            raise FileExistsError(f"output already exists: {output}")
    if recording_output is not None:
        if view != "flow":
            raise ValueError("portable recordings require --view flow")
        from web.recording import write_recording
        write_recording(payload, recording_output, replay_scripts=replay_scripts, attachments=attachments)
    elif replay_scripts or attachments:
        raise ValueError("--replay-script requires --recording-output")
    path = Path(destination)
    data = json.dumps(payload, ensure_ascii=False)
    for char, replacement in [("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")]:
        data = data.replace(char, replacement)
    assets = Path(__file__).parent
    template_name = "flow" if view == "flow" else "timeline"
    asset_name = "flow" if view == "flow" else "storyline"
    template = (assets / (template_name + ".html")).read_text(encoding="utf-8")
    if view == "flow":
        template = apply_default_flow_theme(template)
    # Bundle trusted local assets before inserting untrusted evidence. Content
    # containing a placeholder must never trigger a second replacement pass.
    template = embed_brand_assets(template)
    template = template.replace("__TRACE_CSS__", (assets / (asset_name + ".css")).read_text(encoding="utf-8"))
    template = template.replace("__TRACE_JS__", (assets / (asset_name + ".js")).read_text(encoding="utf-8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(template.replace("__TRACE_DATA__", data))
    return path
