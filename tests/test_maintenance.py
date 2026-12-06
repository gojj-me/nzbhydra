from __future__ import print_function
import contextlib
import io
import os
import shutil
import tarfile
import tempfile
import unittest

MODULE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'maintenance', 'maintenance.py')
try:
    from importlib.util import spec_from_file_location, module_from_spec
except ImportError:
    import imp
    m = imp.load_source('maintenance_under_test', MODULE)
else:
    spec = spec_from_file_location('maintenance_under_test', MODULE)
    m = module_from_spec(spec)
    spec.loader.exec_module(m)


@contextlib.contextmanager
def patched(**values):
    originals = dict((name, getattr(m, name)) for name in values)
    for name, value in values.items():
        setattr(m, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(m, name, value)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix='maintenance-test-'))
        m.setup(self.root)
        # Never touch a real image script, even in a disposable container.
        self.startup = os.path.join(self.root, 'startup-script')
        self.saved_startup, m.STARTUP_SCRIPT = m.STARTUP_SCRIPT, self.startup

    def tearDown(self):
        m.STARTUP_SCRIPT = self.saved_startup
        shutil.rmtree(self.root)

    STOCK = b'#!/usr/bin/with-contenv bash\n\n#\xc2\xa0make our folders\nmkdir -p \\\n\t/config/hydra\n\n#\xc2\xa0permissions\nchown -R abc:abc \\\n\t/config \\\n\t/app/hydra\n'

    def write_startup(self, data, mode=0o664):
        with open(self.startup, 'wb') as stream:
            stream.write(data)
        os.chmod(self.startup, mode)

    def test_startup_replacement_is_installed_once_over_the_stock_script(self):
        self.write_startup(self.STOCK)
        self.assertEqual('stock', m.startup_script_state())
        self.assertEqual('applied', m.ensure_startup_script(self.root))
        self.assertEqual('replaced', m.startup_script_state())
        with open(self.startup, 'rb') as stream:
            self.assertEqual(m.STARTUP_REPLACEMENT, stream.read())
        self.assertEqual(0o755, os.stat(self.startup).st_mode & 0o777)
        with open(os.path.join(self.root, 'state', 'original-30-config'), 'rb') as stream:
            self.assertEqual(self.STOCK, stream.read())
        before = os.stat(self.startup).st_mtime
        self.assertEqual('replaced', m.ensure_startup_script(self.root))
        self.assertEqual(before, os.stat(self.startup).st_mtime)

    def test_startup_replacement_keeps_an_existing_saved_original(self):
        self.write_startup(self.STOCK)
        saved = os.path.join(self.root, 'state', 'original-30-config')
        with open(saved, 'wb') as stream:
            stream.write(b'earlier copy')
        m.ensure_startup_script(self.root)
        with open(saved, 'rb') as stream:
            self.assertEqual(b'earlier copy', stream.read())

    def test_unknown_or_missing_startup_script_is_left_alone(self):
        self.assertEqual('absent', m.ensure_startup_script(self.root))
        self.assertFalse(os.path.exists(self.startup))
        self.write_startup(b'#!/bin/sh\necho different image\n')
        self.assertEqual('unknown', m.ensure_startup_script(self.root))
        with open(self.startup, 'rb') as stream:
            self.assertEqual(b'#!/bin/sh\necho different image\n', stream.read())

    def test_stock_hash_and_replacement_are_the_known_bytes(self):
        import hashlib
        self.assertEqual(m.STARTUP_STOCK_SHA256, hashlib.sha256(self.STOCK).hexdigest())
        self.assertEqual('269a97d8820dcd543b78eb74e23201f26bb10246fa5d380f40e4eee0c5b8a94f', hashlib.sha256(m.STARTUP_REPLACEMENT).hexdigest())

    def test_boot_installs_the_replacement_even_when_no_build_is_selected(self):
        self.write_startup(self.STOCK)
        with self.assertRaises(RuntimeError):
            m.boot(self.root)
        self.assertEqual('replaced', m.startup_script_state())

    def test_setup_preserves_service_owned_secret_tree(self):
        secrets = os.path.join(self.root, 'secrets')
        os.mkdir(secrets, 0o700)
        key = os.path.join(secrets, 'tmdb-api-key')
        with open(key, 'w') as stream:
            stream.write('synthetic')
        os.chmod(key, 0o600)
        touched = []
        chown, geteuid = os.chown, os.geteuid
        try:
            os.chown = lambda path, uid, gid: touched.append(path)
            os.geteuid = lambda: 0
            m.setup(self.root)
        finally:
            os.chown, os.geteuid = chown, geteuid
        self.assertIn(os.path.join(self.root, 'state'), touched)
        self.assertNotIn(secrets, touched)
        self.assertNotIn(key, touched)
        self.assertEqual(0o700, os.stat(secrets).st_mode & 0o777)
        self.assertEqual(0o600, os.stat(key).st_mode & 0o777)

    def fixture(self, commit='a' * 40, extra=None):
        path = os.path.join(self.root, 'cache', commit + '.tar.gz')
        with tarfile.open(path, 'w:gz') as tar:
            for name in m.SOURCE_FILES:
                value = b'0.2.233' if name == 'version.txt' else (b'# Changelog\n----------\n### 0.2.233\nFixed: synthetic\n' if name == 'changelog.md' else b'synthetic test data\n')
                info = tarfile.TarInfo('nzbhydra-' + commit + '/' + name)
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            if extra:
                tar.addfile(extra)
        return {'source_commit': commit, 'archive_sha256': m.digest(path),
                'channel': 'test', 'application_version': '0.2.233',
                'target_release': '0.2.300', 'included_fixes': [9]}

    def test_stage_and_verified_cached_restore_are_offline(self):
        d = self.fixture()
        with patched(download=lambda *a: self.fail('Unexpected network access')):
            path = m.stage(self.root, d)
            self.assertEqual(d, m.verify_release(path))
            shutil.rmtree(path)
            self.assertEqual(path, m.stage(self.root, d))

    def test_checksum_failure_never_activates_source(self):
        d = self.fixture(); d['archive_sha256'] = '0' * 64
        with patched(download=lambda *a: None):
            with self.assertRaises(ValueError):
                m.stage(self.root, d)
        self.assertFalse(os.path.lexists(os.path.join(self.root, 'current')))

    def test_traversal_and_symlinks_are_rejected(self):
        for kind in ('traversal', 'symlink'):
            info = tarfile.TarInfo('nzbhydra-' + 'a' * 40 + ('/../escape' if kind == 'traversal' else '/libs/link'))
            if kind == 'symlink':
                info.type = tarfile.SYMTYPE; info.linkname = '/etc/passwd'
            d = self.fixture(extra=info)
            with self.assertRaises(ValueError):
                m.stage(self.root, d)

    def test_tampered_installed_file_fails_verification(self):
        path = m.stage(self.root, self.fixture())
        with open(os.path.join(path, 'nzbhydra.py'), 'w') as stream:
            stream.write('tampered')
        with self.assertRaises(ValueError):
            m.verify_release(path)

    def test_new_runtime_is_not_installed_into_legacy_image(self):
        d = self.fixture(); d['application_version'] = '0.3.0'
        with self.assertRaises(ValueError):
            m.stage(self.root, d)

    def test_failed_health_restores_matching_code_and_data(self):
        old = self.fixture(); oldpath = m.stage(self.root, old)
        m.select(self.root, 'current', oldpath)
        m.write_json(os.path.join(self.root, 'state', 'selected.json'), old)
        new = self.fixture('b' * 40)
        data = os.path.join(self.root, 'synthetic-data'); os.mkdir(data)
        with open(os.path.join(data, 'database'), 'w') as stream:
            stream.write('before')
        calls = []
        def health(d, **kwargs):
            if d == new:
                with open(os.path.join(data, 'database'), 'w') as stream:
                    stream.write('changed-during-startup')
                raise RuntimeError('Synthetic unhealthy build')
        with patched(DATA=data, service=lambda up: calls.append(up),
                     configure_service=lambda root: None, health=health,
                     restore_data_ownership=lambda path: None):
            with self.assertRaises(RuntimeError):
                m.apply(self.root, new)
        self.assertEqual(oldpath, os.path.realpath(os.path.join(self.root, 'current')))
        self.assertEqual(old, m.read_json(os.path.join(self.root, 'state', 'selected.json')))
        with open(os.path.join(data, 'database')) as stream:
            self.assertEqual('before', stream.read())
        self.assertEqual([False, True, False, True], calls)

    def test_interrupted_deployment_is_not_silently_promoted(self):
        m.write_json(os.path.join(self.root, 'state', 'pending.json'), self.fixture())
        with self.assertRaises(RuntimeError):
            m.boot(self.root)

    def test_boot_offline_uses_verified_previous_build(self):
        old = self.fixture(); oldpath = m.stage(self.root, old)
        new = self.fixture('b' * 40)
        m.select(self.root, 'previous', oldpath)
        m.write_json(os.path.join(self.root, 'state', 'selected.json'), new)
        os.unlink(os.path.join(self.root, 'cache', new['source_commit'] + '.tar.gz'))
        def unavailable(*args):
            raise RuntimeError('Synthetic network failure')
        with patched(download=unavailable, configure_service=lambda root: None):
            self.assertEqual(old, m.boot(self.root))
        self.assertEqual(oldpath, os.path.realpath(os.path.join(self.root, 'current')))

    def test_boot_without_any_verified_build_fails(self):
        new = self.fixture('b' * 40)
        m.write_json(os.path.join(self.root, 'state', 'selected.json'), new)
        os.unlink(os.path.join(self.root, 'cache', new['source_commit'] + '.tar.gz'))
        def unavailable(*args):
            raise RuntimeError('Synthetic network failure')
        with patched(download=unavailable):
            with self.assertRaises((IOError, RuntimeError)):
                m.boot(self.root)
        self.assertFalse(os.path.lexists(os.path.join(self.root, 'current')))

    def test_lock_rejects_a_second_process(self):
        import subprocess
        descriptor = os.path.join(self.root, 'candidate.json')
        m.write_json(descriptor, self.fixture())
        with m.locked(self.root):
            process = subprocess.Popen([__import__('sys').executable, '-B', MODULE,
                                        '--root', self.root, 'stage', '--descriptor', descriptor],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _, error = process.communicate()
        self.assertNotEqual(0, process.returncode)
        self.assertIn(b'Another maintenance operation is active', error)

    def test_download_failure_removes_partial_file(self):
        destination = os.path.join(self.root, 'cache', 'download')
        original = m.subprocess.call
        def fail(command):
            with open(destination + '.partial', 'w') as stream:
                stream.write('incomplete')
            return 22
        m.subprocess.call = fail
        try:
            with self.assertRaises(RuntimeError):
                m.download('https://codeload.github.com/example', destination)
        finally:
            m.subprocess.call = original
        self.assertFalse(os.path.exists(destination + '.partial'))
        self.assertFalse(os.path.exists(destination))

    def test_explicit_recovery_restores_interrupted_transaction(self):
        old = self.fixture(); oldpath = m.stage(self.root, old)
        new = self.fixture('b' * 40); newpath = m.stage(self.root, new)
        backup = os.path.join(self.root, 'backups', 'synthetic')
        os.makedirs(os.path.join(backup, 'data'))
        with open(os.path.join(backup, 'data', 'settings.cfg'), 'w') as stream:
            stream.write('original-data')
        m.write_json(os.path.join(backup, 'selection.json'), {'path': oldpath, 'descriptor': old})
        m.write_json(os.path.join(self.root, 'state', 'transaction.json'),
                     {'backup': backup, 'previous': oldpath, 'previous_descriptor': old})
        m.write_json(os.path.join(self.root, 'state', 'pending.json'), new)
        m.select(self.root, 'current', newpath)
        data = os.path.join(self.root, 'current-data'); os.mkdir(data)
        with open(os.path.join(data, 'settings.cfg'), 'w') as stream:
            stream.write('changed-data')
        with patched(DATA=data, service=lambda up: None, configure_service=lambda root: None,
                     restore_data_ownership=lambda path: None, health=lambda descriptor: None):
            result = m.recover(self.root)
        self.assertEqual(old, result['recovered'])
        with open(os.path.join(data, 'settings.cfg')) as stream:
            self.assertEqual('original-data', stream.read())
        self.assertEqual(oldpath, os.path.realpath(os.path.join(self.root, 'current')))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'state', 'pending.json')))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'state', 'transaction.json')))


    def test_unexpected_installed_file_is_rejected(self):
        path = m.stage(self.root, self.fixture())
        with open(os.path.join(path, 'unexpected.py'), 'w') as stream:
            stream.write('synthetic')
        with self.assertRaises(ValueError): m.verify_release(path)

    def test_symlinked_installed_directory_is_rejected(self):
        path = m.stage(self.root, self.fixture())
        os.symlink(self.root, os.path.join(path, 'unexpected'))
        with self.assertRaises(ValueError): m.verify_release(path)

    def test_boot_does_not_downgrade_code_without_matching_data(self):
        old = self.fixture(); oldpath = m.stage(self.root, old)
        new = self.fixture('b' * 40); new['application_version'] = '0.2.300'
        m.select(self.root, 'previous', oldpath)
        m.write_json(os.path.join(self.root, 'state', 'selected.json'), new)
        os.unlink(os.path.join(self.root, 'cache', new['source_commit'] + '.tar.gz'))
        def offline(*args): raise RuntimeError('Synthetic network failure')
        with patched(download=offline):
            with self.assertRaises(RuntimeError): m.boot(self.root)
        self.assertEqual(new, m.read_json(os.path.join(self.root, 'state', 'selected.json')))


if __name__ == '__main__':
    unittest.main(verbosity=2)
