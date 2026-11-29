"""New synthetic portable recording tests; no private captured evidence."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from analysis.explanation_workflow import load_portable
from tests.test_explanation_workflow import synthetic_bundle
from web.render import build_payload, render_timeline
from web.recording import PortableCapacityError, write_native_recording, write_recording


class RecordingTests(unittest.TestCase):
    def payload(self):
        bundle = {'manifest': {'agent': {'name': 'Synthetic'}, 'run_id': 'synthetic'}, 'events': [
            {'id': 'e', 'kind': 'observation', 'sequence': 0, 'timestamp': None,
             'data': {'content': '</script><script>throw Error("executed")</script>', 'number': 9007199254740993}}]}
        return build_payload(bundle, {})

    def test_preserves_evidence_and_attaches_script_without_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / 'replay.py'
            script.write_text('raise RuntimeError("must never execute")\n')
            write_recording(self.payload(), root / 'run.traceforge.json', replay_scripts=[script])
            data = json.loads((root / 'run.traceforge.json').read_text())
            self.assertEqual(data['format'], 'traceforge-recording')
            self.assertIn('9007199254740993', data['payload']['evidence_text']['e']['data'])
            self.assertEqual(data['attachments'][0]['text'], script.read_text())
            with self.assertRaises(FileExistsError):
                write_recording(self.payload(), root / 'run.traceforge.json')

    def test_limits_and_extension(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bad = root / 'bad.html'; bad.write_text('<script>bad</script>')
            with self.assertRaisesRegex(ValueError, '.py'):
                write_recording(self.payload(), root / 'out.json', replay_scripts=[bad])
            large = root / 'large.py'; large.write_bytes(b'x' * (1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, '1 MiB'):
                write_recording(self.payload(), root / 'out.json', replay_scripts=[large])
            payload = self.payload(); payload['flow']['messages'] *= 5001
            with self.assertRaisesRegex(ValueError, '5,000'):
                write_recording(payload, root / 'out.json')

    def test_timeline_packages_identical_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); payload = self.payload()
            render_timeline(payload['bundle'], {}, root / 'view.html', recording_output=root / 'run.json')
            package = json.loads((root / 'run.json').read_text())
            self.assertEqual(package['payload'], payload)
            html = (root / 'view.html').read_text()
            self.assertIn('open-recording', html)
            self.assertNotIn('</script><script>throw', html)

    def test_existing_html_does_not_leave_partial_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); html = root / 'existing.html'; html.write_text('keep')
            payload = self.payload()
            with self.assertRaises(FileExistsError):
                render_timeline(payload['bundle'], {}, html, recording_output=root / 'out.json')
            self.assertFalse((root / 'out.json').exists())
            self.assertEqual(html.read_text(), 'keep')
            with self.assertRaisesRegex(ValueError, 'different'):
                render_timeline(payload['bundle'], {}, root / 'same', recording_output=root / 'same')
            self.assertFalse((root / 'same').exists())

    def test_native_writer_preserves_v1_bytes_and_uses_json_equivalent_values(self):
        payload = build_payload(synthetic_bundle(), {})
        payload['custom_preserved'] = {'unicode': 'Évidence 検証', 'finite': 1e308,
                                       'precise': 9007199254740993}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = write_recording(payload, root / 'old.json', local_viewer=True)
            direct = root / 'native.json'
            with patch('core.bundle.read_json', side_effect=AssertionError('generated tree was reparsed')):
                package = write_native_recording(payload, direct)
            self.assertEqual(direct.read_bytes(), expected.read_bytes())
            self.assertEqual(package, load_portable(direct, local_viewer=True))

            payload['custom_preserved'] = {3: ('converted', 42)}
            expected = write_recording(payload, root / 'old-fallback.json', local_viewer=True)
            fallback = root / 'fallback.json'
            package = write_native_recording(payload, fallback)
            self.assertEqual(package['payload']['custom_preserved'], {'3': ['converted', 42]})
            self.assertEqual(fallback.read_bytes(), expected.read_bytes())
            self.assertEqual(package, load_portable(fallback, local_viewer=True))

            payload['custom_preserved']['3'] = 'duplicate key on conversion'
            invalid = root / 'invalid.json'
            with self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
                write_native_recording(payload, invalid)
            self.assertFalse(invalid.exists())

    def test_native_capacity_checks_still_reject_invalid_later_values(self):
        payload = build_payload(synthetic_bundle(), {})
        payload['overflow'] = [None] * 1000
        deep = []
        for _ in range(50):
            deep = [deep]
        with tempfile.TemporaryDirectory() as directory, patch('web.recording.MAX_NODES', 500):
            destination = Path(directory) / 'native.json'
            with self.assertRaises(PortableCapacityError):
                write_native_recording(payload, destination)
            for value in (deep, float('inf'), float('nan'), '\ud800', object()):
                with self.subTest(value=type(value)):
                    payload['later'] = value
                    with self.assertRaises((TypeError, ValueError)) as caught:
                        write_native_recording(payload, destination)
                    self.assertNotIsInstance(caught.exception, PortableCapacityError)
                    self.assertFalse(destination.exists())
            payload['later'] = 'x' * 4097
            with patch('web.recording.MAX_TEXT', 4096):
                with self.assertRaisesRegex(ValueError, 'text exceeds') as caught:
                    write_native_recording(payload, destination)
                self.assertNotIsInstance(caught.exception, PortableCapacityError)
            self.assertFalse(destination.exists())

    def test_native_multibyte_capacity_does_not_leave_a_partial_file(self):
        payload = build_payload(synthetic_bundle(), {})
        payload['custom_preserved'] = 'é' * 2000
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = write_recording(payload, root / 'normal.json', local_viewer=True)
            destination = root / 'native.json'
            with patch('web.recording.MAX_BYTES', source.stat().st_size - 1):
                with self.assertRaises(PortableCapacityError):
                    write_native_recording(payload, destination)
            self.assertFalse(destination.exists())
