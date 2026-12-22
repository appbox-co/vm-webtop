import importlib.util
import io
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import DEFAULT, patch

PACKAGE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('coolify_runtime', PACKAGE / 'runtime.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class EnvironmentTests(unittest.TestCase):
    def test_vm_password_hash_is_consumed_without_shell_expansion(self):
        fixture_hash = '$2y$12$' + 'A' * 53
        with tempfile.TemporaryDirectory() as directory:
            environment = Path(directory) / 'environment'
            environment.write_text(f'VIRTUAL_HOST="coolify.example.test"\n'
                                   f'COOLIFY_ADMIN_EMAIL="admin@example.test"\n'
                                   f'BASIC_AUTH="appbox:{fixture_hash}"\n'
                                   'IGNORED="$(touch should-not-exist)"\n')
            values = runtime.read_environment(environment)
            self.assertEqual(runtime.initial_account(values),
                             ('coolify.example.test', 'admin@example.test', fixture_hash))
            self.assertEqual(values['IGNORED'], '$(touch should-not-exist)')

    def test_missing_or_invalid_install_inputs_fail(self):
        values = {'VIRTUAL_HOST': 'coolify.example.test',
                  'COOLIFY_ADMIN_EMAIL': 'admin@example.test',
                  'BASIC_AUTH': 'appbox:$2y$12$' + 'A' * 53}
        for name, replacement in [('VIRTUAL_HOST', 'example.test;whoami'),
                                  ('VIRTUAL_HOST', '*.example.test'),
                                  ('VIRTUAL_HOST', 'a.example.test,b.example.test'),
                                  ('COOLIFY_ADMIN_EMAIL', 'not-an-email'),
                                  ('BASIC_AUTH', 'appbox:plaintext'),
                                  ('BASIC_AUTH', 'root:$2y$12$' + 'A' * 53)]:
            with self.subTest(name=name, replacement=replacement):
                invalid = dict(values, **{name: replacement})
                with self.assertRaises(runtime.SetupError):
                    runtime.initial_account(invalid)

    def test_duplicate_and_malformed_environment_values_fail(self):
        for content in ('FOO=one\nFOO=two\n', 'FOO="unterminated\n', 'FOO=one two\n'):
            with tempfile.TemporaryDirectory() as directory:
                environment = Path(directory) / 'environment'
                environment.write_text(content)
                with self.assertRaises(runtime.SetupError):
                    runtime.read_environment(environment)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        # install.sh copies the package files, upstream's included, into one directory.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.package = Path(directory.name)
        for source in (*(PACKAGE / 'upstream').iterdir(), PACKAGE / 'docker-compose.custom.yml', PACKAGE / 'proxy.yaml'):
            shutil.copy(source, self.package)

    def test_retried_setup_preserves_generated_keys_and_edited_compose(self):
        # Ownership syscalls need Linux root coverage in the VM release gate.
        with tempfile.TemporaryDirectory() as directory, patch.object(runtime.os, 'chown'), patch.object(runtime.os, 'fchown'):
            data = Path(directory) / 'data'
            runtime.prepare_state('admin@example.test', data=data, package=self.package)
            environment = (data / 'source/.env').read_bytes()
            self.assertNotIn(b'BASIC_AUTH', environment)
            self.assertNotIn(b'ROOT_USER_PASSWORD', environment)
            self.assertEqual((data / 'source/.env').stat().st_mode & 0o777, 0o600)
            proxy = (data / 'proxy/docker-compose.yml').read_text()
            self.assertIn('--certificatesresolvers.letsencrypt.acme.email=admin@example.test', proxy)
            self.assertNotIn('__APPBOX_ACME_EMAIL__', proxy)
            for name in runtime.COMPOSE_FILES:
                self.assertTrue((data / 'source' / name).is_file())
            (data / 'source/docker-compose.custom.yml').write_text('# user configuration\n')
            (data / 'proxy/docker-compose.yml').write_text('# user proxy configuration\n')
            runtime.prepare_state('other@example.test', data=data, package=self.package)
            self.assertEqual(environment, (data / 'source/.env').read_bytes())
            self.assertEqual((data / 'source/docker-compose.custom.yml').read_text(), '# user configuration\n')
            self.assertEqual((data / 'proxy/docker-compose.yml').read_text(), '# user proxy configuration\n')

    def test_acme_email_retains_literal_dollar_characters(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(runtime.os, 'chown'), patch.object(runtime.os, 'fchown'):
            data = Path(directory) / 'data'
            runtime.prepare_state('admin$tag@example.test', data=data, package=self.package)
            environment = dict(os.environ, tag='must-not-expand')
            completed = subprocess.run(['docker', 'compose', '-f', str(data / 'proxy/docker-compose.yml'),
                                        'config', '--format', 'json'], env=environment,
                                       capture_output=True, text=True, check=True)
            commands = json.loads(completed.stdout)['services']['traefik']['command']
            # Compose re-escapes dollars when rendering config for reuse as a
            # Compose file; its runtime model contains the literal single dollar.
            self.assertIn('--certificatesresolvers.letsencrypt.acme.email=admin$$tag@example.test', commands)
            self.assertNotIn('must-not-expand', completed.stdout)

    def test_subprocess_failure_does_not_expose_output_or_input(self):
        error = subprocess.CalledProcessError(1, ['docker'], output=b'private-output', stderr=b'private-error')
        with patch.object(runtime.subprocess, 'run', side_effect=error):
            with self.assertRaises(runtime.SetupError) as raised:
                runtime.run(['docker', 'exec'], input_data=b'private-input')
        self.assertEqual(str(raised.exception), 'Required docker command failed.')

    def test_unchanged_managed_key_permissions_are_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.key'
            runtime.write_atomic(path, b'fixture')
            path.chmod(0o644)
            self.assertFalse(runtime.write_atomic(path, b'fixture'))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class TemplateMountTests(unittest.TestCase):
    def test_only_root_discard_changes_and_preparation_is_repeatable(self):
        spec = importlib.util.spec_from_file_location('template_mounts', PACKAGE / 'template_mounts.py')
        mounts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mounts)
        with tempfile.TemporaryDirectory() as directory:
            fstab = Path(directory) / 'fstab'
            fstab.write_text('# Preserve this comment\nLABEL=cloudimg-rootfs / ext4 discard,commit=30,errors=remount-ro 0 1\nLABEL=BOOT /boot ext4 defaults 0 2\n')
            mounts.prepare_root_mount(fstab)
            expected = '# Preserve this comment\nLABEL=cloudimg-rootfs / ext4 commit=30,errors=remount-ro 0 1\nLABEL=BOOT /boot ext4 defaults 0 2\n'
            self.assertEqual(fstab.read_text(), expected)
            mounts.prepare_root_mount(fstab)
            self.assertEqual(fstab.read_text(), expected)


class CertificateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.openssl = shutil.which('openssl')
        homebrew = Path('/opt/homebrew/opt/openssl@3/bin/openssl')
        if homebrew.is_file():
            cls.openssl = str(homebrew)
        if not cls.openssl:
            raise RuntimeError('OpenSSL is required; certificate coverage cannot be skipped.')
        runtime.OPENSSL = cls.openssl

    def make_certificate(self, path, domain):
        path.mkdir(parents=True)
        subprocess.run([self.openssl, 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                        'ec_paramgen_curve:prime256v1', '-nodes', '-days', '2',
                        '-subj', '/CN=' + domain, '-addext', 'subjectAltName=DNS:' + domain,
                        '-keyout', str(path / 'fixture.key'), '-out', str(path / 'fullchain.cer')],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

    def test_real_certificate_matching_key_and_domain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_certificate(root / 'first', 'coolify.example.test')
            self.make_certificate(root / 'second', 'other.example.test')
            certificate = root / 'first/fullchain.cer'
            key = root / 'first/fixture.key'
            self.assertTrue(runtime.valid_certificate(certificate, key, 'coolify.example.test'))
            self.assertFalse(runtime.valid_certificate(certificate, key, 'other.example.test'))
            self.assertFalse(runtime.valid_certificate(certificate, root / 'second/fixture.key'))

    def test_wildcard_selection_renewal_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            certificates, data = root / 'certificates', root / 'data'
            self.make_certificate(certificates / 'example.test', '*.example.test')
            runtime.sync_certificates('coolify.example.test', data=data, certificates=certificates)
            dynamic = data / 'proxy/dynamic/appbox-certificates.yaml'
            first = dynamic.read_bytes()
            entries = json.loads(first)['tls']['certificates']
            copied_key = data / 'proxy/certs' / Path(entries[0]['keyFile']).name
            self.assertEqual(copied_key.stat().st_mode & 0o777, 0o600)
            first_mtime = dynamic.stat().st_mtime_ns
            runtime.sync_certificates('coolify.example.test', data=data, certificates=certificates)
            self.assertEqual(dynamic.stat().st_mtime_ns, first_mtime)
            shutil.rmtree(certificates / 'example.test')
            self.make_certificate(certificates / 'example.test', '*.example.test')
            runtime.sync_certificates('coolify.example.test', data=data, certificates=certificates)
            self.assertNotEqual(dynamic.read_bytes(), first)

    def test_missing_mismatched_and_outside_mount_keys_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            certificates, data = root / 'certificates', root / 'data'
            self.make_certificate(certificates / 'example.test', 'other.example.test')
            with self.assertRaises(runtime.SetupError):
                runtime.sync_certificates('coolify.example.test', data=data, certificates=certificates)
            self.assertFalse((data / 'proxy/dynamic/appbox-certificates.yaml').exists())
            self.make_certificate(root / 'outside', 'coolify.example.test')
            (certificates / 'escape').symlink_to(root / 'outside', target_is_directory=True)
            with self.assertRaises(runtime.SetupError):
                runtime.sync_certificates('coolify.example.test', data=data, certificates=certificates)


class ComposeTests(unittest.TestCase):
    def compose_config(self, *files):
        if not shutil.which('docker'):
            raise RuntimeError('Docker Compose is required; configuration coverage cannot be skipped.')
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            environment = directory / '.env'
            environment.write_text(''.join(f'{key}={value}\n' for key, value in runtime.new_environment().items()))
            arguments = []
            for file in files:
                # The guest's absolute env-file path does not exist here.
                copy = directory / Path(file).name
                copy.write_text((PACKAGE / file).read_text().replace('/data/coolify/source/.env', str(environment)))
                arguments += ['-f', str(copy)]
            completed = subprocess.run(['docker', 'compose', '--env-file', str(environment), *arguments,
                                        'config', '--format', 'json', '--no-env-resolution'],
                                       capture_output=True, text=True, check=True)
        return json.loads(completed.stdout)

    def coolify_services(self):
        return self.compose_config('upstream/docker-compose.yml', 'upstream/docker-compose.prod.yml',
                                   'docker-compose.custom.yml')['services']

    def test_only_the_loopback_dashboard_port_is_published(self):
        services = self.coolify_services()
        published = [(port['host_ip'], port['published']) for service in services.values()
                     for port in service.get('ports', [])]
        self.assertEqual(published, [('127.0.0.1', '8000')])

    def test_override_keeps_upstream_images_health_checks_and_restarts(self):
        services = self.coolify_services()
        coolify = services['coolify']
        self.assertEqual(coolify['image'], 'docker.io/coollabsio/coolify:' + runtime.VERSION)
        self.assertIn('/up', ' '.join(coolify['healthcheck']['test']))
        self.assertIn('/appbox-provision.php', [volume['target'] for volume in coolify['volumes']])
        self.assertIn('/var/www/html/.env', [volume['target'] for volume in coolify['volumes']])
        self.assertEqual(coolify['healthcheck']['retries'], 60)
        for name in ('coolify', 'postgres', 'redis'):
            # Later boots rely on Docker starting these containers.
            self.assertEqual(services[name]['restart'], 'always')

    def test_upgrade_survives_a_renamed_upstream_service(self):
        # An override for a service that upstream drops makes Compose reject the
        # project, and Coolify's upgrade then stops for good.
        override = (PACKAGE / 'docker-compose.custom.yml').read_text()
        self.assertEqual(re.findall(r'^  (\w+):$', override, re.MULTILINE), ['coolify'])

    def test_image_caches_every_image_that_first_boot_starts(self):
        services = {**self.coolify_services(), **self.compose_config('proxy.yaml')['services']}
        used = {service['image'].removeprefix('docker.io/') for service in services.values()}
        with patch.object(sys, 'path', [str(PACKAGE), *sys.path]):
            build = importlib.import_module('build')
        self.assertEqual(used, set(build.IMAGES))
        pulled = re.search(r'for coolify_image in (.*); do', (PACKAGE / 'install.sh').read_text())[1].split()
        self.assertEqual(used, set(pulled))

    def test_first_start_matches_the_files_and_project_of_an_upgrade(self):
        with patch.object(runtime, 'run') as run:
            runtime.start_containers()
        command = run.call_args.args[0]
        source = '/data/coolify/source/'
        # upgrade.sh passes no project name, so Compose names it after this directory.
        self.assertEqual(command[:4], ['docker', 'compose', '--env-file', source + '.env'])
        self.assertEqual([command[i + 1] for i, value in enumerate(command) if value == '-f'],
                         [source + 'docker-compose.yml', source + 'docker-compose.prod.yml',
                          source + 'docker-compose.custom.yml'])
        self.assertFalse({'-p', '--project-name'} & set(command))

    def test_proxy_preserves_tcp_tls_and_avoids_http_validation(self):
        proxy = self.compose_config('proxy.yaml')['services']['traefik']
        commands = proxy['command']
        self.assertIn('--certificatesresolvers.letsencrypt.acme.tlschallenge=true', commands)
        self.assertFalse(any('httpchallenge' in command or 'http3' in command for command in commands))
        self.assertEqual({port['published'] for port in proxy['ports']}, {'80', '443'})
        self.assertTrue(all(port['protocol'] == 'tcp' for port in proxy['ports']))
        # The VM's gateway differs on every host; a moved VM must still accept PROXY headers.
        self.assertIn('--entrypoints.https.proxyprotocol.trustedips=172.20.0.0/16', commands)


class CallbackCompletionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / 'data'
        (self.data / 'source').mkdir(parents=True)
        self.marker = Path(self.directory.name) / 'state/callback-complete'

    def test_completion_is_recorded_privately_and_repeatably(self):
        (self.data / 'source/.appbox-ready').write_text('{}')
        runtime.mark_callback_complete(data=self.data, marker=self.marker)
        runtime.mark_callback_complete(data=self.data, marker=self.marker)
        self.assertEqual(self.marker.read_bytes(), b'completed\n')
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)

    def test_unfinished_setup_is_never_marked_complete(self):
        with self.assertRaises(runtime.SetupError):
            runtime.mark_callback_complete(data=self.data, marker=self.marker)
        self.assertFalse(self.marker.exists())

    def test_callback_unit_skips_after_completion_and_records_success(self):
        unit = (PACKAGE / 'systemd/callback.conf').read_text()
        self.assertIn('ConditionPathExists=!' + str(runtime.CALLBACK_COMPLETE), unit)
        self.assertIn('ExecStartPost=/usr/local/lib/appbox-coolify/runtime.py callback-complete', unit)
        self.assertLess(unit.index('[Unit]'), unit.index('ConditionPathExists'))
        self.assertLess(unit.index('[Service]'), unit.index('ExecStartPost'))


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / 'data'
        (self.data / 'proxy').mkdir(parents=True)
        (self.data / 'source').mkdir()
        (self.data / 'proxy/docker-compose.yml').write_text('# proxy fixture\n')
        self.ready = self.data / 'source/.appbox-ready'
        self.fixture_hash = '$2y$12$' + 'A' * 53
        environment = Path(self.directory.name) / 'environment'
        environment.write_text('VIRTUAL_HOST="coolify.example.test"\n'
                               'COOLIFY_ADMIN_EMAIL="admin@example.test"\n'
                               f'BASIC_AUTH="appbox:{self.fixture_hash}"\n')
        paths = patch.multiple(runtime, DATA=self.data, ENVIRONMENT=environment)
        paths.start()
        self.addCleanup(paths.stop)
        dependencies = patch.multiple(runtime, prepare_state=DEFAULT, sync_certificates=DEFAULT,
                                      ensure_ssh=DEFAULT, start_containers=DEFAULT,
                                      provision=DEFAULT, run=DEFAULT)
        self.dependencies = dependencies.start()
        self.addCleanup(dependencies.stop)
        self.output = io.StringIO()
        stdout = patch('sys.stdout', self.output)
        stdout.start()
        self.addCleanup(stdout.stop)

    def test_first_boot_uses_install_hash_and_records_readiness_after_tls(self):
        runtime.bootstrap()
        payload = self.dependencies['provision'].call_args.args[0]
        self.assertEqual(payload['password_hash'], self.fixture_hash)
        self.assertEqual(payload['email'], 'admin@example.test')
        self.dependencies['prepare_state'].assert_called_once_with('admin@example.test')
        self.assertEqual(json.loads(self.ready.read_text()),
                         {'domain': 'coolify.example.test', 'version': runtime.VERSION})
        self.assertNotIn(self.fixture_hash, self.output.getvalue())
        probe = self.dependencies['run'].call_args.args[0]
        self.assertEqual(probe[0], 'curl')
        self.assertNotIn('--insecure', probe)

    def test_failed_https_probe_does_not_record_ready_state(self):
        def run(arguments, **kwargs):
            if arguments[0] == 'curl':
                raise runtime.SetupError('Required curl command failed.')
            return b''
        self.dependencies['run'].side_effect = run
        with self.assertRaises(runtime.SetupError):
            runtime.bootstrap()
        self.assertFalse(self.ready.exists())

    def test_missing_certificate_blocks_container_start_and_account_setup(self):
        self.dependencies['sync_certificates'].side_effect = runtime.SetupError('Certificate missing.')
        with self.assertRaises(runtime.SetupError):
            runtime.bootstrap()
        self.dependencies['start_containers'].assert_not_called()
        self.dependencies['provision'].assert_not_called()
        self.assertFalse(self.ready.exists())

    def test_later_boot_only_syncs_certificates(self):
        # Coolify may have upgraded itself; its containers and account are its own now.
        self.ready.write_text(json.dumps({'domain': 'coolify.example.test', 'version': '4.7.0'}))
        runtime.ENVIRONMENT.write_text('BASIC_AUTH=invalid\n')
        runtime.bootstrap()
        self.dependencies['sync_certificates'].assert_called_once_with('coolify.example.test')
        for name in ('prepare_state', 'ensure_ssh', 'start_containers', 'provision', 'run'):
            self.dependencies[name].assert_not_called()
        self.assertEqual(json.loads(self.ready.read_text())['version'], '4.7.0')

    def real_https_fixture(self, *, trusted, delayed):
        root = Path(self.directory.name) / 'https'
        root.mkdir()
        openssl = str(Path('/opt/homebrew/opt/openssl@3/bin/openssl'))
        if not Path(openssl).is_file():
            openssl = shutil.which('openssl')
        if not openssl or not shutil.which('curl'):
            raise RuntimeError('OpenSSL and curl are required; HTTPS coverage cannot be skipped.')
        cert, key = root / 'fixture.cer', root / 'fixture.key'
        subprocess.run([openssl, 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                        'ec_paramgen_curve:prime256v1', '-nodes', '-days', '1',
                        '-subj', '/CN=coolify.example.test', '-addext',
                        'subjectAltName=DNS:coolify.example.test',
                        '-keyout', str(key), '-out', str(cert)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        stop, listening = threading.Event(), threading.Event()
        observations, server_errors = [], []
        ready = self.ready

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                observations.append((self.path, ready.exists()))
                self.send_response(200)
                self.end_headers()
            def log_message(self, *_args):
                pass

        def serve():
            if delayed and stop.wait(2):
                return
            try:
                with http.server.HTTPServer(('127.0.0.1', port), Handler) as server:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(cert, key)
                    server.socket = context.wrap_socket(server.socket, server_side=True)
                    server.timeout = 0.2
                    listening.set()
                    while not stop.is_set():
                        server.handle_request()
            except Exception as error:
                server_errors.append(type(error).__name__)

        thread = threading.Thread(target=serve)
        thread.start()
        def cleanup():
            stop.set()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(server_errors, [])
        self.addCleanup(cleanup)
        if not delayed:
            self.assertTrue(listening.wait(5))
        results = []
        def run(arguments, **_kwargs):
            if arguments[0] != 'curl':
                return b''
            command = [value.replace('coolify.example.test:443:', f'coolify.example.test:{port}:')
                       .replace('https://coolify.example.test/', f'https://coolify.example.test:{port}/')
                       for value in arguments]
            for flag, value in (('--retry', '5'), ('--retry-delay', '1'),
                                ('--retry-max-time', '4'), ('--max-time', '2')):
                command[command.index(flag) + 1] = value
            command += ['--noproxy', '*']
            if trusted:
                command += ['--cacert', str(cert)]
            result = subprocess.run(command, capture_output=True, timeout=12)
            results.append(result)
            if result.returncode:
                raise runtime.SetupError('Required curl command failed.')
            return result.stdout
        self.dependencies['run'].side_effect = run
        return results, observations

    def test_delayed_proxy_requires_a_real_verified_https_response(self):
        results, observations = self.real_https_fixture(trusted=True, delayed=True)
        runtime.bootstrap()
        self.assertTrue(self.ready.exists())
        self.assertEqual(results[0].returncode, 0)
        # The listener was initially absent; successful retries still use TLS verification.
        self.assertIn(b'curl: (7)', results[0].stderr)
        self.assertEqual(observations, [('/login', False)])

    def test_untrusted_proxy_certificate_never_records_readiness(self):
        results, observations = self.real_https_fixture(trusted=False, delayed=False)
        with self.assertRaises(runtime.SetupError):
            runtime.bootstrap()
        self.assertEqual(results[0].returncode, 60)
        self.assertFalse(self.ready.exists())
        self.assertEqual(observations, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
