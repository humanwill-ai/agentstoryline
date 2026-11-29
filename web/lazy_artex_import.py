"""Experimental native viewer import for large Artex streamed model tables."""
import hashlib
import json
from pathlib import Path
import tempfile
import uuid

from adapters.artex.lazy_source import finalize_artex_member_range, import_artex_lazy_for_viewer
from analysis.explanations import recording_fingerprint
from analysis.telemetry import _event_signature
from web.artifacts import EVENT_STORAGE_FILE, EVENT_STORAGE_INDEX, write_binding
from web.lazy_native import build_native_projection
from web.render import NATIVE_INLINE_BYTES, compact_event_data, compact_native_bundle
from web.paged_recording import PAGE_SIZE
from core.bundle import validate_bundle
from web.recording import _validate_native_tree
from analysis.explanation_workflow import validate_portable_package


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')


class _LogicalEvidence:
    """Reproduce the old receipt in final event order without retaining decoded LLM rows.

    Only temporary bytes for unfinished hashes go into the scratch file. Indexed
    detail reads recover the model data independently from the original NDJSON.
    """
    def __init__(self, scratch):
        self.scratch = scratch
        self.rows = {}
        self.parts = {}
        self.signatures = {}

    def _store(self, data):
        offset = self.scratch.tell()
        self.scratch.write(data)
        return offset, len(data)

    def _store_json(self, value):
        # iterencode avoids retaining the complete Unicode document alongside
        # its UTF-8 copy. Bound byte encoding even for a very large string.
        offset = self.scratch.tell()
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
        for chunk in encoder.iterencode(value):
            for start in range(0, len(chunk), 64 * 1024):
                self.scratch.write(chunk[start:start + 64 * 1024].encode('utf-8'))
        return offset, self.scratch.tell() - offset

    def on_model(self, event, row_ref):
        self.record_model(event, row_ref)
        return compact_event_data(event['data'])

    def record_model(self, event, row_ref):
        data = event['data']
        key = row_ref[0]
        if key not in self.rows:
            row = data['source_record']
            self.rows[key] = (self._store(_encoded(row)) if row_ref[1] <= 256 * 1024
                              else self._store_json(row))
        light = _encoded(dict(data, source_record=None))
        before, after = light.split(b'"source_record": null', 1)
        self.parts[event['id']] = (self._store(before + b'"source_record": '),
                                   self.rows[key], self._store(after), row_ref)
        self.signatures[event['id']] = _event_signature(event)

    def finish(self, staging, bundle):
        directory = staging / 'bundle'
        logical, physical = {}, {}
        stream_hash = hashlib.sha256()
        logical_offset = 0
        with (directory / EVENT_STORAGE_FILE).open('xb') as output:
            for event in bundle['events']:
                event_id = event['id']
                part = self.parts.get(event_id)
                raw = _encoded(dict(event, data=None) if part else event) + b'\n'
                at = output.tell()
                output.write(raw)
                if part:
                    head, tail = raw.split(b'"data": null', 1)
                    segments = self._segments(head + b'"data": ', part[:3], tail)
                    physical[event_id] = [at, len(raw), 'artex-llm-row-v1', *part[3]]
                else:
                    segments = (raw,)
                    physical[event_id] = [at, len(raw)]
                line_hash = hashlib.sha256()
                size = 0
                for block in segments:
                    stream_hash.update(block)
                    line_hash.update(block)
                    size += len(block)
                logical[event_id] = [logical_offset, size, line_hash.hexdigest()]
                logical_offset += size
        compact = dict(separators=(',', ':'))
        (directory / EVENT_STORAGE_INDEX).write_text(json.dumps(physical, **compact), encoding='utf-8')
        raw_index = json.dumps(logical, **compact).encode('utf-8')
        (staging / 'event-index.json').write_bytes(raw_index)
        return {'events_bytes': logical_offset, 'events_sha256': stream_hash.hexdigest(),
                'event_index_sha256': hashlib.sha256(raw_index).hexdigest()}

    def _segments(self, head, locations, tail):
        yield head
        for offset, remaining in locations:
            self.scratch.seek(offset)
            while remaining:
                block = self.scratch.read(min(remaining, 256 * 1024))
                if not block:
                    raise ValueError('Incomplete local verification data')
                remaining -= len(block)
                yield block
        yield tail


def prepare_lazy_artex(staging, native, source_receipt, progress):
    from web.viewer_import import PreparedNative, _hash_file
    directory = staging / 'bundle'
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        attempt = Path(tmp)
        with tempfile.TemporaryFile(dir=attempt) as scratch:
            evidence = _LogicalEvidence(scratch)
            bundle = import_artex_lazy_for_viewer(native, attempt / 'bundle', evidence.on_model)
            if bundle is None or len(bundle['events']) <= PAGE_SIZE:
                return None
            validate_bundle(bundle, artifact_root=attempt / 'bundle')
            event_receipt = evidence.finish(attempt, bundle)
            if event_receipt['events_bytes'] <= NATIVE_INLINE_BYTES:
                return None
        (attempt / 'bundle').rename(directory)
        (attempt / 'event-index.json').rename(staging / 'event-index.json')
    receipt = {'version': 1, 'event_count': len(bundle['events']), **event_receipt,
               'manifest_sha256': _hash_file(directory / 'manifest.json'), 'source_file': source_receipt}
    if progress:
        progress('building')
    compact = compact_native_bundle(bundle, {**receipt, 'kind': 'compact-native-view'},
                                    model_signatures=evidence.signatures)
    fingerprint = recording_fingerprint(compact)
    reader, _ = build_native_projection(compact, fingerprint)
    if progress:
        progress('validating')
    # The saved source and all structural references must validate before activation.
    # Aggregate portable capacity is checked when a full package is materialized.
    overview = dict(reader.package, payload=dict(reader.package['payload'], narrative={}))
    _validate_native_tree(overview)
    validate_portable_package(overview, local_viewer=True)
    write_binding(staging, compact, fingerprint, receipt=receipt)
    finalize_artex_member_range(directory, source_receipt)
    destination = staging.parent / uuid.uuid4().hex
    staging.rename(destination)
    return PreparedNative(reader.package, fingerprint, destination, True, projection=reader), destination
