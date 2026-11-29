"""Portable display packages. Attached source is data, never execution input."""
import json
import copy
from math import isfinite
from pathlib import Path

MAX_BYTES = 128 * 1024 * 1024
STANDALONE_ROWS = 5000
LOCAL_VIEWER_ROWS = 50000
MAX_NODES = 1_000_000
MAX_DEPTH = 48
MAX_TEXT = 32 * 1024 * 1024


class PortableCapacityError(ValueError):
    """A complete display package exceeds the portable container budget."""


def _recording_package(payload, attachments):
    return {'format': 'traceforge-recording', 'version': 1, 'payload': payload, 'attachments': attachments}


def write_recording(payload, destination, *, replay_scripts=(), attachments=(), local_viewer=False):
    if not isinstance(attachments, (list, tuple)):
        raise ValueError("attachments must be a list")
    if len(replay_scripts) + len(attachments) > 20:
        raise ValueError('at most 20 replay scripts may be attached')
    attachments = copy.deepcopy(list(attachments))
    for item in attachments:
        if (not isinstance(item, dict) or set(item) != {'name', 'language', 'text'}
                or not isinstance(item['name'], str) or not 1 <= len(item['name']) <= 180
                or item['language'] != 'python' or not isinstance(item['text'], str)
                or len(item['text'].encode('utf-8')) > 1024 * 1024):
            raise ValueError('invalid preserved Python attachment')
    for source in replay_scripts:
        path = Path(source)
        if path.suffix.lower() != '.py':
            raise ValueError('replay script attachments must be .py files')
        with path.open('rb') as handle:
            raw = handle.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('replay script attachment exceeds 1 MiB')
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError('replay script attachments must be UTF-8') from exc
        attachments.append({'name': path.name[:180], 'language': 'python', 'text': text})
    row_limit = LOCAL_VIEWER_ROWS if local_viewer else STANDALONE_ROWS
    for key, owner in [('messages', payload.get('flow', {})), ('actors', payload.get('flow', {})),
                       ('events', payload.get('bundle', {})), ('activities', payload.get('storyline', {})),
                       ('lanes', payload.get('storyline', {}))]:
        rows = owner.get(key)
        if not isinstance(rows, list) or len(rows) > row_limit:
            raise ValueError(f'portable recordings require flow data with at most {row_limit:,} rows per collection')
    package = _recording_package(payload, attachments)
    count = 0
    def check(value, depth=0):
        nonlocal count
        count += 1
        if count > MAX_NODES:
            raise PortableCapacityError('recording structure exceeds import limits')
        if depth > MAX_DEPTH:
            raise ValueError('recording structure exceeds import limits')
        if isinstance(value, str) and len(value) > MAX_TEXT:
            raise ValueError('recording text exceeds import limits')
        if isinstance(value, dict):
            for child in value.values():
                check(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check(child, depth + 1)
    check(package)
    data = json.dumps(package, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(data) > MAX_BYTES:
        raise PortableCapacityError('portable recording exceeds 128 MiB')
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as handle:
        handle.write(data)
    return path


def _validate_native_tree(package):
    """Bound all generated values before deciding if only capacity was exceeded."""
    count = 0
    canonical = True

    def text(value):
        if len(value) > MAX_TEXT:
            raise ValueError('recording text exceeds import limits')
        if not value.isascii():
            value.encode('utf-8')

    def visit(value, depth):
        nonlocal count, canonical
        count += 1
        if depth > MAX_DEPTH:
            raise ValueError('recording structure exceeds import limits')
        kind = type(value)
        if kind is dict:
            for key, child in value.items():
                if type(key) is str:
                    if not key.isascii() or len(key) > MAX_TEXT:
                        text(key)
                else:
                    canonical = False
                visit(child, depth + 1)
        elif kind is list or kind is tuple:
            canonical &= kind is list
            for child in value:
                visit(child, depth + 1)
        elif kind is str:
            if len(value) > MAX_TEXT or not value.isascii():
                text(value)
        elif kind is float:
            if not isfinite(value):
                raise ValueError('recording contains a non-JSON numeric value')
        elif kind is int:
            if value.bit_length() > 2048:
                # 2,048 bits fit below Python's minimum configurable limit.
                # For larger integers apply the same conversion as the encoder.
                str(value)
        elif value is not None and kind is not bool:
            canonical = False

    visit(package, 0)
    return count, canonical


def write_native_recording(payload, destination):
    """Write a locally generated v1 package and return its validated JSON value."""
    from analysis.explanation_workflow import validate_portable_package
    from core.bundle import read_json

    path = Path(destination)
    package = _recording_package(payload, [])
    count, canonical = _validate_native_tree(package)
    capacity_error = PortableCapacityError if canonical else ValueError
    if not canonical:
        raw = json.dumps(package, ensure_ascii=False, allow_nan=False)
        package = read_json(raw)
        count, _ = _validate_native_tree(package)
    validate_portable_package(package, local_viewer=True)
    if count > MAX_NODES:
        raise capacity_error('recording structure exceeds import limits')
    if canonical:
        raw = json.dumps(package, ensure_ascii=False, allow_nan=False)
    if len(raw) > MAX_BYTES:
        raise capacity_error('portable recording exceeds 128 MiB')
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('xb')
    try:
        with handle:
            written = 0
            for start in range(0, len(raw), 1024 * 1024):
                chunk = raw[start:start + 1024 * 1024].encode('utf-8')
                written += len(chunk)
                if written > MAX_BYTES:
                    raise capacity_error('portable recording exceeds 128 MiB')
                handle.write(chunk)
    except BaseException:
        path.unlink()
        raise
    return package
