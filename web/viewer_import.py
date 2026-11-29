"""Bounded, read-only native recording normalization for the local viewer."""
from contextlib import contextmanager
import base64
import binascii
import hashlib
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import uuid

from adapters.artex.importer import import_artex_for_viewer, MAX_FILE_BYTES, _archive, _json
from adapters.codex.importer import import_codex
from adapters.orcareplay import import_orcareplay, looks_like_orcareplay_manifest, read_source_files
from adapters.orcareplay.importer import OrcaReplayImportError
from adapters.otlp import import_otlp, looks_like_otlp_export
from analysis.explanation_workflow import load_portable
from analysis.narrative import build_observed_timeline
from core.indexed_limits import indexed_tar_limit_bytes
from web.recording import MAX_BYTES, PortableCapacityError, write_native_recording
from web.artifacts import write_artex_event_storage, write_binding, write_event_index
from analysis.explanations import recording_fingerprint
from web.render import NATIVE_INLINE_BYTES, build_payload, compact_native_bundle

INDEXED_TAR_BYTES = indexed_tar_limit_bytes()
MAX_UPLOAD_BYTES = MAX_FILE_BYTES
MAX_UPLOAD_BODY = ((MAX_UPLOAD_BYTES + 2) // 3) * 4 + 4096


def _private_root(state_dir):
    root = Path(state_dir).resolve() / 'imports'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink():
        raise ValueError('native import state must not be symlinked')
    return root


@contextmanager
def _open_source(source, limit):
    """Read a bounded regular file while pinning and not following its path."""
    path = Path(source).absolute()
    # macOS exposes /var and /tmp as fixed system aliases into /private. Treat
    # only those known aliases canonically; selected or user-directory symlinks
    # remain rejected below.
    parts = path.parts
    if len(parts) > 1 and parts[0] == '/' and parts[1] in ('var', 'tmp'):
        alias = Path('/') / parts[1]
        expected = Path('/private') / parts[1]
        try:
            if alias.is_symlink() and alias.resolve() == expected:
                path = expected.joinpath(*parts[2:])
        except OSError:
            pass
    for current in (path, *path.parents):
        if current.is_symlink():
            raise ValueError('recording detection does not follow symlinks')
    directory = None
    descriptor = None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        # A scoped workspace grant permits opening the configured cwd directly
        # even when traversal from a system ancestor is denied.
        workspace = Path.cwd().resolve()
        anchor = workspace if path.is_relative_to(workspace) else Path(path.anchor)
        parts = path.relative_to(anchor).parts
        directory = os.open(anchor, flags | getattr(os, 'O_DIRECTORY', 0))
        for part in parts[:-1]:
            child = os.open(part, flags | getattr(os, 'O_DIRECTORY', 0), dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(path.name, flags | getattr(os, 'O_NONBLOCK', 0), dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as handle:
            descriptor = None
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError('recording detection requires a bounded regular file')
            yield handle
    except OSError as exc:
        raise ValueError('cannot inspect recording without following symlinks') from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def _read_for_detection(source, limit=128 * 1024 * 1024):
    with _open_source(source, limit) as handle:
        raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('recording exceeds detection byte limit')
        return raw


def _copy_source(source, destination, limit=MAX_UPLOAD_BYTES):
    """Retain exact selected bytes, with a digest computed during the bounded copy."""
    digest = hashlib.sha256()
    size = 0
    with _open_source(source, limit) as incoming, destination.open('xb') as output:
        while chunk := incoming.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise ValueError('native recording exceeds upload limit')
            digest.update(chunk)
            output.write(chunk)
    return {'bytes': size, 'sha256': digest.hexdigest()}


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _jsonl_kind(raw):
    """Identify the two documented Codex JSONL surfaces without guessing.

    Native rollout records contain ``session_meta``. ``codex exec --json`` is a
    distinct event stream whose dotted event names must not be passed to the
    rollout importer and silently presented as an empty recording.
    """
    seen = set()
    for line in raw.splitlines()[:64]:
        if len(line) > 256 * 1024:
            return 'unknown-jsonl'
        try:
            value = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            return 'unknown-jsonl'
        if not isinstance(value, dict) or not isinstance(value.get('type'), str):
            return 'unknown-jsonl'
        seen.add(value['type'])
        if value['type'] == 'session_meta' and isinstance(value.get('payload'), dict):
            return 'codex-rollout'
    if any(kind in {'thread.started', 'turn.started', 'turn.completed', 'turn.failed', 'error'}
           or kind.startswith('item.') for kind in seen):
        return 'codex-exec-events'
    return 'unknown-jsonl'


def _manifest_source_kind(value):
    """Recognize recorded schema fields, never the selected file's name."""
    artex = (isinstance(value, dict) and type(value.get('format_version')) is int
             and value.get('format_version') in (1, 2, 3)
             and isinstance(value.get('tables'), dict)
             and 'task_id' in value and 'created_at' in value)
    orca = looks_like_orcareplay_manifest(value)
    if artex and orca:
        raise ValueError('ambiguous recording manifest declares multiple source formats')
    return 'artex' if artex else 'orcareplay' if orca else 'unknown-json'


def _looks_like_tar(raw):
    if len(raw) < tarfile.BLOCKSIZE:
        return False
    try:
        return tarfile.TarInfo.frombuf(raw[:tarfile.BLOCKSIZE], 'utf-8', 'surrogateescape') is not None
    except (tarfile.TarError, ValueError):
        return False


def detect_source(source):
    """Return a conservative source kind based on container and recorded shape."""
    path = Path(source).absolute()
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError('recording source is unavailable') from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError('recording detection does not follow symlinks')
    if stat.S_ISDIR(info.st_mode):
        value = _json(_read_for_detection(path / 'manifest.json', MAX_FILE_BYTES))
        return _manifest_source_kind(value)
    with _open_source(path, 128 * 1024 * 1024) as handle:
        raw = handle.read(tarfile.BLOCKSIZE)
    if raw.startswith(b'\x28\xb5\x2f\xfd'):
        # Artex's bounded decoder is selected by actual zstd magic. Its native
        # parser expects the documented suffix, so normalize a private copy.
        with tempfile.TemporaryDirectory(prefix='agentstoryline-detect-') as temporary:
            # Canonicalize only our private directory: macOS temp roots may
            # contain the system /var alias, rejected by the strict reader.
            archive_path = Path(temporary).resolve() / 'source.tar.zst'
            _copy_source(path, archive_path)
            files = _archive(archive_path, manifest_only=True)
        kind = _manifest_source_kind(_json(files['manifest.json']))
        if kind != 'artex':
            raise ValueError('zstd archives support only the Artex snapshot profile')
        return kind
    if raw.startswith(b'PK'):
        # Orca's native .orca container is ZIP. A filename or ZIP signature alone
        # cannot establish its schema; inspect through the same bounded reader.
        files = read_source_files(path)
        kind = _manifest_source_kind(_json(files['manifest.json']))
        return 'orcareplay' if kind == 'orcareplay' else 'unknown-zip'
    if _looks_like_tar(raw):
        try:
            # Orca supports a run-directory prefix inside a plain tar.
            files = read_source_files(path)
        except OrcaReplayImportError:
            # Artex uses a root manifest and permits larger model streams.
            # The selected adapter still validates every member on import.
            files = _archive(path, manifest_only=True)
            kind = _manifest_source_kind(_json(files['manifest.json']))
            return kind if kind == 'artex' else 'unknown-tar'
        return _manifest_source_kind(_json(files['manifest.json']))
    raw = _read_for_detection(path)
    if path.name.lower().endswith('.jsonl'):
        return _jsonl_kind(raw)
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return _jsonl_kind(raw)
    if isinstance(value, dict) and value.get('format') == 'traceforge-recording':
        return 'portable'
    if looks_like_otlp_export(value):
        return 'otlp'
    if isinstance(value, dict) and isinstance(value.get('type'), str):
        kind = value['type']
        if kind in {'thread.started', 'turn.started', 'turn.completed', 'turn.failed', 'error'} or kind.startswith('item.'):
            return 'codex-exec-events'
    kind = _manifest_source_kind(value)
    # An OrcaReplay manifest alone is not a recording; events must be selected
    # together in an extracted run directory, native ZIP, or plain tar archive.
    return kind if kind != 'orcareplay' else 'unknown-json'


class ValidatedPortable(dict):
    """Already checked by load_portable in this process."""


class PreparedNative(dict):
    """In-process result from a native reader; never recognized from a JSON field."""

    def __init__(self, package, fingerprint, path, portable, *, projection=None):
        super().__init__(package)
        self.fingerprint = fingerprint
        self.path = path
        self.portable = portable
        self.projection = projection


def _publish_native(staging, payload, receipt=None):
    from web.paged_recording import DiskPagedRecording, PAGE_SIZE
    bundle = payload['bundle']
    fingerprint = recording_fingerprint(bundle)
    path = staging / 'recording.traceforge.json'
    try:
        package = write_native_recording(payload, path)
    except PortableCapacityError:
        if len(bundle['events']) <= PAGE_SIZE:
            raise
        # This is a native reader's already-validated evidence. External
        # portable packages still go through their original bounded reader.
        portable = False
        package = {'format': 'traceforge-recording', 'version': 1, 'payload': payload, 'attachments': []}
        path = staging / 'recording.pages.sqlite3'
        DiskPagedRecording.create(path, package, fingerprint)
    else:
        portable = True
    write_binding(staging, bundle, fingerprint, receipt=receipt)
    destination = staging.parent / uuid.uuid4().hex
    staging.rename(destination)
    path = destination / path.name
    return PreparedNative(package, fingerprint, path, portable), path


def normalize_native(source, state_dir, source_kind=None, *, progress=None):
    """Reserve unique private state, retaining source artifacts after validation."""
    root = _private_root(state_dir)
    with tempfile.TemporaryDirectory(prefix='.normalize-', dir=root) as temporary:
        staging = Path(temporary)
        source_kind = source_kind or detect_source(source)
        if source_kind == 'codex-exec-events':
            raise ValueError('Codex exec --json event streams are distinct from native rollout transcripts and are not supported yet')
        native = Path(source)
        source_receipt = None
        if not native.is_dir() and source_kind in ('artex', 'orcareplay', 'codex-rollout', 'otlp'):
            with _open_source(native, MAX_UPLOAD_BYTES) as handle:
                prefix = handle.read(tarfile.BLOCKSIZE)
            suffix = ('.tar.zst' if prefix.startswith(b'\x28\xb5\x2f\xfd') else
                      '.tar' if _looks_like_tar(prefix) else
                      '.orca' if prefix.startswith(b'PK') else
                      '.jsonl' if source_kind == 'codex-rollout' else '.json')
            selected = staging / ('native-source' + suffix)
            source_receipt = _copy_source(native, selected)
            source_receipt['name'] = 'native-recording' + suffix
            # A loose Artex manifest resolves declared sidecars relative to
            # its original directory. Those files are preserved by the adapter.
            if source_kind != 'artex' or suffix != '.json':
                native = selected
        destination_bundle = staging / 'bundle'
        if source_kind == 'codex-rollout':
            bundle = import_codex(native, destination_bundle)
        elif source_kind == 'otlp':
            bundle = import_otlp(native, destination_bundle)
        elif source_kind == 'orcareplay':
            bundle = import_orcareplay(native, destination_bundle)
        elif source_kind == 'artex':
            if (os.environ.get('AGENTSTORYLINE_EXPERIMENTAL_LAZY_IMPORT') == '1'
                    and source_receipt and native.suffix == '.tar'
                    and source_receipt['bytes'] > NATIVE_INLINE_BYTES):
                from web.lazy_artex_import import prepare_lazy_artex
                prepared = prepare_lazy_artex(staging, native, source_receipt, progress)
                if prepared is not None:
                    return prepared
            bundle, event_receipt = import_artex_for_viewer(native, destination_bundle, write_artex_event_storage)
            (destination_bundle / 'event-index.json').rename(staging / 'event-index.json')
        else:
            raise ValueError('unrecognized recording; choose portable AgentStoryline JSON, an Artex archive/snapshot, an OrcaReplay run directory/.orca ZIP/plain tar, Codex native rollout JSONL, or canonical OTLP JSON')
        if source_kind == 'artex' and source_receipt and source_receipt['name'].endswith('.json'):
            original = next(row for row in bundle['manifest']['source']['archive_inventory']
                            if row['path'] == 'manifest.json')
            if original['sha256'] != source_receipt['sha256']:
                raise ValueError('source manifest changed during import')
        if source_kind != 'artex':
            events_file = destination_bundle / 'events.jsonl'
            write_event_index(staging, bundle['events'])
            event_receipt = {
                'events_bytes': events_file.stat().st_size, 'events_sha256': _hash_file(events_file),
                'event_index_sha256': _hash_file(staging / 'event-index.json'),
            }
        receipt = {
            'version': 1, 'event_count': len(bundle['events']), **event_receipt,
            'manifest_sha256': _hash_file(destination_bundle / 'manifest.json'), 'source_file': source_receipt,
        }
        if progress:
            progress('building')
        compact = receipt['events_bytes'] > NATIVE_INLINE_BYTES
        if compact:
            bundle = compact_native_bundle(bundle, {**receipt, 'kind': 'compact-native-view'})
        payload = build_payload(bundle, build_observed_timeline(bundle))
        if not compact:
            payload['native_source_receipt'] = receipt
        if progress:
            progress('validating')
        return _publish_native(staging, payload, receipt)


def indexed_tar_enabled(filename):
    if (not str(filename).lower().endswith('.tar') or os.name != 'posix'
            or not Path('/dev/fd').is_dir() or find_spec('fcntl') is None):
        return False
    for name in ('AGENTSTORYLINE_INDEXED_IMPORT', 'AGENTSTORYLINE_EXPERIMENTAL_INDEXED_IMPORT'):
        if name in os.environ:
            return os.environ[name] == '1'
    return os.environ.get('AGENTSTORYLINE_EXPERIMENTAL_LAZY_IMPORT') != '1'


def _open_indexed(staging, state_dir, source, receipt, progress=None):
    """Only a private, fully received plain tar is eligible for the indexed path."""
    from web.native_cache import NativeCache
    from web.fast_artex import prepare_fast_artex, cleanup_abandoned_previews

    if receipt['bytes'] <= NATIVE_INLINE_BYTES:
        return None
    cleanup_abandoned_previews(Path(staging).parent, receipt)
    cache = NativeCache(state_dir)
    cached = cache.lookup(receipt)
    if cached is not None:
        return cached
    with source.open('rb') as stream:
        plain_tar = _looks_like_tar(stream.read(tarfile.BLOCKSIZE))
    if plain_tar:
        result = prepare_fast_artex(staging, source, receipt, progress)
        if result is not None:
            return result
    if receipt['bytes'] > MAX_UPLOAD_BYTES:
        raise ValueError('Large imports require a streamed Artex v3 plain tar archive')
    return None


def normalize_source(source, state_dir):
    path = Path(source)
    if indexed_tar_enabled(path) and path.is_file() and path.stat().st_size > NATIVE_INLINE_BYTES:
        with tempfile.TemporaryDirectory(dir=_private_root(state_dir), prefix='.indexed-') as tmp:
            staging = Path(tmp)
            retained = staging / 'native-source.tar'
            receipt = dict(_copy_source(path, retained, INDEXED_TAR_BYTES), name='native-recording.tar')
            indexed = _open_indexed(staging, state_dir, retained, receipt)
            if indexed is not None:
                return indexed
    kind = detect_source(path)
    if kind == 'portable':
        return ValidatedPortable(load_portable(path, local_viewer=True)), path
    return normalize_native(path, state_dir, kind)


def normalize_orca_collection(sources, state_dir):
    """Atomically publish a validated, explicitly selected Orca collection."""
    from adapters.orcareplay.collection import import_orca_collection
    root = _private_root(state_dir)
    with tempfile.TemporaryDirectory(prefix='.collection-', dir=root) as temporary:
        staging = Path(temporary)
        bundle = import_orca_collection(sources, staging / 'bundle')
        return _publish_native(staging, build_payload(bundle, build_observed_timeline(bundle)))


def import_upload(value, state_dir):
    if not isinstance(value, dict):
        raise ValueError('upload must be an object')
    if 'files' in value:
        rows = value['files']
        if not isinstance(rows, list) or not 2 <= len(rows) <= 16:
            raise ValueError('select 2–16 Orca recording files')
        if any(key in value for key in ('filename', 'source_base64', 'archive_base64')):
            raise ValueError('choose either a single upload or a collection')
        total_encoded = sum(len(row.get('source_base64', '')) for row in rows if isinstance(row, dict) and isinstance(row.get('source_base64'), str))
        if total_encoded > ((MAX_UPLOAD_BYTES + 2) // 3) * 4 + 64:
            raise ValueError('Orca collection exceeds aggregate upload limit')
        root = _private_root(state_dir)
        with tempfile.TemporaryDirectory(prefix='traceforge-upload-') as temporary:
            sources, total = [], 0
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    raise ValueError('invalid Orca upload')
                name, encoded = row.get('filename'), row.get('source_base64')
                if (not isinstance(name, str) or len(name) > 255 or '/' in name or '\\' in name
                        or not name.lower().endswith(('.orca', '.orca.zip')) or not isinstance(encoded, str)):
                    raise ValueError('collections accept only native .orca or .orca.zip files')
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise ValueError('invalid native recording encoding') from exc
                total += len(raw)
                if total > MAX_UPLOAD_BYTES:
                    raise ValueError('Orca collection exceeds aggregate upload limit')
                source = Path(temporary).resolve() / ('source-%d.orca' % index)
                source.write_bytes(raw)
                sources.append(source)
            return normalize_orca_collection(sources, state_dir)
    filename = value.get('filename')
    encoded = value.get('source_base64', value.get('archive_base64'))
    if (not isinstance(filename, str) or len(filename) > 255 or '/' in filename or '\\' in filename
            or not filename.lower().endswith(('.tar', '.tar.zst', '.orca', '.orca.zip', '.zip', '.jsonl', '.json'))):
        raise ValueError('expected an Artex archive, OrcaReplay .orca ZIP/plain tar, Codex native rollout JSONL, or canonical OTLP JSON')
    if not isinstance(encoded, str) or len(encoded) > ((MAX_UPLOAD_BYTES + 2) // 3) * 4:
        raise ValueError('native recording exceeds upload limit')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('invalid native recording encoding') from exc
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError('native recording exceeds upload limit')
    if (len(raw) > NATIVE_INLINE_BYTES and indexed_tar_enabled(filename)
            and _looks_like_tar(raw[:tarfile.BLOCKSIZE])):
        return import_stream(io.BytesIO(raw), len(raw), filename, state_dir)
    root = _private_root(state_dir)
    with tempfile.TemporaryDirectory(prefix='traceforge-upload-') as temporary:
        suffix = '.tar.zst' if filename.lower().endswith('.tar.zst') else Path(filename).suffix.lower()
        source = Path(temporary).resolve() / ('source' + suffix)
        source.write_bytes(raw)
        return normalize_native(source, state_dir)


def import_stream(stream, length, filename, state_dir, *, progress=None):
    if (not isinstance(filename, str) or not filename or len(filename) > 255
            or any(char in filename for char in ('/', '\\', '\0'))
            or not filename.lower().endswith(('.tar', '.tar.zst', '.orca', '.orca.zip', '.zip', '.jsonl', '.json'))):
        raise ValueError('expected a native recording file')
    limit = MAX_BYTES if filename.lower().endswith('.json') else MAX_UPLOAD_BYTES
    indexed = length > NATIVE_INLINE_BYTES and indexed_tar_enabled(filename)
    if indexed:
        limit = INDEXED_TAR_BYTES
    if not 0 < length <= limit:
        raise ValueError('native recording exceeds upload limit')
    with tempfile.TemporaryDirectory(prefix='traceforge-stream-', dir=_private_root(state_dir)) as temporary:
        staging = Path(temporary)
        source = staging / ('native-source.tar' if indexed else filename)
        digest = hashlib.sha256() if indexed else None
        with source.open('xb') as output:
            remaining = length
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError('native recording upload ended early')
                output.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                remaining -= len(chunk)
                if progress:
                    progress('receiving', length - remaining)
        if progress:
            progress('converting')
        if indexed:
            receipt = {'bytes': length, 'sha256': digest.hexdigest(), 'name': 'native-recording.tar'}
            result = _open_indexed(staging, state_dir, source, receipt, progress)
            if result is not None:
                return result
        kind = detect_source(source)
        if kind == 'portable':
            # The service persists an uploaded portable only after activation succeeds.
            if progress:
                progress('validating')
            return load_portable(source, local_viewer=True), None
        return normalize_native(source, state_dir, kind, progress=progress)


def import_telemetry_upload(value, state_dir):
    """Import 1-16 native Orca files without changing the active recording."""
    if not isinstance(value, dict):
        raise ValueError('telemetry upload must be an object')
    rows = value.get('files')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError('select 1-16 native Orca recording files')
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('filename'), str)
                or not row['filename'].lower().endswith(('.orca', '.orca.zip'))):
            raise ValueError('telemetry accepts only native Orca recording files')
    upload = {'files': rows} if len(rows) > 1 else dict(rows[0])
    package, path = import_upload(upload, state_dir)
    from adapters.registry import source_identity
    if source_identity(package['payload']['bundle'])['adapter_id'] != 'orcareplay':
        raise ValueError('telemetry attachment requires OrcaReplay evidence')
    return package, path
