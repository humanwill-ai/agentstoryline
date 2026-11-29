"""Private, versioned native projections; uploaded metadata never grants cache trust."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid
import tempfile

from web.paged_recording import DiskPagedRecording, _INDEX_ENTRY, _decode

# Bump whenever normalization or page semantics change.
CACHE_VERSION = 'native-index-1-schema-1-importer-1'


def _key(receipt):
    digest, size = receipt.get('sha256'), receipt.get('bytes')
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('invalid native archive digest')
    if type(size) is not int or size < 0:
        raise ValueError('invalid native archive length')
    return hashlib.sha256(f'{CACHE_VERSION}:{size}:{digest}'.encode()).hexdigest()


def _read(path, expected=None):
    from web.viewer_import import _open_source
    limit = expected['bytes'] if expected else 64 * 1024 * 1024
    with _open_source(path, limit) as stream:
        raw = stream.read(limit + 1)
    if expected and (len(raw) != limit or hashlib.sha256(raw).hexdigest() != expected['sha256']):
        raise ValueError('native cache file changed')
    return raw


def _receipt(path):
    from web.viewer_import import _open_source, MAX_UPLOAD_BYTES
    digest, length = hashlib.sha256(), 0
    with _open_source(path, MAX_UPLOAD_BYTES * 16) as stream:
        while chunk := stream.read(1024 * 1024):
            length += len(chunk)
            digest.update(chunk)
    return {'bytes': length, 'sha256': digest.hexdigest()}


def _identity(path):
    from web.viewer_import import _open_source, MAX_UPLOAD_BYTES
    with _open_source(path, MAX_UPLOAD_BYTES * 16) as stream:
        info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


class VerifiedDiskRecording(DiskPagedRecording):
    """Pin the verified index descriptor for the lifetime of each SQLite read."""
    def __init__(self, path, receipt, identity):
        self.receipt = receipt
        self.identity = identity
        super().__init__(path)

    def event_ids(self):
        with self._read() as database:
            return {row[0] for row in database.execute("SELECT event_id FROM event")}

    def annotation_context(self, manifest, document):
        """Project only validator fields, decoding at most one page at a time.

        Keep every event envelope: permitted references are the first twelve
        existing prior relationships, so selecting annotation references alone
        could accidentally permit an omitted thirteenth relationship.
        """
        annotations = document.get('annotations', []) if isinstance(document, dict) else []
        wanted = {item['message_id'] for item in annotations
                  if isinstance(item, dict) and isinstance(item.get('message_id'), str)} if isinstance(annotations, list) else set()
        events, messages = [], []
        with self._read() as database:
            for row in database.execute(f'SELECT {_INDEX_ENTRY} FROM page ORDER BY number'):
                packet = _decode(row)['payload']
                for event in packet['bundle']['events']:
                    envelope = {key: event[key] for key in (
                        'id', 'sequence', 'parent_id', 'evidence_refs') if key in event}
                    if 'dependencies' in event:
                        envelope['dependencies'] = [
                            {key: dependency[key] for key in ('event_id', 'provenance') if key in dependency}
                            for dependency in event['dependencies'] if isinstance(dependency, dict)]
                    events.append(envelope)
                for message in packet['flow']['messages']:
                    if message['id'] in wanted:
                        messages.append({'id': message['id'], 'event_ids': message['event_ids']})
                del packet
        if len(events) != self.summary['counts']['events']:
            raise ValueError('native annotation index event count mismatch')
        return {'manifest': manifest, 'events': events}, {'messages': messages}

    @contextmanager
    def _read(self):
        from web.viewer_import import _open_source
        with _open_source(self.path, self.receipt['bytes']) as stream:
            info = os.fstat(stream.fileno())
            actual = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
            if actual != self.identity:
                raise ValueError('native cache index changed')
            # SQLite opens the pinned descriptor, not a mutable cache pathname.
            uri = f'file:/dev/fd/{stream.fileno()}?mode=ro&immutable=1'
            try:
                with closing(sqlite3.connect(uri, uri=True)) as database:
                    database.execute('PRAGMA trusted_schema=OFF')
                    yield database
            except sqlite3.DatabaseError as exc:
                raise ValueError('native cache index is corrupt') from exc


class NativeCache:
    def __init__(self, state_dir):
        self.state = Path(state_dir).resolve()
        self.root = self.state / 'native-cache'
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise ValueError('native cache must not be symlinked')

    def lookup(self, receipt):
        """Return only a fully verified local entry; corrupt/stale entries miss."""
        from web.viewer_import import PreparedNative
        entry = self.root / _key(receipt)
        try:
            metadata = json.loads(_read(entry / 'binding.json'))
            if metadata['version'] != CACHE_VERSION or metadata['source'] != {
                    'bytes': receipt['bytes'], 'sha256': receipt['sha256']}:
                return None
            directory = metadata['import_directory']
            if not isinstance(directory, str) or not re.fullmatch('[0-9a-f]{32}', directory):
                return None
            original = self.state / 'imports' / directory
            for name, expected in metadata['evidence'].items():
                relative = Path(name)
                if relative.is_absolute() or '..' in relative.parts:
                    return None
                if _identity(original / relative) != expected:
                    return None
            package = json.loads(_read(entry / 'package.json', metadata['package']))
            reader = VerifiedDiskRecording(entry / 'pages.sqlite3', metadata['index'], metadata['index_identity'])
            if reader.recording_id != metadata['fingerprint']:
                return None
            filename = metadata['recording_file']
            path = original if filename is None else original / filename
            if filename is not None and (filename in ('.', '..') or path.name != filename):
                return None
            prepared = PreparedNative(package, reader.recording_id, path,
                                      metadata['portable'], projection=reader)
            prepared.cache_hit = True
            return prepared, path
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return None

    def publish(self, prepared, receipt):
        """Serialize publication and atomically retire corrupt local entries."""
        lock = self.root / '.publish.lock'
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'rb') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            return self._publish_locked(prepared, receipt)

    def _publish_locked(self, prepared, receipt):
        """Persist only a trusted normalization result, then verify as on restart."""
        from web.viewer_import import PreparedNative
        if not isinstance(prepared, PreparedNative):
            raise TypeError('native cache accepts only in-process native results')
        destination = self.root / _key(receipt)
        existing = self.lookup(receipt)
        if existing is not None:
            return existing
        original = prepared.path if prepared.path.is_dir() else prepared.path.parent
        if original.parent != self.state / 'imports' or not re.fullmatch('[0-9a-f]{32}', original.name):
            raise ValueError('native cache requires retained import evidence')
        binding = json.loads(_read(original / 'artifact-binding.json'))
        retained = binding.get('receipt', {}).get('source_file') or {}
        if (binding.get('recording_id') != prepared.fingerprint or
                any(retained.get(key) != receipt[key] for key in ('bytes', 'sha256'))):
            raise ValueError('native archive cache binding does not match retained source')
        with tempfile.TemporaryDirectory(prefix='.publish-', dir=self.root) as temporary:
            stage = Path(temporary)
            package = dict(prepared)
            payload = dict(package['payload'])
            bundle = dict(payload['bundle'])
            bundle['events'] = []
            payload['bundle'] = bundle
            payload = {'bundle': bundle, 'flow': {}, **({
                'native_source_receipt': payload['native_source_receipt']}
                if 'native_source_receipt' in payload else {})}
            package['payload'] = payload
            index = stage / 'pages.sqlite3'
            DiskPagedRecording.create(index, prepared, prepared.fingerprint, projection=prepared.projection)
            (stage / 'package.json').write_text(json.dumps(package, ensure_ascii=False), encoding='utf-8')
            evidence = {}
            for path in original.rglob('*'):
                if path.is_symlink():
                    raise ValueError('native evidence must not be symlinked')
                if path.is_file():
                    evidence[path.relative_to(original).as_posix()] = _identity(path)
            metadata = {'version': CACHE_VERSION,
                        'source': {key: receipt[key] for key in ('bytes', 'sha256')},
                        'fingerprint': prepared.fingerprint, 'portable': prepared.portable,
                        'import_directory': original.name, 'recording_file': None if prepared.path == original else prepared.path.name,
                        'evidence': evidence, 'package': _receipt(stage / 'package.json'),
                        'index': _receipt(index), 'index_identity': _identity(index)}
            (stage / 'binding.json').write_text(json.dumps(metadata), encoding='utf-8')
            # The writer lock excludes another publisher while a corrupt entry
            # is retired. Existing SQLite connections keep their pinned inode.
            retired = self.root / ('.retired-' + uuid.uuid4().hex)
            if destination.exists() or destination.is_symlink():
                destination.rename(retired)
            try:
                stage.rename(destination)
            except BaseException:
                if retired.exists() and not destination.exists():
                    retired.rename(destination)
                raise
            finally:
                if retired.is_symlink():
                    retired.unlink()
                elif retired.exists():
                    shutil.rmtree(retired)
        result = self.lookup(receipt)
        if result is None:
            raise ValueError('native cache publication failed verification')
        return result
