"""Optional loopback-only description service. Recorded material stays inert."""
import copy
import datetime
import hmac
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

from analysis.explanation_workflow import load_portable, refresh_flow
from analysis.explanations import build_explanation_request, validate_explanations, recording_fingerprint, select_message_ids, validate_request_references
from analysis.explanation_provider import generate, validate_endpoint, ProviderError
from analysis.explanation_profiles import profile_for, redact
from analysis.explanation_store import AnnotationStore
from analysis.explanation_handoff import (
    HandoffError, MAX_HANDOFF_BYTES, export_request_set, import_response_set,
    offline_active, offline_cancel, offline_claim, offline_fail, offline_pending, offline_renew,
    offline_retry, offline_start, offline_status,
)
from web.recording import MAX_BYTES
from web.branding import embed_brand_assets
from web.theme import apply_default_flow_theme
from core.bundle import read_json
from adapters.registry import source_identity
from web.viewer_import import PreparedNative, ValidatedPortable, _open_source, import_stream, import_upload, import_telemetry_upload, MAX_UPLOAD_BODY
from web.sharing import prepare_share
from web.artifacts import ArtifactStore
from web.paged_recording import PAGE_SIZE, DiskPagedRecording


class ExplanationService:
    def __init__(self, recording, state_dir, provider=generate):
        self.state_dir = Path(state_dir)
        self.store = AnnotationStore(state_dir)
        self.provider = provider
        self.lock = threading.RLock()
        self.index_state = 'ready'
        self.preview_id = None
        self._progress_lock = threading.Lock()
        self._import_progress = {}
        self.token = secrets.token_urlsafe(32)
        self.worker_token = secrets.token_urlsafe(32)
        self.viewer_session_id = None
        self.offline_worker_kind = None
        self.offline_worker_notice = None
        self.offline_request_cache = None
        self.offline_worker_wake = threading.Event()
        self.cancelled = threading.Event()
        self.config = None
        self.pending = []
        self.status = {'state': 'idle', 'completed': 0, 'total': 0, 'failed': 0, 'error': None,
                       'provider': None, 'model': None}
        self._activate(recording if isinstance(recording, (PreparedNative, ValidatedPortable)) else load_portable(recording, local_viewer=True))

    def _activate(self, package, imported=False):
        native = isinstance(package, PreparedNative)
        pending = getattr(package, 'pending', None)
        sparse = getattr(package, 'cache_hit', False)
        payload = dict(package['payload']) if native else refresh_flow(package['payload'])
        candidate = dict(package, payload=payload, attachments=copy.deepcopy(package['attachments']))
        bundle, flow = payload['bundle'], payload['flow']
        fingerprint = package.fingerprint if native else recording_fingerprint(bundle)
        original = candidate['payload'].get('explanations')
        if original is not None:
            original = validate_explanations(bundle, flow, original)
        document = None
        if sparse:
            document = self.store.load_indexed(package.projection, bundle['manifest'])
        elif pending is None:
            document = self.store.load(bundle, flow)
        if document is None and original is not None:
            document = self.store.seed(bundle, flow, original)
        if document is not None:
            candidate['payload']['explanations'] = document
        paging = None
        snapshot_file = None
        exportable = not native or package.portable
        if native and package.projection is not None:
            paging = package.projection
        elif len(bundle['events']) > PAGE_SIZE:
            if exportable:
                paging = DiskPagedRecording.create_in(self.state_dir, candidate, fingerprint)
            else:
                paging = DiskPagedRecording(package.path)
                if paging.recording_id != fingerprint:
                    raise ValueError('Local recording index does not match this recording')
                paging.summary['portable_export_available'] = False
            if not native:
                # Preserve arbitrary existing portable data for full analysis;
                # normal paging needs only the index and the annotation overlay.
                raw = json.dumps(candidate, ensure_ascii=False, allow_nan=False).encode('utf-8')
                path = paging.path.with_suffix('.analysis.json')
                path.write_bytes(raw)
                snapshot_file = (path, len(raw), hashlib.sha256(raw).digest())
                del raw
        binding_directory = None
        if sparse:
            binding_directory = package.path if package.path.is_dir() else package.path.parent
        artifacts = ArtifactStore(self.state_dir, bundle, fingerprint, binding_directory=binding_directory,
                                  receipt_hint=payload.get('native_source_receipt'))
        if sparse:
            artifacts.event_ids = package.projection.event_ids()
            if artifacts.receipt is None:
                raise ValueError('Cached recording has no matching original evidence binding')
        telemetry = payload.get('telemetry')
        telemetry_artifacts = (ArtifactStore(self.state_dir, telemetry['bundle'], telemetry['telemetry_fingerprint'])
                               if telemetry else None)
        if imported and exportable and not (native and package.projection is not None):
            destination = self.state_dir / fingerprint / 'recording.json'
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
                temp_path = Path(temp.name)
            try:
                if native:
                    shutil.copyfile(package.path, temp_path)
                else:
                    temp_path.write_text(json.dumps(package, ensure_ascii=False, allow_nan=False), encoding='utf-8')
                temp_path.replace(destination)
            finally:
                temp_path.unlink(missing_ok=True)
        # Switch the complete state only after the index and evidence bindings succeed.
        self._deferred_portable = native and package.projection is not None
        self._snapshot_file = snapshot_file
        self._cached_package = None if paging else candidate
        self._manifest = bundle['manifest']
        self._native_receipt = payload.get('native_source_receipt')
        self._annotations = payload.get('explanations')
        self.portable_export_available = exportable
        self.recording_id = fingerprint
        self.paging = paging
        self.artifacts = artifacts
        self.telemetry_artifacts = telemetry_artifacts
        self.telemetry_preview = None
        self.share_preview = None
        self.status.update(state='idle', completed=0, total=0, failed=0, error=None,
                           provider=None, model=None)

        self.preview_id = None
        self.index_state = 'verifying' if pending else 'ready'
        self.index_error = None
        if pending:
            threading.Thread(target=self._verify_native, args=(pending, fingerprint),
                             daemon=True, name='native-index-verification').start()

    def _verify_native(self, pending, preview_id):
        from web.native_cache import NativeCache
        operation = 'verify the source evidence'
        try:
            prepared, _ = pending.finalize()
            operation = 'save or reopen the verified page index'
            cached, _ = NativeCache(self.state_dir).publish(prepared, pending.source_receipt)
            with self.lock:
                if self.recording_id == preview_id:
                    self._activate(cached)
                    self.preview_id = preview_id
        except Exception:
            with self.lock:
                if self.recording_id == preview_id:
                    self.index_state = 'failed'
                    self.index_error = f'Could not {operation}. Reopen the original archive to retry.'

    def matches_recording(self, identity):
        return isinstance(identity, str) and identity in (self.recording_id, self.preview_id)

    def index_status(self):
        with self.lock:
            result = {'state': self.index_state, 'recording_id': self.recording_id,
                      'has_annotations': self._current_annotations() is not None}
            if self.index_state == 'failed':
                result['error'] = self.index_error
            return result

    def require_verified(self):
        if self.index_state != 'ready':
            raise ValueError(self.index_status().get('error', 'Source verification is in progress.'))

    @property
    def package(self):
        """Materialize the full analysis model only for an operation that needs it."""
        with self.lock:
            self.require_verified()
            if self._cached_package is None:
                if self._snapshot_file is not None:
                    path, size, digest = self._snapshot_file
                    with _open_source(path, size) as stream:
                        raw = stream.read(size + 1)
                    if len(raw) != size or hashlib.sha256(raw).digest() != digest:
                        raise ValueError('Local analysis snapshot has changed')
                    candidate = json.loads(raw)
                else:
                    from analysis.narrative import build_observed_timeline
                    from web.render import build_payload
                    bundle = self.paging.read_bundle(self._manifest)
                    if recording_fingerprint(bundle) != self.recording_id:
                        raise ValueError('Local recording index does not match this recording')
                    payload = build_payload(bundle, build_observed_timeline(bundle))
                    if self._native_receipt is not None:
                        payload['native_source_receipt'] = self._native_receipt
                    candidate = {'format': 'traceforge-recording', 'version': 1, 'payload': payload, 'attachments': []}
                if self._annotations is not None:
                    candidate['payload']['explanations'] = self._annotations
                if self._deferred_portable:
                    from web.recording import PortableCapacityError, write_native_recording
                    directory = self.state_dir / self.recording_id
                    directory.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=directory) as temporary:
                        staged = Path(temporary) / 'recording.json'
                        try:
                            write_native_recording(candidate['payload'], staged)
                        except PortableCapacityError:
                            self.portable_export_available = False
                            self.paging.summary['portable_export_available'] = False
                        else:
                            staged.replace(directory / 'recording.json')
                    self._deferred_portable = False
                self._cached_package = candidate
            return self._cached_package

    @package.setter
    def package(self, value):
        self.register(value)

    @property
    def bundle(self):
        return self.package['payload']['bundle']

    @property
    def flow(self):
        return self.package['payload']['flow']

    @property
    def source(self):
        return source_identity({'manifest': self._manifest})

    def _current_annotations(self):
        if self._cached_package is not None:
            return self._cached_package['payload'].get('explanations')
        return self._annotations

    @staticmethod
    def _model(value):
        if (not isinstance(value, str) or not value.strip() or len(value) > 200
                or any(ord(char) < 32 for char in value) or redact(value) != value):
            raise ValueError('invalid model label')
        return value

    def _next_request(self, ids, model, include_milestones=False, *, offline_review=False):
        size = min(20, len(ids))
        options = {}
        if include_milestones:
            options['include_milestones'] = True
        if offline_review:
            options['offline_review'] = True
        compact = self.bundle.get('manifest', {}).get('extensions', {}).get('native_source_evidence')
        if compact:
            options['recording_sha256'] = self.recording_id
            if self.artifacts.receipt:
                options['event_loader'] = self.artifacts.event_record
        while size:
            try:
                chosen = ids[:size]
                return chosen, build_explanation_request(self.bundle, self.flow, chosen, model=model, **options)
            except ValueError as exc:
                if 'exceeds 512000' not in str(exc) or size == 1:
                    raise
                size = max(1, size // 2)
        raise ValueError('no targets')

    def planned_requests(self, ids, model, include_milestones=False, *, offline_review=False):
        offset = 0
        while offset < len(ids):
            chosen, request = self._next_request(ids[offset:], model, include_milestones, offline_review=offline_review)
            yield chosen, request
            offset += len(chosen)

    def preview(self, config):
        with self.lock:
            model = self._model(config.get('model') or 'preview')
            ids = select_message_ids(self.bundle, self.flow, self.package['payload'].get('explanations'),
                scope=config.get('scope', 'missing'), start_ms=config.get('start_ms'), end_ms=config.get('end_ms'), include_milestones=config.get('include_milestones', False))
            sizes = [len(json.dumps(request, ensure_ascii=False).encode('utf-8'))
                     for _, request in self.planned_requests(ids, model, config.get('include_milestones', False))]
            return {'targets': len(ids), 'batches': len(sizes), 'request_bytes': sum(sizes),
                    'profile': profile_for(self.bundle).identity, 'recording_id': self.recording_id}

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.status)
            result['recording_id'] = self.recording_id
            result['profile'] = profile_for({'manifest': self._manifest}).identity
            result['source'] = self.source
            annotated = (self._current_annotations() or {}).get('annotations', [])
            result['coverage'] = {'annotated': len(annotated), 'total': self.paging.summary['counts']['messages'] if self.paging else len(self.flow['messages'])}
            return result

    def start(self, config, retry=False):
        with self.lock:
            if self.status['state'] == 'running':
                raise ValueError('generation already running')
            if offline_active(self):
                raise ValueError('cancel the active offline job before API generation')
            if retry:
                if not self.config or not self.pending:
                    raise ValueError('no failed or cancelled targets to retry')
                config = self.config
                ids = list(self.pending)
            else:
                if config.get('provider') != 'openai-compatible':
                    raise ValueError('unsupported provider')
                validate_endpoint(config.get('endpoint'))
                model = self._model(config.get('model'))
                label = config['endpoint'].rstrip('/')
                if len(label) > 200 or redact(label) != label or any(ord(char) < 32 for char in label):
                    raise ValueError('invalid gateway provenance label')
                key = config.get('api_key') or os.environ.get('TRACEFORGE_EXPLANATION_API_KEY', '')
                if not isinstance(key, str) or len(key) > 8192 or '\r' in key or '\n' in key:
                    raise ValueError('invalid API key')
                config = dict(config, api_key=key, provider_label=label)
                ids = select_message_ids(self.bundle, self.flow, self.package['payload'].get('explanations'),
                    scope=config.get('scope', 'missing'), start_ms=config.get('start_ms'), end_ms=config.get('end_ms'), include_milestones=config.get('include_milestones', False))
            # Validate every planned batch before the first potentially paid call,
            # retaining only one bounded request at a time.
            for _chosen, _request in self.planned_requests(ids, config['model'], config.get('include_milestones', False)):
                pass
            self.config = config
            self.pending = list(ids)
            self.cancelled.clear()
            self.status.update(state='running', completed=0, total=len(ids), failed=0, error=None,
                               provider=config['provider_label'], model=config['model'])
            threading.Thread(target=self._work, daemon=True).start()

    def _work(self):
        try:
            while self.pending and not self.cancelled.is_set():
                ids, request = self._next_request(self.pending, self.config['model'], self.config.get('include_milestones', False))
                document = self.provider(self.config['endpoint'], self.config['model'], self.config['api_key'], request)
                if not isinstance(document, dict) or not isinstance(document.get('annotations'), list):
                    raise ValueError('invalid provider document')
                received = [item.get('message_id') for item in document['annotations'] if isinstance(item, dict)]
                if len(received) != len(ids) or set(received) != set(ids):
                    raise ValueError('provider must return exactly the selected targets')
                profile = profile_for(self.bundle)
                provenance = {'method': 'provider-api', 'model': self.config['model'], 'provider': self.config['provider_label']}
                document = copy.deepcopy(document)
                document.update(version=2, profile=profile.identity, provenance=provenance)
                for item in document['annotations']:
                    item['provenance'] = dict(provenance, created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                              adapter_id=profile.adapter_id, profile_version=profile.version)
                document = validate_explanations(self.bundle, self.flow, document)
                validate_request_references(document, request)
                with self.lock:
                    merged = self.store.merge(self.bundle, self.flow, document)
                    self.package['payload']['explanations'] = merged
                    del self.pending[:len(ids)]
                    self.status['completed'] += len(ids)
            with self.lock:
                self.status['state'] = 'cancelled' if self.cancelled.is_set() else 'complete'
        except Exception as exc:
            with self.lock:
                error = str(exc) if isinstance(exc, ProviderError) else 'Provider descriptions failed structural validation or checkpoint persistence; retry explicitly.'
                self.status.update(state='failed', failed=len(self.pending), error=error)

    def register(self, package):
        with self.lock:
            if self.index_state == 'verifying':
                raise ValueError('Wait for source verification before opening another recording')
            if self.status['state'] == 'running':
                raise ValueError('cancel and wait before opening a recording')
            # Reuse the bounded portable validator, without trusting imported paths.
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'recording.json'
                source.write_text(json.dumps(package, allow_nan=False), encoding='utf-8')
                validated = load_portable(source, local_viewer=True)
            self._activate(validated, imported=True)
            self.pending = []
            self.config = None

    def preview_share(self, value):
        with self.lock:
            if value.get('recording_id') != self.recording_id:
                raise ValueError('recording changed; reload before continuing')
            if self.status['state'] == 'running':
                raise ValueError('generation running')
            # Retain at most one frozen derivative; a failed new preview expires it.
            self.share_preview = None
            result = prepare_share(self.package, {'custom_terms': value.get('custom_terms', [])})
            raw = json.dumps(result['package'], ensure_ascii=False, allow_nan=False).encode('utf-8')
            if len(raw) > MAX_BYTES:
                raise ValueError('sharing derivative exceeds size limit')
            preview_id = secrets.token_urlsafe(32)
            self.share_preview = {'id': preview_id, 'recording_id': self.recording_id,
                                  'expires': time.monotonic() + 15 * 60, 'raw': raw}
            text = raw.decode('utf-8')
            return {'preview_id': preview_id, 'recording_id': self.recording_id,
                    'report': result['report'], 'preview_text': text[:200000],
                    'truncated': len(text) > 200000}

    def export_share(self, value):
        with self.lock:
            preview = self.share_preview
            supplied = value.get('preview_id')
            if (value.get('recording_id') != self.recording_id or preview is None
                    or preview['recording_id'] != self.recording_id
                    or not isinstance(supplied, str) or not hmac.compare_digest(supplied, preview['id'])
                    or time.monotonic() >= preview['expires']):
                if preview is not None and time.monotonic() >= preview['expires']:
                    self.share_preview = None
                raise ValueError('sharing preview unavailable; preview and review again')
            return preview['raw']

    def import_native(self, value):
        with self.lock:
            if value.get('recording_id') != self.recording_id:
                raise ValueError('recording changed; reload before continuing')
            if self.index_state == 'verifying':
                raise ValueError('Wait for source verification before opening another recording')
            if self.status['state'] == 'running':
                raise ValueError('cancel and wait before opening a recording')
            package, _path = import_upload(value, self.state_dir)
            self._activate(package, imported=True)
            self.pending = []
            self.config = None

    @contextmanager
    def _track_import(self, import_id, length):
        if import_id is None:
            yield None
            return
        with self._progress_lock:
            if import_id in self._import_progress:
                raise ValueError('Import ID already in use')
            if len(self._import_progress) >= 32:
                finished = next((key for key, row in self._import_progress.items()
                                 if row['stage'] in ('ready', 'failed')), None)
                if finished is None:
                    raise ValueError('Too many imports in progress')
                del self._import_progress[finished]
            row = {'stage': 'receiving', 'received_bytes': 0, 'total_bytes': length}
            self._import_progress[import_id] = row

        def update(stage, received=None):
            with self._progress_lock:
                row['stage'] = stage
                if received is not None:
                    row['received_bytes'] = received

        try:
            yield update
        except BaseException:
            update('failed')
            raise
        else:
            update('ready')

    def import_progress(self, import_id):
        # Activation holds the recording lock while building the viewer index.
        # Progress readers need only the much shorter progress lock.
        with self._progress_lock:
            row = self._import_progress.get(import_id)
            return dict(row) if row is not None else None

    def import_native_stream(self, stream, length, filename, recording_id, *, import_id=None):
        with self.lock:
            if not self.matches_recording(recording_id):
                raise ValueError('recording changed; reload before continuing')
            if self.index_state == 'verifying':
                raise ValueError('Wait for source verification before opening another recording')
            if self.status['state'] == 'running':
                raise ValueError('cancel and wait before opening a recording')
        with self._track_import(import_id, length) as progress:
            package, _path = import_stream(stream, length, filename, self.state_dir, progress=progress)
            with self.lock:
                if not self.matches_recording(recording_id) or self.status['state'] == 'running' or self.index_state == 'verifying':
                    raise ValueError('recording changed or is busy; reopen the source')
                if progress:
                    progress('indexing')
                self._activate(package, imported=True)
                self.pending = []
                self.config = None
                return self.import_result()

    def import_result(self):
        return {'ok': True, 'recording_id': self.recording_id,
                'source': self.source, 'paged': self.paging is not None}

    def prepare_telemetry(self, value):
        from analysis.telemetry import build_telemetry_attachment, require_match_evidence
        with self.lock:
            self._telemetry_guard(value)
            self.telemetry_preview = None
            if source_identity(self.bundle)['adapter_id'] != 'artex':
                raise ValueError('telemetry requires an Artex primary recording')
            require_match_evidence(self.bundle)
            imported, _path = import_telemetry_upload(value, self.state_dir)
            candidate = copy.deepcopy(self.package)
            attachment = build_telemetry_attachment(self.bundle, imported['payload']['bundle'])
            candidate['payload']['telemetry'] = attachment
            candidate['payload'].pop('telemetry_views', None)
            candidate['payload'] = refresh_flow(candidate['payload'])
            raw = json.dumps(candidate, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if len(raw) > MAX_BYTES:
                raise ValueError('portable recording exceeds size limit')
            # Use the same validator as portable reopen before offering Apply.
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'candidate.json'
                source.write_bytes(raw)
                load_portable(source)
            preview_id = secrets.token_urlsafe(32)
            self.telemetry_preview = {'id': preview_id, 'recording_id': self.recording_id,
                                      'expires': time.monotonic() + 15 * 60, 'package': candidate,
                                      'base_digest': self._package_digest()}
            return {'preview_id': preview_id, 'recording_id': self.recording_id,
                    'summary': copy.deepcopy(attachment['summary']),
                    'replacing': 'telemetry' in self.package['payload']}

    def _package_digest(self):
        raw = json.dumps(self.package, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return hashlib.sha256(raw).hexdigest()

    def _telemetry_guard(self, value):
        if value.get('recording_id') != self.recording_id:
            raise ValueError('recording changed; reload before continuing')
        if self.status['state'] == 'running' or offline_active(self):
            raise ValueError('cancel generation before attaching telemetry')

    def apply_telemetry(self, value):
        with self.lock:
            self._telemetry_guard(value)
            preview = self.telemetry_preview
            supplied = value.get('preview_id')
            if (preview is None or preview['recording_id'] != self.recording_id
                    or not isinstance(supplied, str) or not hmac.compare_digest(supplied, preview['id'])
                    or time.monotonic() >= preview['expires']
                    or preview['base_digest'] != self._package_digest()):
                raise ValueError('telemetry preview unavailable; prepare again')
            self._activate(preview['package'], imported=True)

    def cancel_telemetry(self, value):
        with self.lock:
            self._telemetry_guard(value)
            preview = self.telemetry_preview
            if preview is not None and value.get('preview_id') == preview['id']:
                self.telemetry_preview = None

    def artifact_store(self, artifact_id):
        if self.telemetry_artifacts is not None and artifact_id in self.telemetry_artifacts.allowed:
            return self.telemetry_artifacts
        return self.artifacts

    def artifact_preview(self, artifact_id):
        result = self.artifact_store(artifact_id).preview(artifact_id)
        result['recording_id'] = self.recording_id
        return result

    def artifact_listing(self):
        result = self.artifacts.listing()
        if self.telemetry_artifacts is not None:
            for row in self.telemetry_artifacts.listing()['artifacts']:
                result['artifacts'].append(dict(row, evidence_source='telemetry'))
        return result

    # Compatibility for callers using the pre-multi-adapter service method.
    def import_artex(self, value):
        return self.import_native(value)

    def attachments(self, attachments):
        with self.lock:
            if self.status['state'] == 'running':
                raise ValueError('generation running')
            if not isinstance(attachments, list) or len(attachments) > 20:
                raise ValueError('expected at most 20 inert attachments')
            for item in attachments:
                if (not isinstance(item, dict) or set(item) != {'name', 'language', 'text'}
                        or not isinstance(item['name'], str) or not 1 <= len(item['name']) <= 180
                        or item['language'] != 'python' or not isinstance(item['text'], str)
                        or len(item['text'].encode('utf-8')) > 1024 * 1024):
                    raise ValueError('invalid inert Python attachment')
            candidate = copy.deepcopy(self.package)
            candidate['attachments'] = copy.deepcopy(attachments)
            if len(json.dumps(candidate, ensure_ascii=False, allow_nan=False).encode('utf-8')) > MAX_BYTES:
                raise ValueError('portable recording exceeds size limit')
            destination = self.state_dir / self.recording_id / 'recording.json'
            if destination.exists():
                temp = destination.with_suffix('.tmp')
                temp.write_text(json.dumps(candidate, ensure_ascii=False, allow_nan=False), encoding='utf-8')
                temp.replace(destination)
            self._cached_package = candidate

    def viewer_snapshot(self, *, full=False):
        with self.lock:
            # Published evidence stays immutable. Annotation updates replace
            # the document on the payload, so capture its current reference.
            if self.paging and not full:
                return self.recording_id, self.paging, {'payload': {'explanations': self._current_annotations()}}
            payload = dict(self.package['payload'])
            return self.recording_id, self.paging, dict(self.package, payload=payload)

    def viewer(self, *, full=False, encoded=False):
        with self.lock:
            full = bool(full and self.paging and self.paging.summary['full_view_available'])
            identity, paging, package = self.viewer_snapshot(full=full)
            provisional = self.index_state != 'ready'
        if paging is None or full:
            return package
        return self._viewer_packet(paging, package, identity, 1, None, provisional, encoded)

    @staticmethod
    def _viewer_packet(paging, package, identity, page, target, provisional, encoded):
        if (encoded and not provisional and isinstance(paging, DiskPagedRecording)
                and not package['payload'].get('explanations')):
            raw = paging.wire_page(identity, page, target)
            if raw is not None:
                return raw
        packet = paging.view(package, page, target)
        packet['paging']['recording_id'] = identity
        if provisional:
            packet['paging']['verification_pending'] = True
        return packet

    def viewer_page(self, query, *, encoded=False):
        with self.lock:
            ids = query.pop('recording_id', [])
            if len(ids) != 1 or not self.matches_recording(ids[0]):
                raise ValueError('Recording changed; reload the local viewer')
            _, paging, package = self.viewer_snapshot()
            provisional = self.index_state != 'ready'
        if paging is None:
            raise LookupError('This recording is available in a single view')
        if len(query) != 1:
            raise ValueError('Choose one page, event ID, or elapsed time')
        key, values = next(iter(query.items()))
        if len(values) != 1 or not values[0]:
            raise ValueError('Choose one page, event ID, or elapsed time')
        target = None
        if key == 'page':
            page = int(values[0])
        elif key == 'event_id':
            page, target = paging.locate(event_id=values[0])
        elif key == 'elapsed_ms':
            page, target = paging.locate(elapsed_ms=float(values[0]))
        else:
            raise ValueError('Choose one page, event ID, or elapsed time')
        return self._viewer_packet(paging, package, ids[0], page, target, provisional, encoded)

    def html(self, *, full=False):
        assets = Path(__file__).resolve().parents[1] / 'web'
        viewer = self.viewer(full=full)
        paged = 'paging' in viewer
        data = json.dumps(viewer, ensure_ascii=paged, separators=(',', ':') if paged else None).encode('utf-8')
        del viewer
        for char, replacement in [(b'<', b'\\u003c'), (b'>', b'\\u003e'), (b'&', b'\\u0026'),
                                  ('\u2028'.encode(), b'\\u2028'), ('\u2029'.encode(), b'\\u2029')]:
            data = data.replace(char, replacement)
        template = (assets / 'flow.html').read_text().replace("connect-src 'none'", "connect-src 'self'")
        template = apply_default_flow_theme(template)
        template = embed_brand_assets(template)
        css = (assets / 'flow.css').read_text()
        scripts = []
        if paged:
            for name in ('paged_playback', 'paged_chat_layout', 'paged_relationships', 'paged_timeline', 'paged_viewer'):
                stylesheet = assets / (name + '.css')
                if stylesheet.is_file():
                    css += '\n' + stylesheet.read_text()
                script = assets / (name + '.js')
                if script.is_file():
                    scripts.append(script.read_text())
        scripts.append((assets / 'flow.js').read_text())
        template = template.replace('__TRACE_CSS__', css)
        template = template.replace('__TRACE_JS__', '\n'.join(scripts))
        prefix, suffix = template.encode('utf-8').split(b'__TRACE_DATA__', 1)
        return b''.join((prefix, data, suffix))


def make_server(service, port=0):
    def import_id_from_query(query):
        fields = parse_qs(query, keep_blank_values=True, max_num_fields=1)
        if set(fields) != {'import_id'}:
            raise ValueError('Invalid import ID')
        key = fields['import_id'][0]
        parsed = uuid.UUID(key)
        if parsed.version != 4 or str(parsed) != key:
            raise ValueError('Invalid import ID')
        return key

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, value, content_type='application/json', download=False):
            raw = value if isinstance(value, bytes) else json.dumps(value, allow_nan=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            if download:
                self.send_header('Content-Disposition', 'attachment; filename="artifact.bin"')
                self.send_header('X-TraceForge-Recording-Id', service.recording_id)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(raw)

        def stream_download(self, stream, size, name, *, recording_id=None):
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', 'attachment; filename="' + name + '"')
            self.send_header('X-TraceForge-Recording-Id', recording_id or service.recording_id)
            self.send_header('Content-Length', str(size))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            try:
                shutil.copyfileobj(stream, self.wfile, length=1024 * 1024)
            except (OSError, TimeoutError):
                self.close_connection = True

        def allowed(self, write=False):
            hosts = {'127.0.0.1:' + str(self.server.server_port), 'localhost:' + str(self.server.server_port)}
            host = self.headers.get('Host', '')
            if host not in hosts:
                return False
            origin = self.headers.get('Origin')
            if origin is not None and origin != 'http://' + host:
                return False
            if self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
                return False
            if write:
                expected = service.worker_token if self.path.startswith('/api/offline-worker/') else service.token
                supplied = self.headers.get('X-TraceForge-Token', '')
                return origin == 'http://' + host and supplied.isascii() and hmac.compare_digest(supplied, expected)
            return True

        def do_GET(self):
            require_worker = self.path.startswith('/api/offline-worker/')
            if not self.allowed(write=require_worker):
                return self.reply(403, {'error': 'same-origin access required'})
            if self.path == '/?view=full' and service.index_state != 'ready':
                return self.reply(409, service.index_status())
            if self.path in ('/', '/?view=full', '/?opening=import'):
                return self.reply(200, service.html(full=self.path == '/?view=full'), 'text/html; charset=utf-8')
            path, _, query_string = self.path.partition('?')
            if path == '/api/index-status':
                try:
                    query = parse_qs(query_string, keep_blank_values=True, max_num_fields=1)
                except ValueError:
                    query = {}
                with service.lock:
                    if set(query) != {'recording_id'} or not service.matches_recording(query['recording_id'][0]):
                        return self.reply(409, {'error': 'Recording changed; reload the local viewer'})
                    return self.reply(200, service.index_status())
            if path == '/api/import-progress':
                token = self.headers.get('X-TraceForge-Token', '')
                if not token.isascii() or not hmac.compare_digest(token, service.token):
                    return self.reply(403, {'error': 'same-origin token required'})
                try:
                    progress = service.import_progress(import_id_from_query(query_string))
                except ValueError:
                    return self.reply(400, {'error': 'Invalid import ID'})
                if progress is None:
                    return self.reply(404, {'error': 'Unknown import ID'})
                return self.reply(200, progress)
            if self.path == '/api/viewer':
                try:
                    return self.reply(200, service.viewer(encoded=True))
                except ValueError:
                    return self.reply(409, {'error': 'Local page index is unavailable. Reopen the recording.'})
            if path == '/api/viewer/page':
                try:
                    query = parse_qs(query_string, keep_blank_values=True, max_num_fields=2)
                    value = service.viewer_page(query, encoded=True)
                except LookupError as exc:
                    return self.reply(404, {'error': str(exc)})
                except ValueError as exc:
                    return self.reply(400, {'error': str(exc)})
                return self.reply(200, value)
            if path == '/api/viewer/export':
                try:
                    query = parse_qs(query_string, keep_blank_values=True, max_num_fields=1)
                except ValueError:
                    return self.reply(400, {'error': 'Invalid recording identity'})
                with service.lock:
                    if service.index_state != 'ready':
                        return self.reply(409, service.index_status())
                    if set(query) != {'recording_id'} or not service.matches_recording(query['recording_id'][0]):
                        return self.reply(400, {'error': 'Recording changed; reload the local viewer'})
                    if not service.portable_export_available:
                        return self.reply(413, {'error': 'This recording exceeds portable export limits.'})
                    recording_id, _, package = service.viewer_snapshot(full=True)
                    if not service.portable_export_available:
                        return self.reply(413, {'error': 'This recording exceeds portable export limits.'})
                with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as stream:
                    json.dump(package, stream, ensure_ascii=False, allow_nan=False)
                    stream.flush()
                    raw = stream.buffer
                    size = raw.tell()
                    if size > MAX_BYTES:
                        return self.reply(413, {'error': 'Recording export exceeds the 128 MiB package limit.'})
                    raw.seek(0)
                    return self.stream_download(raw, size, 'recording.agentstoryline.json',
                                                recording_id=recording_id)
            with service.lock:
                if service.index_state != 'ready' and self.path not in ('/api/session', '/api/source'):
                    return self.reply(409, service.index_status())
                if self.path == '/api/session':
                    value = {'service': 'traceforge-explanations', 'token': service.token,
                             'recording_id': service.recording_id, 'source': service.source, 'busy': service.status['state'] == 'running'}
                    from web.viewer_import import indexed_tar_enabled, INDEXED_TAR_BYTES
                    if indexed_tar_enabled('source.tar'):
                        value.update(indexed_tar_limit_mib=INDEXED_TAR_BYTES // (1024 * 1024),
                                     preview_id=service.preview_id, index_state=service.index_state)
                elif self.path == '/api/source':
                    value = service.source
                elif self.path in ('/api/offline-status', '/api/offline-worker/status'):
                    value = offline_status(service)
                    if require_worker:
                        value['run_id'] = service._manifest['run_id']
                elif self.path == '/api/offline-pending':
                    if not self.allowed(write=True):
                        return self.reply(403, {'error': 'same-origin token required'})
                    value = offline_pending(service)
                    if value is None:
                        return self.reply(404, {'error': 'No waiting offline job'})
                elif self.path == '/api/status':
                    value = service.snapshot()
                elif self.path in ('/api/export', '/api/recording'):
                    if not service.portable_export_available:
                        return self.reply(413, {'error': 'This recording exceeds portable export limits.'})
                    package = service.package
                    if not service.portable_export_available:
                        return self.reply(413, {'error': 'This recording exceeds portable export limits.'})
                    value = copy.deepcopy(package)
                elif self.path == '/api/annotations':
                    value = {'explanations': copy.deepcopy(service._current_annotations()), 'recording_id': service.recording_id}
                elif self.path == '/api/history':
                    try:
                        value = service.store.history(service.bundle, service.flow)
                    except Exception:
                        return self.reply(400, {'error': 'Annotation history unavailable'})
                else:
                    return self.reply(404, {'error': 'not found'})
            return self.reply(200, value)

        def do_POST(self):
            self.connection.settimeout(30)
            if not self.allowed(write=True):
                return self.reply(403, {'error': 'same-origin token required'})
            try:
                length = int(self.headers.get('Content-Length', '-1'))
                path, has_query, query = self.path.partition('?')
                if path == '/api/import-native' and self.headers.get_content_type() == 'application/octet-stream':
                    if self.headers.get('Transfer-Encoding'):
                        raise ValueError('invalid request size')
                    filename = unquote(self.headers.get('X-TraceForge-Filename', ''), errors='strict')
                    return self.reply(200, service.import_native_stream(
                        self.rfile, length, filename, self.headers.get('X-TraceForge-Recording-Id'),
                        import_id=import_id_from_query(query) if has_query else None))
                limits = {'/api/import-native': MAX_UPLOAD_BODY, '/api/import-artex': MAX_UPLOAD_BODY,
                          '/api/telemetry-prepare': MAX_UPLOAD_BODY,
                          '/api/share-preview': 128 * 1024, '/api/share-export': 4096,
                          '/api/offline-worker/claim': 4096, '/api/offline-worker/renew': 4096,
                          '/api/offline-worker/fail': 4096,
                          '/api/offline-worker/submit': MAX_HANDOFF_BYTES * 2 + 4096}
                limit = limits.get(self.path, MAX_BYTES * 2 + 1024)
                if not 0 <= length <= limit or self.headers.get('Transfer-Encoding'):
                    raise ValueError('invalid request size')
                if self.headers.get_content_type() != 'application/json':
                    raise ValueError('JSON required')
                value = json.loads(self.rfile.read(length))
                if not isinstance(value, dict):
                    raise ValueError('object required')
                with service.lock:
                    can_replace = self.path in ('/api/recording', '/api/import-native', '/api/import-artex')
                    if service.index_state != 'ready' and not (can_replace and service.index_state == 'failed'):
                        return self.reply(409, service.index_status())
                    if self.path != '/api/recording' and not service.matches_recording(value.get('recording_id')):
                        if self.path.startswith('/api/offline-'):
                            raise HandoffError('Offline handoff recording changed; reload before continuing.')
                        raise ValueError('recording changed; reload before continuing')
                    if service.preview_id and value.get('recording_id') == service.preview_id:
                        value['recording_id'] = service.recording_id
                    if self.path == '/api/recording':
                        service.register(read_json(value['recording_json']) if 'recording_json' in value else value['package'])
                        return self.reply(200, service.import_result())
                    elif self.path == '/api/artifacts':
                        return self.reply(200, service.artifact_listing())
                    elif self.path == '/api/artifact-preview':
                        return self.reply(200, service.artifact_preview(value.get('artifact_id')))
                    elif self.path == '/api/artifact-download':
                        with service.artifact_store(value.get('artifact_id')).download(value.get('artifact_id')) as (row, stream):
                            return self.stream_download(stream, row['bytes'], 'artifact.bin')
                    elif self.path == '/api/native-evidence':
                        return self.reply(200, service.artifacts.source_status())
                    elif self.path == '/api/native-event':
                        raw = service.artifacts.exact_event(value.get('event_id'))
                        return self.reply(200, raw, 'text/plain; charset=utf-8')
                    elif self.path == '/api/native-download':
                        with service.artifacts.source_download() as (row, stream):
                            return self.stream_download(stream, row['bytes'], row['name'])
                    elif self.path == '/api/share-preview':
                        return self.reply(200, service.preview_share(value))
                    elif self.path == '/api/share-export':
                        return self.reply(200, service.export_share(value))
                    elif self.path in ('/api/import-native', '/api/import-artex'):
                        service.import_native(value)
                        return self.reply(200, service.import_result())
                    elif self.path == '/api/telemetry-prepare':
                        return self.reply(200, service.prepare_telemetry(value))
                    elif self.path == '/api/telemetry-apply':
                        service.apply_telemetry(value)
                    elif self.path == '/api/telemetry-cancel':
                        service.cancel_telemetry(value)
                    elif self.path == '/api/attachments':
                        service.attachments(value['attachments'])
                    elif self.path == '/api/offline-start':
                        return self.reply(200, offline_start(service, value))
                    elif self.path == '/api/offline-cancel':
                        return self.reply(200, offline_cancel(service, value))
                    elif self.path == '/api/offline-retry':
                        return self.reply(200, offline_retry(service, value))
                    elif self.path == '/api/offline-worker/claim':
                        return self.reply(200, offline_claim(service, value))
                    elif self.path == '/api/offline-worker/renew':
                        return self.reply(200, offline_renew(service, value))
                    elif self.path == '/api/offline-worker/fail':
                        return self.reply(200, offline_fail(service, value))
                    elif self.path == '/api/offline-worker/submit':
                        if not value.get('lease'):
                            raise HandoffError('An offline worker lease is required.')
                        result = import_response_set(service, value)
                        return self.reply(200, dict(result, job=offline_status(service)))
                    elif self.path == '/api/offline-request':
                        return self.reply(200, export_request_set(service, value))
                    elif self.path == '/api/offline-import':
                        return self.reply(200, import_response_set(service, value))
                    elif self.path == '/api/preview':
                        return self.reply(200, service.preview(value))
                    elif self.path == '/api/generate':
                        service.start(value)
                    elif self.path == '/api/retry':
                        service.start({}, retry=True)
                    elif self.path == '/api/cancel':
                        service.cancelled.set()
                    elif self.path == '/api/restore':
                        with service.lock:
                            if service.status['state'] == 'running' or offline_active(service):
                                raise ValueError('generation running')
                            service.package['payload']['explanations'] = service.store.restore(service.bundle, service.flow, value['revision'])
                    else:
                        return self.reply(404, {'error': 'not found'})
                    return self.reply(200, {'ok': True, 'recording_id': service.recording_id, 'source': service.source})
            except HandoffError as exc:
                return self.reply(400, {'error': str(exc)})
            except Exception:
                return self.reply(400, {'error': 'Invalid request or unavailable operation'})
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.explanation_service = service
    return server


def serve(recording, state_dir, port=0, *, offline_worker=None, codex_thread=None):
    from analysis.explanation_jobs import connect_worker, register_viewer

    service = recording if isinstance(recording, ExplanationService) else ExplanationService(recording, state_dir)
    server = make_server(service, port)
    worker = None
    try:
        with register_viewer(server):
            worker = connect_worker(service, offline_worker, codex_thread)
            if service.offline_worker_notice:
                print(service.offline_worker_notice, flush=True)
            print(f'AgentStoryline viewer: http://127.0.0.1:{server.server_port}/', flush=True)
            print('Press Ctrl-C to stop. Generation requires an explicit browser action.', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        service.cancelled.set()
    finally:
        if worker:
            worker.close()
        server.server_close()
