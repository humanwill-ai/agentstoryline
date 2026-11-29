"""Disk-backed normalization for plain native v3 archives.

Only the current streamed model row is decoded. The sink receives full model
records before their bodies are replaced with caller-provided presentation data.
Public imports retain their existing eager contract.
"""
from pathlib import Path, PurePosixPath
import hashlib
import json
import shutil
import os
import stat
import tarfile

from . import importer as imp
from core.indexed_limits import MAX_INDEXED_TAR_BYTES

MEMBER_RANGE_FILE = 'artex-member-range.json'


def import_artex_lazy_for_viewer(source, destination, model_event_sink, *,
                                 max_archive_bytes=None, max_stream_bytes=None, manifest_kind=None):
    """Normalize a v3 plain tar into a new local artifact directory.

    Return ``None`` for unsupported formats without creating destination. The
    sink must persist exact model data before returning its bounded replacement.
    Explicit limits may widen only the plain tar and designated regular LLM
    stream to the supported indexed ceiling. All other headers, members, and each decoded
    NDJSON line retain the 64 MiB ceiling; public importer defaults are unchanged.
    Event sequence numbers are finalized after the sink runs; exact readers must
    use the final event envelope with the sink's stored data.
    """
    archive_limit = imp.MAX_FILE_BYTES if max_archive_bytes is None else max_archive_bytes
    stream_limit = imp.MAX_FILE_BYTES if max_stream_bytes is None else max_stream_bytes
    if (type(archive_limit) is not int or type(stream_limit) is not int
            or not imp.MAX_FILE_BYTES <= archive_limit <= MAX_INDEXED_TAR_BYTES
            or not imp.MAX_FILE_BYTES <= stream_limit <= archive_limit):
        raise ValueError('invalid explicit lazy archive limits')

    class TarInfo(tarfile.TarInfo):
        @classmethod
        def frombuf(cls, buf, encoding, errors):
            item = super().frombuf(buf, encoding, errors)
            limit = stream_limit if item.isfile() and item.name == imp.STREAM_PATH else imp.MAX_FILE_BYTES
            if item.size < 0 or item.size > limit:
                raise imp.ArtexImportError('archive header exceeds member byte limit')
            return item

    source, destination = Path(source).absolute(), Path(destination).absolute()
    if not source.name.endswith('.tar'):
        return None
    # Manifest-only probing is bounded and does not load the LLM member.
    current = source
    while current != current.parent:
        if current.is_symlink():
            raise imp.ArtexImportError('source symlinks are unsupported')
        current = current.parent
    try:
        probe_fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(probe_fd, 'rb') as probe_stream:
            probe_info = os.fstat(probe_stream.fileno())
            if not stat.S_ISREG(probe_info.st_mode) or probe_info.st_size > archive_limit:
                raise imp.ArtexImportError('source must be a bounded regular file')
            # This is a bounded plain file. Seek past data while probing headers.
            # The extraction pass still checks every member and hashes its bytes.
            with tarfile.open(fileobj=probe_stream, mode='r:', tarinfo=TarInfo) as probe:
                manifest_raw, llm_size = None, 0
                for probe_index, member in enumerate(probe):
                    if probe_index >= imp.MAX_ARCHIVE_MEMBERS:
                        raise imp.ArtexImportError('archive exceeds member limit')
                    if member.name == 'manifest.json' and member.isfile():
                        manifest_raw = probe.extractfile(member).read(imp.MAX_FILE_BYTES + 1)
                    if member.name == imp.STREAM_PATH:
                        llm_size = member.size
                if manifest_raw is None or llm_size <= 8 * 1024 * 1024:
                    return None
                snapshot = imp._json(manifest_raw)
    except (OSError, tarfile.TarError) as exc:
        raise imp.ArtexImportError('cannot read source archive') from exc
    if manifest_kind is not None and manifest_kind(snapshot) != 'artex':
        return None
    if not isinstance(snapshot, dict) or type(snapshot.get('format_version')) is not int or snapshot.get('format_version') != 3:
        return None
    if snapshot.get('streamed_tables') != {'llm_records': imp.STREAM_PATH}:
        return None
    tables = snapshot.get('tables')
    if not isinstance(tables, dict) or any(not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows) for rows in tables.values()):
        raise imp.ArtexImportError('snapshot tables must contain arrays of row objects')
    if tables.get('llm_records'):
        raise imp.ArtexImportError('invalid or ambiguous LLM stream declaration')
    # _read validates symlink ancestry and regular files, but would materialize
    # the tar; perform its checks against the descriptor instead.
    current = source
    while current != current.parent:
        if current.is_symlink():
            raise imp.ArtexImportError('source symlinks are unsupported')
        current = current.parent
    descriptor = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    inventory = []
    try:
        destination.mkdir(parents=True, exist_ok=False)
    except BaseException:
        os.close(descriptor)
        raise
    try:
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > archive_limit:
                raise imp.ArtexImportError('source must be a bounded regular file')
            bounded = imp._BoundedArchiveStream(stream)
            bounded.remaining = max(imp.MAX_ARCHIVE_BYTES, archive_limit)
            names, total = set(), 0
            with tarfile.open(fileobj=bounded, mode='r|', tarinfo=TarInfo) as archive:
                for index, member in enumerate(archive):
                    name = member.name.rstrip('/')
                    parts = PurePosixPath(name).parts
                    if (index >= imp.MAX_ARCHIVE_MEMBERS or not parts or name.startswith('/') or '..' in parts or '\\' in name or not (member.isfile() or member.isdir())):
                        raise imp.ArtexImportError('unsafe, duplicate, or unsupported archive member')
                    name = PurePosixPath(name).as_posix()
                    if name in names:
                        raise imp.ArtexImportError('duplicate normalized archive member')
                    names.add(name)
                    total += member.size
                    member_limit = stream_limit if name == imp.STREAM_PATH else imp.MAX_FILE_BYTES
                    if member.size < 0 or member.size > member_limit or total > max(imp.MAX_ARCHIVE_BYTES, archive_limit):
                        raise imp.ArtexImportError('archive exceeds import size limits')
                    if not member.isfile():
                        continue
                    target = destination / 'artifacts' / 'artex' / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    digest, size = hashlib.sha256(), 0
                    with archive.extractfile(member) as content, target.open('xb') as output:
                        while chunk := content.read(64 * 1024):
                            size += len(chunk)
                            digest.update(chunk)
                            output.write(chunk)
                    inventory.append({'path': name, 'bytes': size, 'sha256': digest.hexdigest()})
                    if name == imp.STREAM_PATH:
                        (destination / MEMBER_RANGE_FILE).write_text(json.dumps({'version': 1, 'offset': member.offset_data, 'bytes': size, 'sha256': digest.hexdigest()}), encoding='utf-8')
        root = destination / 'artifacts' / 'artex'
        # Detect replacement between probe and spool before interpreting rows.
        if imp._json(imp._read(root / 'manifest.json')) != snapshot:
            raise imp.ArtexImportError('source manifest changed during import')
        if not (root / imp.STREAM_PATH).is_file():
            raise imp.ArtexImportError('declared LLM stream missing from archive')
        files = {entry['path']: imp._read(root / entry['path']) for entry in inventory
                 if entry['path'] == imp.TRAFFIC_PATH or
                 (entry['path'].startswith('files/transcripts/') and entry['path'].endswith('.jsonl'))}
        traffic_count = imp._traffic_count(files, tables)
        counts = snapshot.get('data_counts', {})
        if not isinstance(counts, dict):
            raise imp.ArtexImportError('invalid data_counts')
        references = {}
        class Rows:
            count = 0
            def __iter__(self):
                with (root / imp.STREAM_PATH).open('rb') as lines:
                    offset = 0
                    for number in range(1, imp.MAX_ROWS + 2):
                        line = lines.readline(imp.MAX_FILE_BYTES + 1)
                        if not line:
                            break
                        if len(line) > imp.MAX_FILE_BYTES:
                            raise imp.ArtexImportError('LLM stream row exceeds byte limit')
                        start = offset
                        offset += len(line)
                        if number > imp.MAX_ROWS:
                            raise imp.ArtexImportError('LLM stream exceeds processed line count limit')
                        if line.strip():
                            row = imp._json(line)
                            if not isinstance(row, dict):
                                raise imp.ArtexImportError('LLM stream must contain row objects')
                            self.count += 1
                            references[str(row.get('id'))] = (start, len(line), hashlib.sha256(line).hexdigest())
                            yield row
            def __bool__(self):
                return self.count != 0
        rows = Rows()
        artifacts = [{'path': 'artifacts/artex/' + item['path'], 'sha256': item['sha256']} for item in sorted(inventory, key=lambda item: (item['path'] != 'manifest.json', item['path']))]
        bundle = imp._convert(snapshot, rows, artifacts, files, model_event_sink=lambda event: model_event_sink(event, references[str(event['data']['source_id'])]), archive_inventory=sorted(inventory, key=lambda item: item['path']))
        if sum(map(len, tables.values())) + rows.count + traffic_count - len(tables.get('traffic', [])) > imp.MAX_ROWS:
            raise imp.ArtexImportError('export exceeds row count limit')
        for table, expected in counts.items():
            actual = rows.count if table == 'llm_records' else traffic_count if table == 'traffic' else len(tables.get(table, []))
            if type(expected) is not int or expected < 0 or actual != expected:
                raise imp.ArtexImportError(f'source row count mismatch: {table}')
        bundle['manifest']['source']['archive_inventory'] = sorted(inventory, key=lambda item: item['path'])
        if imp.TRAFFIC_PATH in files:
            bundle['manifest']['completeness']['gaps'].append('Archived traffic exchanges are checksum-preserved in traffic/traffic.json; they are not mapped to timeline events.')
        (destination / 'manifest.json').write_text(json.dumps(bundle['manifest'], indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')
        return bundle
    except BaseException as exc:
        shutil.rmtree(destination)
        if not isinstance(exc, (OSError, tarfile.TarError)):
            raise
        raise imp.ArtexImportError('cannot read source archive') from exc


def rehydrate_model_data(event_stub, decoded_source_row):
    """Rebuild the exact ordered data mapping from one checksum-verified row."""
    row = decoded_source_row
    source_id = imp._identity(row.get('id'))
    gaps = set()
    is_request = event_stub['kind'] == 'model.request'
    field = 'request' if is_request else 'response'
    label = f'llm_records {source_id} {field}'
    body = imp._body(row.get(field + '_body'), gaps, label)
    capture = imp._recording_metadata(body, gaps, label)
    data = {'source_table': 'llm_records', 'source_id': row['id'], 'source_record': row,
            'timestamp_basis': 'row_persistence', field: body}
    if capture:
        data['recording_metadata'] = capture
    data['timestamp_basis'] = ('recorded_request_started_at' if is_request else 'recorded_response_ended_at') if capture and capture.get('started_at' if is_request else 'ended_at') else 'row_persistence'
    if not is_request and 'parent_id' not in event_stub:
        data['unresolved_request_event_id'] = f'artex.llm_records.{source_id}.request'
        data['correlation_basis'] = 'same_source_row_with_conflicting_mixed_timestamp_bases'
    return data


def finalize_artex_member_range(bundle_directory, source_receipt, *, max_source_bytes=None, max_member_bytes=None):
    """Replace the validated temporary model member with a private tar range.

    Call only after bundle validation, with the retained native-source.tar in
    the bundle's parent. The descriptor never changes the logical manifest.
    """
    source_limit = imp.MAX_FILE_BYTES if max_source_bytes is None else max_source_bytes
    member_limit = imp.MAX_FILE_BYTES if max_member_bytes is None else max_member_bytes
    if (type(source_limit) is not int or type(member_limit) is not int
            or not imp.MAX_FILE_BYTES <= source_limit <= MAX_INDEXED_TAR_BYTES
            or not imp.MAX_FILE_BYTES <= member_limit <= source_limit):
        raise ValueError('invalid explicit lazy archive limits')
    directory = Path(bundle_directory)
    descriptor_path = directory / MEMBER_RANGE_FILE
    value = imp._json(imp._read(descriptor_path))
    native = directory.parent / 'native-source.tar'
    source_hash = hashlib.sha256()
    source_bytes = 0
    def open_native():
        descriptor = os.open(native, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        stream = os.fdopen(descriptor, 'rb')
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > source_limit or info.st_size != source_receipt.get('bytes'):
            stream.close()
            raise imp.ArtexImportError('retained native source changed during import')
        return stream
    with open_native() as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b''):
            source_hash.update(chunk)
            source_bytes += len(chunk)
    if source_bytes != source_receipt.get('bytes') or source_hash.hexdigest() != source_receipt.get('sha256'):
        raise imp.ArtexImportError('retained native source changed during import')
    offset, size = value.get('offset'), value.get('bytes')
    if type(offset) is not int or type(size) is not int or not 0 <= offset <= source_bytes - size or not 0 < size <= member_limit:
        raise imp.ArtexImportError('invalid native member range')
    digest = hashlib.sha256()
    with open_native() as stream:
        stream.seek(offset)
        remaining = size
        while remaining:
            chunk = stream.read(min(remaining, 256 * 1024))
            if not chunk:
                raise imp.ArtexImportError('incomplete native member range')
            digest.update(chunk)
            remaining -= len(chunk)
    if digest.hexdigest() != value.get('sha256'):
        raise imp.ArtexImportError('retained native member changed during import')
    value['source_bytes'] = source_bytes
    value['source_sha256'] = source_hash.hexdigest()
    descriptor_path.write_text(json.dumps(value, separators=(',', ':')), encoding='utf-8')
    (directory / 'artifacts' / 'artex' / imp.STREAM_PATH).unlink()
