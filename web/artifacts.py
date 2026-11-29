"""Original bytes require local bindings beneath the configured imports anchor.

The trusted absolute anchor is opened directly for scoped filesystem access.
Every imported component beneath it is traversed without following symlinks.
Portable metadata never selects an anchor or grants filesystem access.
"""
import codecs
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from core.indexed_limits import MAX_INDEXED_TAR_BYTES

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ARTEX_STREAM_BYTES = MAX_INDEXED_TAR_BYTES
ARTEX_STREAM_PATH = 'database/llm_records.ndjson'
PREVIEW_BYTES = 64 * 1024
MODEL_ROWS_FILE = 'model-source-rows.jsonl'
EVENT_STORAGE_INDEX = 'event-storage-index.json'
EVENT_STORAGE_FILE = 'events-storage.jsonl'
SOURCE_ROW_FIELD = b'"source_record": '
SOURCE_ROW_PLACEHOLDER = SOURCE_ROW_FIELD + b'null'


class _RangeReader:
    """Expose one bounded member without copying its retained archive bytes."""
    def __init__(self, stream, offset, size):
        self.stream, self.offset, self.size, self.position = stream, offset, size, 0
        stream.seek(offset)

    def read(self, amount=-1):
        remaining = self.size - self.position
        amount = remaining if amount < 0 else min(amount, remaining)
        raw = self.stream.read(amount)
        self.position += len(raw)
        return raw

    def seek(self, offset, whence=0):
        position = offset if whence == 0 else self.position + offset if whence == 1 else self.size + offset
        if not 0 <= position <= self.size:
            raise ValueError('Original bytes unavailable or changed')
        self.stream.seek(self.offset + position)
        self.position = position
        return position

    def fileno(self):
        return self.stream.fileno()


def inventory(bundle, *, full=False):
    source = bundle.get('manifest', {}).get('source', {})
    if not isinstance(source, dict):
        return []
    sanitization = source.get('sanitization')
    if isinstance(sanitization, dict) and sanitization.get('kind') == 'sanitized-derivative':
        return []
    marker = bundle.get('manifest', {}).get('extensions', {}).get('native_source_evidence')
    large_artex = (source.get('adapter') == 'artex' and isinstance(marker, dict)
                   and marker.get('kind') == 'compact-native-view'
                   and marker.get('large_artex_stream') is True)
    rows = source.get('archive_inventory', [])
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name = row.get('path')
        if (not isinstance(name, str) or (not full and not name.startswith('files/')) or '\\' in name
                or name in ('', '.', '..') or name.startswith('/') or '\0' in name
                or name != PurePosixPath(name).as_posix() or '..' in PurePosixPath(name).parts
                or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('sha256', '')))
                or type(row.get('bytes')) is not int or not 0 <= row['bytes'] <= (MAX_ARTEX_STREAM_BYTES
                    if large_artex and name == ARTEX_STREAM_PATH else MAX_FILE_BYTES)):
            continue
        result.append({key: row[key] for key in ('path', 'bytes', 'sha256')})
    return sorted(result, key=lambda row: not row['path'].startswith('files/'))


def write_binding(directory, bundle, fingerprint, *, receipt=None):
    """Called only by native normalization after the importer validates all bytes."""
    value = {'recording_id': fingerprint, 'files': inventory(bundle, full=receipt is not None)}
    if receipt is not None:
        value['receipt'] = receipt
    (Path(directory) / 'artifact-binding.json').write_text(json.dumps(value), encoding='utf-8')


def write_event_index(directory, events):
    """Index exact JSONL lines once so inspection never scans the recording."""
    directory = Path(directory)
    rows = {}
    offset = 0
    with (directory / 'bundle' / 'events.jsonl').open('rb') as handle:
        for event in events:
            line = handle.readline()
            if not line:
                raise ValueError('missing normalized event')
            rows[event['id']] = [offset, len(line), hashlib.sha256(line).hexdigest()]
            offset += len(line)
        if handle.read(1):
            raise ValueError('unexpected normalized event')
    with (directory / 'event-index.json').open('x', encoding='utf-8') as output:
        json.dump(rows, output, separators=(',', ':'))


def write_artex_event_storage(directory, events):
    """Record each shared model source row once and index the logical JSONL."""
    index = {}
    storage_index = {}
    source_rows = {}
    cached_key = None
    cached_row = None
    logical_hash = hashlib.sha256()
    logical_size = 0
    events_offset = 0
    source_offset = 0
    model_rows_path = directory / MODEL_ROWS_FILE
    with ((directory / EVENT_STORAGE_FILE).open('xb') as output,
          model_rows_path.open('x+b') as model_rows):
        for event in events:
            data = event.get('data', {})
            if (event['kind'] in {'model.request', 'model.response'}
                    and data.get('source_table') == 'llm_records' and 'source_record' in data):
                source = data['source_record']
                row_key = id(source)
                location = source_rows.get(row_key)
                if location is None:
                    encoded_row = json.dumps(source, ensure_ascii=False, allow_nan=False).encode('utf-8')
                    location = (source_offset, len(encoded_row))
                    source_rows[row_key] = location
                    model_rows.seek(source_offset)
                    model_rows.write(encoded_row)
                    model_rows.write(b'\n')
                    source_offset += len(encoded_row) + 1
                    cached_key, cached_row = row_key, encoded_row
                elif row_key == cached_key:
                    encoded_row = cached_row
                else:
                    model_rows.seek(location[0])
                    encoded_row = model_rows.read(location[1])
                    if len(encoded_row) != location[1]:
                        raise ValueError('Incomplete stored model source row')
                stored = {**event, 'data': {**data, 'source_record': None}}
                line = (json.dumps(stored, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
                # The converter places this field ahead of the arbitrary body.
                replacement = line.index(SOURCE_ROW_PLACEHOLDER) + len(SOURCE_ROW_FIELD)
                segments = (line[:replacement], encoded_row, line[replacement + 4:])
                reference = [*location, replacement]
            else:
                line = (json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
                segments = (line,)
                reference = []
            event_hash = hashlib.sha256()
            line_size = 0
            for segment in segments:
                line_size += len(segment)
                logical_hash.update(segment)
                event_hash.update(segment)
            output.write(line)
            index[event['id']] = [logical_size, line_size, event_hash.hexdigest()]
            storage_index[event['id']] = [events_offset, len(line), *reference]
            logical_size += line_size
            events_offset += len(line)
    if source_rows:
        with (directory / EVENT_STORAGE_INDEX).open('x', encoding='utf-8') as output:
            json.dump(storage_index, output, separators=(',', ':'))
    else:
        model_rows_path.unlink()
        (directory / EVENT_STORAGE_FILE).rename(directory / 'events.jsonl')
    index_bytes = json.dumps(index, separators=(',', ':')).encode('utf-8')
    with (directory / 'event-index.json').open('xb') as output:
        output.write(index_bytes)
    return {'events_bytes': logical_size, 'events_sha256': logical_hash.hexdigest(),
            'event_index_sha256': hashlib.sha256(index_bytes).hexdigest()}


class ArtifactStore:
    def __init__(self, state_dir, bundle, fingerprint, *, receipt_hint=None, binding_directory=None):
        self.fingerprint = fingerprint
        self.rows = inventory(bundle)
        all_rows = inventory(bundle, full=True)
        compact = bundle.get('manifest', {}).get('extensions', {}).get('native_source_evidence')
        self._large_artex = (isinstance(compact, dict)
                             and compact.get('large_artex_stream') is True
                             and compact.get('kind') == 'compact-native-view'
                             and bundle.get('manifest', {}).get('source', {}).get('adapter') == 'artex')
        self.receipt = None
        self.directory = None
        self.event_ids = {event['id'] for event in bundle.get('events', [])}
        # Directory names are fixed adapter constants, never portable paths.
        source_adapter = bundle.get('manifest', {}).get('source', {}).get('adapter')
        self._artex = source_adapter == 'artex'
        artifact_adapter = 'orcareplay' if source_adapter == 'orcareplay' else 'artex'
        self.root = None
        self.allowed = {}
        imports = Path(state_dir).resolve() / 'imports'
        self.imports = imports
        # No path supplied by the portable package is ever used as a root.
        source = bundle.get('manifest', {}).get('source') or {}
        sanitized = isinstance(source, dict) and isinstance(source.get('sanitization'), dict) and source['sanitization'].get('kind') == 'sanitized-derivative'
        if not sanitized and imports.is_dir() and not imports.is_symlink():
            if binding_directory is not None:
                # Supplied only by an in-process verified native reader. Keep
                # both containment and fingerprint/receipt checks below.
                if binding_directory.parent != imports:
                    raise ValueError('Invalid native evidence directory')
                candidates = (binding_directory,)
            else:
                candidates = sorted(imports.iterdir())
            for directory in candidates:
                if not re.fullmatch(r'[0-9a-f]{32}', directory.name) or directory.is_symlink():
                    continue
                try:
                    with self._open(directory / 'artifact-binding.json') as handle:
                        raw = handle.read(2 * 1024 * 1024 + 1)
                    if len(raw) > 2 * 1024 * 1024:
                        continue
                    value = json.loads(raw)
                    if not isinstance(value, dict) or value.get('recording_id') != fingerprint:
                        continue
                    receipt = value.get('receipt')
                    if compact and (not isinstance(receipt, dict) or compact != {**receipt, 'kind': 'compact-native-view'}):
                        continue
                    if receipt_hint is not None and receipt != receipt_hint:
                        continue
                    if value.get('files') != (all_rows if receipt is not None else self.rows):
                        continue
                    self.directory = directory
                    self.root = directory / 'bundle' / 'artifacts' / artifact_adapter
                    if isinstance(receipt, dict):
                        self.receipt = receipt
                        self.rows = all_rows
                        break
                    # A new binding can also supply the original single-file
                    # source and exact event access. Prefer it over old bindings.
                except (OSError, ValueError):
                    continue
        for row in self.rows:
            key = hashlib.sha256((fingerprint + '\0' + row['path'] + '\0' + row['sha256']).encode()).hexdigest()
            self.allowed[key] = row

    @contextmanager
    def _open(self, path):
        # Open the configured anchor directly. Scoped access can deny walking
        # system ancestors. Imported components still use O_NOFOLLOW.
        if (not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')
                or os.open not in getattr(os, 'supports_dir_fd', set())):
            raise ValueError('Original bytes unavailable on this platform')
        descriptors = []
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            current = os.open(self.imports, flags | os.O_DIRECTORY)
            descriptors.append(current)
            parts = path.relative_to(self.imports).parts
            for part in parts[:-1]:
                current = os.open(part, flags | os.O_DIRECTORY, dir_fd=current)
                descriptors.append(current)
            fd = os.open(parts[-1], flags, dir_fd=current)
            descriptors.append(fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('Original bytes unavailable or changed')
            with os.fdopen(os.dup(fd), 'rb') as stream:
                yield stream
        except (OSError, NotImplementedError) as exc:
            raise ValueError('Original bytes unavailable or changed') from exc
        finally:
            for fd in reversed(descriptors):
                os.close(fd)

    @contextmanager
    def _member_stream(self, path):
        """Resolve only the fixed Artex LLM member through a private range."""
        from adapters.artex.lazy_source import MEMBER_RANGE_FILE
        from adapters.artex.importer import STREAM_PATH
        fixed = self.directory / 'bundle' / 'artifacts' / 'artex' / STREAM_PATH if self.directory else None
        if not self._artex or path != fixed:
            with self._open(path) as stream:
                yield stream
            return
        try:
            with self._open(self.directory / 'bundle' / MEMBER_RANGE_FILE) as stream:
                raw = stream.read(4097)
        except ValueError:
            with self._open(path) as stream:
                yield stream
            return
        if len(raw) > 4096:
            raise ValueError('Original bytes unavailable or changed')
        descriptor = json.loads(raw)
        if not isinstance(descriptor, dict):
            raise ValueError('Original bytes unavailable or changed')
        # During unpublished normalization the temporary extracted member exists.
        if 'source_sha256' not in descriptor:
            with self._open(path) as stream:
                yield stream
            return
        source = self.receipt.get('source_file') if self.receipt else None
        expected = next((row for row in self.rows if row['path'] == STREAM_PATH), None)
        offset, size = descriptor.get('offset'), descriptor.get('bytes')
        if (not isinstance(source, dict) or source.get('name') != 'native-recording.tar'
                or type(descriptor.get('version')) is not int or descriptor.get('version') != 1 or type(offset) is not int or offset < 0
                or type(size) is not int or not 0 < size <= (MAX_ARTEX_STREAM_BYTES if self._large_artex else MAX_FILE_BYTES)
                or type(source.get('bytes')) is not int
                or not 0 < source['bytes'] <= (MAX_ARTEX_STREAM_BYTES if self._large_artex else MAX_FILE_BYTES)
                or descriptor.get('source_bytes') != source.get('bytes')
                or descriptor.get('source_sha256') != source.get('sha256')
                or expected is None or size != expected['bytes']
                or descriptor.get('sha256') != expected['sha256']):
            raise ValueError('Original bytes unavailable or changed')
        with self._open(self.directory / 'native-source.tar') as stream:
            native_size = os.fstat(stream.fileno()).st_size
            if native_size != source.get('bytes') or offset > native_size - size:
                raise ValueError('Original bytes unavailable or changed')
            yield _RangeReader(stream, offset, size)

    @contextmanager
    def _verified(self, path, row):
        with self._member_stream(path) as stream:
            size = stream.size if isinstance(stream, _RangeReader) else os.fstat(stream.fileno()).st_size
            retained_tar = (self.directory is not None and path == self.directory / 'native-source.tar'
                            and row is self.receipt.get('source_file'))
            large_member = row.get('path') == ARTEX_STREAM_PATH
            limit = MAX_ARTEX_STREAM_BYTES if self._large_artex and (retained_tar or large_member) else MAX_FILE_BYTES
            if size != row['bytes'] or size > limit:
                raise ValueError('Original bytes unavailable or changed')
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError('Original bytes unavailable or changed')
                digest.update(chunk)
                remaining -= len(chunk)
            if stream.read(1) or digest.hexdigest() != row['sha256']:
                raise ValueError('Original bytes unavailable or changed')
            stream.seek(0)
            yield stream

    def _artifact_path(self, row):
        if self.root is None:
            raise ValueError('Original bytes unavailable; import the native archive locally')
        return self.root / row['path']

    def source_status(self):
        return {'recording_id': self.fingerprint, 'receipt': self.receipt}

    @contextmanager
    def source_download(self):
        source = self.receipt.get('source_file') if self.receipt else None
        if not isinstance(source, dict):
            raise ValueError('Original archive unavailable; import the native file locally')
        name = source.get('name')
        if name not in {'native-recording' + suffix for suffix in ('.tar.zst', '.tar', '.orca', '.jsonl', '.json')}:
            raise ValueError('Original archive unavailable')
        with self._verified(self.directory / name.replace('native-recording', 'native-source'), source) as handle:
            yield source, handle

    def _exact_event(self, event_id):
        if self.receipt is None or not isinstance(event_id, str) or event_id not in self.event_ids:
            raise ValueError('Exact event unavailable; import the native recording locally')
        if not hasattr(self, '_exact_event_indexes'):
            with self._open(self.directory / 'event-index.json') as handle:
                raw = handle.read(16 * 1024 * 1024 + 1)
            if (len(raw) > 16 * 1024 * 1024
                    or hashlib.sha256(raw).hexdigest() != self.receipt.get('event_index_sha256')):
                raise ValueError('Exact event index unavailable or changed')
            event_index = json.loads(raw)
            # Optional private physical offsets never grant access on their own.
            # Every reconstructed line must still match the legacy logical index
            # authenticated by the package receipt.
            physical_index = None
            if self._artex:
                try:
                    with self._open(self.directory / 'bundle' / EVENT_STORAGE_INDEX) as handle:
                        storage_index = handle.read(16 * 1024 * 1024 + 1)
                except ValueError:
                    pass  # Legacy imports have no separate physical index.
                else:
                    if len(storage_index) > 16 * 1024 * 1024:
                        raise ValueError('Exact event storage index unavailable or changed')
                    storage_index = json.loads(storage_index)
                    if not isinstance(storage_index, dict):
                        raise ValueError('Exact event storage index unavailable or changed')
                    physical_index = storage_index
            self._exact_event_indexes = (event_index, physical_index)
        event_index, physical_index = self._exact_event_indexes
        row = event_index.get(event_id)
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError('Exact event index unavailable or changed')
        offset, logical_size, digest = row
        if type(logical_size) is not int or not 0 < logical_size <= MAX_FILE_BYTES * 4:
            raise ValueError('Exact event unavailable')
        size, reference = logical_size, []
        events_file = 'events.jsonl'
        if physical_index is not None:
            physical = physical_index.get(event_id)
            if not isinstance(physical, list) or len(physical) not in (2, 5, 6):
                raise ValueError('Exact event storage index unavailable or changed')
            offset, size, *reference = physical
            events_file = EVENT_STORAGE_FILE
        with self._open(self.directory / 'bundle' / events_file) as handle:
            if (type(offset) is not int or type(size) is not int
                    or not 0 <= offset <= os.fstat(handle.fileno()).st_size - size
                    or not 0 < size <= logical_size):
                raise ValueError('Exact event unavailable')
            handle.seek(offset)
            raw = handle.read(size)
        if len(raw) != size:
            raise ValueError('Exact event unavailable or changed')
        if len(reference) == 4:
            tag, row_offset, row_size, row_digest = reference
            if (tag != 'artex-llm-row-v1' or type(row_offset) is not int
                    or type(row_size) is not int or row_offset < 0
                    or not 0 < row_size <= MAX_FILE_BYTES
                    or not isinstance(row_digest, str)
                    or not re.fullmatch(r'[0-9a-f]{64}', row_digest)):
                raise ValueError('Exact event storage index unavailable or changed')
            from adapters.artex.importer import _json
            from adapters.artex.lazy_source import rehydrate_model_data
            stub = _json(raw)
            if (not isinstance(stub, dict) or stub.get('id') != event_id
                    or stub.get('kind') not in ('model.request', 'model.response')
                    or stub.get('data', False) is not None):
                raise ValueError('Exact event unavailable or changed')
            source_path = self.directory / 'bundle' / 'artifacts' / 'artex' / 'database' / 'llm_records.ndjson'
            with self._member_stream(source_path) as handle:
                member_size = handle.size if isinstance(handle, _RangeReader) else os.fstat(handle.fileno()).st_size
                if row_offset > member_size - row_size:
                    raise ValueError('Exact event unavailable or changed')
                handle.seek(row_offset)
                source_row = handle.read(row_size)
            if len(source_row) != row_size or hashlib.sha256(source_row).hexdigest() != row_digest:
                raise ValueError('Exact event unavailable or changed')
            decoded_row = _json(source_row)
            if not isinstance(decoded_row, dict):
                raise ValueError('Exact event unavailable or changed')
            stub['data'] = rehydrate_model_data(stub, decoded_row)
            raw = (json.dumps(stub, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
        elif reference:
            row_offset, row_size, replacement = reference
            if (any(type(value) is not int for value in reference) or row_offset < 0
                    or not 0 < row_size == logical_size - size + 4
                    or not len(SOURCE_ROW_FIELD) <= replacement <= size - 4
                    or raw[replacement - len(SOURCE_ROW_FIELD):replacement + 4] != SOURCE_ROW_PLACEHOLDER):
                raise ValueError('Exact event index unavailable or changed')
            with self._open(self.directory / 'bundle' / MODEL_ROWS_FILE) as handle:
                if row_offset > os.fstat(handle.fileno()).st_size - row_size:
                    raise ValueError('Exact event unavailable or changed')
                handle.seek(row_offset)
                source_row = handle.read(row_size)
            if len(source_row) != row_size:
                raise ValueError('Exact event unavailable or changed')
            raw = b''.join((raw[:replacement], source_row, raw[replacement + 4:]))
        if len(raw) != logical_size or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Exact event unavailable or changed')
        event = json.loads(raw)
        if event.get('id') != event_id:
            raise ValueError('Exact event unavailable or changed')
        return raw, event

    def exact_event(self, event_id):
        return self._exact_event(event_id)[0]

    def event_record(self, event_id):
        return self._exact_event(event_id)[1]

    def listing(self):
        result = []
        for key, row in self.allowed.items():
            available = True
            reason = None
            try:
                with self._verified(self._artifact_path(row), row):
                    pass
            except ValueError as exc:
                available, reason = False, str(exc)
            result.append(dict(row, artifact_id=key, name=PurePosixPath(row['path']).name,
                               available=available, reason=reason))
        return {'recording_id': self.fingerprint, 'artifacts': result}

    @contextmanager
    def download(self, key):
        if not isinstance(key, str) or key not in self.allowed:
            raise ValueError('Unknown artifact')
        row = self.allowed[key]
        with self._verified(self._artifact_path(row), row) as stream:
            yield row, stream

    def read(self, key):
        with self.download(key) as (row, stream):
            return row, stream.read()

    def preview(self, key):
        if not isinstance(key, str) or key not in self.allowed:
            raise ValueError('Unknown artifact')
        row = self.allowed[key]
        binary = False
        preview = b''
        decoder = codecs.getincrementaldecoder('utf-8')()
        with self._verified(self._artifact_path(row), row) as stream:
            while chunk := stream.read(PREVIEW_BYTES):
                if not preview:
                    preview = chunk
                try:
                    decoder.decode(chunk)
                except UnicodeError:
                    binary = True
                    break
                if b'\0' in chunk:
                    binary = True
                    break
            if not binary:
                try:
                    decoder.decode(b'', final=True)
                except UnicodeError:
                    binary = True
        return {'recording_id': self.fingerprint, 'name': PurePosixPath(row['path']).name,
                'bytes': row['bytes'], 'binary': binary,
                'text': '' if binary else preview.decode('utf-8', errors='ignore'),
                'truncated': not binary and row['bytes'] > PREVIEW_BYTES}
