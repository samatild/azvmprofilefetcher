import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

import azurevmprofile as profile


class FetchMetadataTests(unittest.TestCase):
    def setUp(self):
        session_patch = patch.object(profile.requests, 'Session')
        self.addCleanup(session_patch.stop)
        session_class = session_patch.start()
        self.session = session_class.return_value.__enter__.return_value
        self.response = self.session.get.return_value
        self.response.status_code = 200
        self.response.json.return_value = {
            'compute': {
                'name': 'example-vm',
                'zone': '',
                'tagsList': [{'name': 'empty', 'value': ''}],
            },
            'network': {'interface': []},
        }

    def test_fetch_bypasses_proxies_bounds_wait_and_preserves_metadata(self):
        metadata = profile.fetch_vm_metadata()

        self.assertFalse(self.session.trust_env)
        self.session.get.assert_called_once_with(
            profile.IMDS_URL,
            headers={'Metadata': 'true'},
            timeout=(3.05, 10),
            allow_redirects=False,
        )
        self.assertEqual(metadata['compute']['name'], 'example-vm')
        self.assertEqual(metadata['compute']['zone'], 'N/A')
        self.assertEqual(
            metadata['compute']['tagsList'][0]['value'], 'N/A'
        )
        self.assertEqual(metadata['network']['interface'], [])

    def test_request_failures_have_actionable_messages(self):
        for error, message in [
            (requests.Timeout(), 'timed out'),
            (requests.ConnectionError(), 'Could not retrieve'),
            (requests.RequestException(), 'Could not retrieve'),
        ]:
            with self.subTest(error=type(error).__name__):
                self.session.get.side_effect = error
                with self.assertRaisesRegex(profile.MetadataError, message):
                    profile.fetch_vm_metadata()

    def test_non_success_statuses_do_not_parse_response_body(self):
        for status in (302, 400, 404, 429, 500):
            with self.subTest(status=status):
                self.response.status_code = status
                with self.assertRaisesRegex(
                    profile.MetadataError, f'HTTP {status}'
                ):
                    profile.fetch_vm_metadata()
        self.response.json.assert_not_called()

    def test_invalid_json_has_a_concise_error(self):
        self.response.json.side_effect = ValueError('invalid')
        with self.assertRaisesRegex(profile.MetadataError, 'invalid JSON'):
            profile.fetch_vm_metadata()

    def test_unexpected_json_structure_is_rejected(self):
        for payload in [
            None, [], {}, {'compute': {}, 'network': []},
            {'compute': '', 'network': {}},
        ]:
            with self.subTest(payload=payload):
                self.response.json.return_value = payload
                with self.assertRaisesRegex(
                    profile.MetadataError, 'unexpected metadata structure'
                ):
                    profile.fetch_vm_metadata()


class MainTests(unittest.TestCase):
    def setUp(self):
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.stdout))
        stack.enter_context(contextlib.redirect_stderr(self.stderr))
        fetch_patch = patch.object(profile, 'fetch_vm_metadata')
        self.fetch = stack.enter_context(fetch_patch)
        stack.enter_context(
            patch.object(profile, 'get_local_nvme_disks', return_value=[])
        )
        self.fetch.return_value = {
            'compute': {
                'name': 'example-vm',
                'physicalZone': 'example-az1',
                'userData': 'N/A',
                'storageProfile': {
                    'imageReference': {
                        'communityGalleryImageId': 'example-gallery-image',
                        'exactVersion': '1.2.3',
                    },
                },
            },
            'network': {},
        }
        self.addCleanup(profile.close_output_file)

    def test_console_output_includes_versioned_fields(self):
        self.assertEqual(profile.main([]), 0)
        output = self.stdout.getvalue()
        self.assertIn('example-vm', output)
        self.assertIn('example-az1', output)
        self.assertIn('example-gallery-image', output)
        self.assertIn('1.2.3', output)
        self.assertIn('\033[', output)
        self.assertEqual(self.stderr.getvalue(), '')

    def test_output_file_appends_plain_text_and_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'profile.txt'
            output.write_text('existing\n', encoding='utf-8')
            self.assertEqual(profile.main(['--output', str(output)]), 0)
            self.assertEqual(profile.main(['--output', str(output)]), 0)
            text = output.read_text(encoding='utf-8')
            self.assertTrue(text.startswith('existing\n'))
            self.assertEqual(text.count('name: example-vm\n'), 2)
            self.assertNotIn('\033[', text)
            self.assertIsNone(profile._output_file)
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertEqual(self.stderr.getvalue(), '')

    def test_console_color_is_restored_after_file_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'profile.txt'
            self.assertEqual(profile.main(['--output', str(output)]), 0)
            self.assertEqual(profile.main([]), 0)
        self.assertIn('\033[', self.stdout.getvalue())

    def test_metadata_failure_returns_nonzero_without_traceback(self):
        self.fetch.side_effect = profile.MetadataError(
            'IMDS returned HTTP 429.'
        )
        self.assertEqual(profile.main([]), 1)
        self.assertEqual(
            self.stderr.getvalue(), 'Error: IMDS returned HTTP 429.\n'
        )
        self.assertEqual(self.stdout.getvalue(), '')

    def test_output_open_failure_does_not_fetch_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'missing' / 'profile.txt'
            self.assertEqual(profile.main(['--output', str(output)]), 1)
        self.fetch.assert_not_called()
        self.assertIn('Could not write profile output', self.stderr.getvalue())
        self.assertNotIn('Traceback', self.stderr.getvalue())

    def test_output_write_and_close_failures_return_nonzero(self):
        for failing_operation in ('write', 'close'):
            with self.subTest(operation=failing_operation):
                self.stderr.seek(0)
                self.stderr.truncate()
                with patch('builtins.open') as open_file:
                    getattr(
                        open_file.return_value, failing_operation
                    ).side_effect = OSError('test output failure')
                    self.assertEqual(
                        profile.main(['--output', 'profile.txt']), 1
                    )
                    self.assertIn(
                        'Could not write profile output',
                        self.stderr.getvalue(),
                    )
                self.assertIsNone(profile._output_file)

    def test_failed_fetch_still_closes_output_file(self):
        self.fetch.side_effect = profile.MetadataError(
            'IMDS request timed out.'
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'profile.txt'
            self.assertEqual(profile.main(['--output', str(output)]), 1)
            self.assertIsNone(profile._output_file)
            self.assertEqual(output.read_text(encoding='utf-8'), '')


class ReportTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.stdout = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.stdout))
        stack.enter_context(patch.object(profile, 'USE_COLOR', False))
        self.nvme = stack.enter_context(
            patch.object(profile, 'get_local_nvme_disks', return_value=[])
        )

    def test_hides_empty_fields_and_sections_but_keeps_false_and_zero(self):
        profile.display_summary({
            'compute': {
                'name': 'example-vm',
                'zone': 'N/A',
                'priority': '',
                'tags': '   ',
                'tagsList': [],
                'userData': None,
                'plan': {'name': '', 'product': 'N/A', 'publisher': ''},
                'extendedLocation': {'type': '', 'name': ''},
                'hostGroup': {'id': ''},
                'host': {'id': ''},
                'publicKeys': [{'path': '', 'keyData': 'N/A'}],
                'additionalCapabilities': {'hibernationEnabled': 'false'},
                'osProfile': {'disablePasswordAuthentication': False},
                'platformFaultDomain': 0,
                'securityProfile': {
                    'securityType': '', 'secureBootEnabled': '',
                },
            },
            'network': {},
        })
        output = self.stdout.getvalue()
        for absent in (
            'zone:', 'priority:', 'tags:', 'tagsList:', 'userData:',
            'VM Plan', 'Extended Location', 'Host Group', '\nHost\n',
            'Public Key', 'Security ', 'VM Storage', 'VM Network', 'N/A',
        ):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, output)
        self.assertIn('hibernationEnabled: false\n', output)
        self.assertIn('disablePasswordAuthentication: False\n', output)
        self.assertIn('platformFaultDomain: 0\n', output)

    def test_fully_empty_report_does_not_print_headers_or_placeholders(self):
        profile.display_summary({
            'compute': {
                'tagsList': [{'name': '', 'value': 'N/A'}],
                'storageProfile': {
                    'osDisk': {},
                    'dataDisks': [{}],
                    'imageReference': {},
                },
            },
            'network': {
                'interface': [{
                    'macAddress': '',
                    'ipv4': {
                        'ipAddress': [{
                            'privateIpAddress': '', 'publicIpAddress': '',
                        }],
                        'subnet': [{'address': '', 'prefix': ''}],
                    },
                    'ipv6': {'ipAddress': [{'privateIpAddress': ''}]},
                }],
            },
        })
        self.assertEqual(self.stdout.getvalue(), '')

    def test_storage_labels_ade_and_separates_local_nvme(self):
        self.nvme.return_value = [('nvme1n1', 220 * 1024**3)]
        profile.display_summary({
            'compute': {
                'securityProfile': {'encryptionAtHost': 'true'},
                'storageProfile': {
                    'osDisk': {
                        'name': 'example-os',
                        'diskSizeGB': '5',
                        'encryptionSettings': {'enabled': 'false'},
                    },
                    'dataDisks': [{'name': 'example-data', 'lun': 0}],
                    'resourceDisk': {'size': '0'},
                },
            },
            'network': {},
        })
        output = self.stdout.getvalue()
        self.assertIn('ADE enabled: false', output)
        self.assertIn('Security encryptionAtHost: true\n', output)
        self.assertNotIn('Encryption: false', output)
        self.assertIn('Data Disk 1: example-data (LUN: 0)\n', output)
        self.assertIn(
            'IMDS Resource Disk Size (kB): 0 '
            '(does not rule out local NVMe temp disks)\n', output,
        )
        self.assertIn(
            'Local NVMe Temp Disk 1: nvme1n1 '
            '(Size: 220 GiB, Source: guest OS)\n', output,
        )
        self.assertNotIn('N/A', output)

    def test_network_hides_empty_public_ip_but_keeps_populated_addresses(self):
        profile.display_summary({
            'compute': {},
            'network': {
                'interface': [{
                    'ipv4': {
                        'ipAddress': [
                            {'privateIpAddress': '192.0.2.10'},
                            {
                                'privateIpAddress': '192.0.2.11',
                                'publicIpAddress': '198.51.100.10',
                            },
                            {'publicIpAddress': '198.51.100.11'},
                        ],
                        'subnet': [{'address': '0.0.0.0', 'prefix': 0}],
                    },
                }],
            },
        })
        output = self.stdout.getvalue()
        self.assertIn('  IPv4: 192.0.2.10\n', output)
        self.assertIn(
            '  IPv4: 192.0.2.11 (Public: 198.51.100.10)\n', output
        )
        self.assertIn('  IPv4: Public: 198.51.100.11\n', output)
        self.assertIn('  Subnet: 0.0.0.0/0\n', output)
        self.assertNotIn('MAC', output)
        self.assertNotIn('N/A', output)


class LocalNvmeTests(unittest.TestCase):
    def test_discovers_temp_nvme_and_skips_invalid_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, model, size in [
                ('nvme0n1', 'MSFT NVMe Accelerator v1.0', '10485760'),
                ('nvme1n1', 'Microsoft NVMe Direct Disk v2', '461373440'),
                ('nvme2n1', 'Microsoft NVMe Direct Disk', 'invalid'),
                ('nvme3n1', 'Microsoft NVMe Direct Disk', '0'),
            ]:
                device = root / name
                (device / 'device').mkdir(parents=True)
                (device / 'device' / 'model').write_text(model)
                (device / 'size').write_text(size)
            (root / 'nvme4n1').mkdir()
            with (
                patch.object(profile.sys, 'platform', 'linux'),
                patch.object(profile, 'Path', return_value=root),
            ):
                self.assertEqual(
                    profile.get_local_nvme_disks(),
                    [('nvme1n1', 220 * 1024**3)],
                )

    def test_unavailable_sysfs_does_not_fail_metadata_collection(self):
        with (
            patch.object(profile.sys, 'platform', 'linux'),
            patch.object(profile, 'Path') as root,
        ):
            root.return_value.glob.side_effect = PermissionError('unavailable')
            self.assertEqual(profile.get_local_nvme_disks(), [])

    def test_non_linux_does_not_attempt_sysfs_discovery(self):
        with (
            patch.object(profile.sys, 'platform', 'win32'),
            patch.object(profile, 'Path') as root,
        ):
            self.assertEqual(profile.get_local_nvme_disks(), [])
            root.assert_not_called()


if __name__ == '__main__':
    unittest.main()
