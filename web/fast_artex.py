"""Two-stage native Artex opening with deferred exact evidence receipts.

The provisional projection uses the existing global semantic builders. It is
not a verified recording and must not be used for source/evidence operations.
"""
from copy import copy
import hashlib
import fcntl
import errno
import os
import re
import json
from pathlib import Path
import tempfile
import uuid
import shutil
import stat
from weakref import finalize

from adapters.artex.lazy_source import (import_artex_lazy_for_viewer,
    rehydrate_model_data, finalize_artex_member_range)
from analysis.explanations import recording_fingerprint
from core.bundle import validate_bundle
from web.artifacts import write_binding
from web.viewer_import import INDEXED_TAR_BYTES
from web.lazy_artex_import import _LogicalEvidence
from web.lazy_native import build_native_projection
from web.paged_recording import PAGE_SIZE, _manifest_summary
from web.render import NATIVE_INLINE_BYTES, compact_event_data, compact_native_bundle, compact_native_manifest


_PREVIEW_LEASE = '.preview-owner.lock'


def _preview_prefix(receipt):
    digest, size = receipt.get('sha256'), receipt.get('bytes')
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('invalid preview source digest')
    if type(size) is not int or size < 0:
        raise ValueError('invalid preview source length')
    identity = hashlib.sha256(f'{size}:{digest}'.encode()).hexdigest()
    return '.preview-v1-' + identity + '-'


def cleanup_abandoned_previews(root, receipt):
    """Reclaim only this protocol's unlocked, same-source directories."""
    prefix = _preview_prefix(receipt)
    for path in Path(root).iterdir():
        if (not path.name.startswith(prefix)
                or not re.fullmatch('[0-9a-f]{32}', path.name[len(prefix):])
                or path.is_symlink() or not path.is_dir()):
            continue
        try:
            descriptor = os.open(path / _PREVIEW_LEASE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as lease:
                if not stat.S_ISREG(os.fstat(lease.fileno()).st_mode):
                    continue
                try:
                    fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if lease.read(64) != b'agentstoryline-preview-lease-v1\n':
                    continue
                shutil.rmtree(path)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP):
                raise


def _lease_preview(staging, receipt):
    """Acquire ownership before entering the recoverable preview namespace."""
    descriptor = os.open(staging / _PREVIEW_LEASE,
                         os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    lease = os.fdopen(descriptor, 'w+b')
    try:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX)
        lease.write(b'agentstoryline-preview-lease-v1\n')
        lease.flush()
        destination = staging.parent / (_preview_prefix(receipt) + uuid.uuid4().hex)
        staging.rename(destination)
        return destination, lease
    except BaseException:
        lease.close()
        raise


def _discard_preview(path, lease):
    try:
        shutil.rmtree(path, ignore_errors=True)
    finally:
        lease.close()


class PendingArtex:
    """Own the pending local work; finalize once before exposing exact evidence."""

    def __init__(self, staging, bundle, projection, source_receipt, lease):
        self.staging = Path(staging)
        self.bundle = bundle
        self.projection = projection
        self.source_receipt = dict(source_receipt)
        self.lease = lease
        self.cleanup = finalize(self, _discard_preview, self.staging, lease)
        self._final = None
        self.references_digest = self._hash(self.staging / 'pending-model-refs.ndjson')

    @staticmethod
    def _hash(path):
        from web.viewer_import import _open_source
        digest = hashlib.sha256()
        with _open_source(path, INDEXED_TAR_BYTES) as source:
            for chunk in iter(lambda: source.read(256 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()

    def finalize(self):
        from web.viewer_import import PreparedNative, _hash_file
        from web.recording import _validate_native_tree
        from analysis.explanation_workflow import validate_portable_package
        if self._final is not None:
            return self._final
        directory = self.staging / 'bundle'
        if self._hash(self.staging / 'pending-model-refs.ndjson') != self.references_digest:
            raise ValueError('Pending model references changed')
        by_id = {event['id']: event for event in self.bundle['events']}
        if (self._hash(self.staging / 'native-source.tar') != self.source_receipt.get('sha256')
                or (self.staging / 'native-source.tar').stat().st_size != self.source_receipt.get('bytes')):
            raise ValueError('Pending native source changed')
        with tempfile.TemporaryFile(dir=self.staging) as scratch:
            evidence = _LogicalEvidence(scratch)
            with (directory / 'artifacts/artex/database/llm_records.ndjson').open('rb') as source:
                with (self.staging / 'pending-model-refs.ndjson').open() as references:
                    previous_reference = None
                    decoded = None
                    for line in references:
                        event_id, reference = json.loads(line)
                        offset, size, digest = reference
                        if reference != previous_reference:
                            decoded = None
                            source.seek(offset)
                            raw = source.read(size)
                            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                                raise ValueError('Pending model evidence changed')
                            decoded = json.loads(raw)
                            del raw
                            previous_reference = reference
                        stub = by_id[event_id]
                        data = rehydrate_model_data(stub, decoded)
                        evidence.record_model(dict(stub, data=data), reference)
                        del data
                    del decoded
            event_receipt = evidence.finish(self.staging, self.bundle)
        receipt = {'version': 1, 'event_count': len(self.bundle['events']), **event_receipt,
                   'manifest_sha256': _hash_file(directory / 'manifest.json'),
                   'source_file': self.source_receipt}
        if self.source_receipt.get('bytes', 0) > 64 * 1024 * 1024:
            receipt['large_artex_stream'] = True
        final_manifest = compact_native_manifest(self.bundle, {**receipt, 'kind': 'compact-native-view'},
                                                 evidence.signatures)
        compact = dict(self.projection.package['payload']['bundle'], manifest=final_manifest)
        fingerprint = recording_fingerprint(compact)
        # Reuse exact global presentation, replacing only provisional identity
        # and manifest. Model previews/events and all relationships are unchanged.
        reader = copy(self.projection)
        reader.index = copy(self.projection.index)
        reader.package = dict(self.projection.package, payload=dict(self.projection.package['payload']))
        reader.recording_id = fingerprint
        reader.index.recording_id = fingerprint
        reader.index.manifest = _manifest_summary(compact['manifest'])
        reader.package['payload']['bundle'] = compact
        overview = dict(reader.package, payload=dict(reader.package['payload'], narrative={}))
        _validate_native_tree(overview)
        validate_portable_package(overview, local_viewer=True)
        validate_bundle(self.bundle, artifact_root=directory)
        finalize_artex_member_range(directory, self.source_receipt,
                                    max_source_bytes=INDEXED_TAR_BYTES,
                                    max_member_bytes=INDEXED_TAR_BYTES)
        write_binding(self.staging, compact, fingerprint, receipt=receipt)
        (self.staging / 'pending-model-refs.ndjson').unlink()
        destination = self.staging.parent / uuid.uuid4().hex
        self.staging.rename(destination)
        self.cleanup.detach()
        (destination / _PREVIEW_LEASE).unlink()
        self.lease.close()
        self._final = (PreparedNative(reader.package, fingerprint, destination, True,
                                     projection=reader), destination)
        return self._final


def prepare_fast_artex(staging, native, source_receipt, progress=None):
    """Return an explicitly pending native view, or None for unsupported inputs.

    Exact source JSON encoding, logical receipt hashing, and telemetry signatures
    happen only in PendingArtex.finalize. Archive validation and the global
    semantic projection still run before the first page.
    """
    from web.viewer_import import PreparedNative, _manifest_source_kind
    staging = Path(staging)
    references = staging / 'pending-model-refs.ndjson'
    # A large NDJSON file can contain arbitrarily much whitespace. Confirm the
    # original importer would compact the logical events before showing previews.
    minimum_model_bytes = 0
    compacted_ids = set()
    with tempfile.TemporaryDirectory(dir=staging) as temporary:
        attempt = Path(temporary) / 'bundle'
        with references.open('x', encoding='utf-8') as output:
            def on_model(event, reference):
                nonlocal minimum_model_bytes
                compacted_ids.add(event['id'])
                if minimum_model_bytes <= NATIVE_INLINE_BYTES:
                    remaining = [event['data']['source_record']]
                    while remaining and minimum_model_bytes <= NATIVE_INLINE_BYTES:
                        value = remaining.pop()
                        if isinstance(value, str):
                            minimum_model_bytes += len(value)
                        elif isinstance(value, dict):
                            remaining.extend(value.values())
                        elif isinstance(value, list):
                            remaining.extend(value)
                output.write(json.dumps([event['id'], reference], separators=(',', ':')) + '\n')
                return compact_event_data(event['data'])
            bundle = import_artex_lazy_for_viewer(native, attempt, on_model,
                max_archive_bytes=INDEXED_TAR_BYTES, max_stream_bytes=INDEXED_TAR_BYTES,
                manifest_kind=_manifest_source_kind)
        if bundle is None or len(bundle['events']) <= PAGE_SIZE or minimum_model_bytes <= NATIVE_INLINE_BYTES:
            references.unlink()
            return None
        attempt.rename(staging / 'bundle')
    validate_bundle(bundle, artifact_root=staging / 'bundle')
    # The provisional marker expresses retention only: no fake receipt or final
    # recording fingerprint is issued before exact logical evidence is verified.
    compact = compact_native_bundle(bundle, {'kind': 'pending-native-view',
        'event_count': len(bundle['events'])}, model_signatures={}, compacted_model_ids=compacted_ids)
    provisional_id = 'pending-artex-' + uuid.uuid4().hex
    if progress:
        progress('building')
    reader, _ = build_native_projection(compact, provisional_id, indexed=True)
    staging, lease = _lease_preview(staging, source_receipt)
    pending = PendingArtex(staging, bundle, reader, source_receipt, lease)
    prepared = PreparedNative(reader.package, provisional_id, staging, True, projection=reader)
    prepared.pending = pending
    return prepared, staging
