"""Exercise installer guards without touching host cron, Docker or /srv."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch


INSTALLER = Path(__file__).resolve().parents[1] / 'install-worker-watchdog.sh'


def load_installer():
    source = INSTALLER.read_text().split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    module = types.ModuleType('watchdog_installer_test')
    exec(compile(source, str(INSTALLER), 'exec'), module.__dict__)
    return module


class CronTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()

    def test_preserves_other_jobs_and_environment_verbatim_and_is_idempotent(self):
        original = 'MAILTO=ops@example.test\n# keep me\n1 * * * * echo "$(never execute) 100%"\n'
        merged = self.installer.merge_crontab(original, enabled=True)
        self.assertTrue(merged.startswith(original))
        self.assertEqual(merged.count('@reboot '), 1)
        self.assertEqual(merged.count('* * * * * '), 1)
        self.assertNotIn('GITHUB_', merged)
        self.assertNotIn('checkout', merged)
        self.assertIn('/srv/zoj-editor/config/worker-watchdog/worker_watchdog.py --cron', merged)
        self.assertEqual(self.installer.merge_crontab(merged, enabled=True), merged)
        self.assertEqual(self.installer.merge_crontab(merged, enabled=False), original)

    def test_missing_final_newline_cannot_join_a_job_to_the_managed_marker(self):
        original = '# existing comment'
        merged = self.installer.merge_crontab(original, enabled=True)
        self.assertTrue(merged.startswith(original + '\n' + self.installer.BEGIN + '\n'))

    def test_malformed_or_duplicate_blocks_fail_without_replacing_other_entries(self):
        begin, end = self.installer.BEGIN, self.installer.END
        for content in (begin + '\njob\n', end + '\n', begin + '\n' + begin + '\n',
                        begin + '\n' + end + '\n' + begin + '\n' + end + '\n'):
            with self.subTest(content=content):
                with self.assertRaises(self.installer.InstallerError):
                    self.installer.merge_crontab(content, enabled=True)

    def test_symlink_source_or_destination_is_rejected_and_original_stays_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / 'original'
            original.write_bytes(b'do not overwrite')
            link = root / 'link'
            link.symlink_to(original)
            with self.assertRaises(self.installer.InstallerError):
                self.installer.regular_source(link)
            with self.assertRaises(self.installer.InstallerError):
                self.installer.atomic_write(link, b'bad')
            self.assertEqual(original.read_bytes(), b'do not overwrite')


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'host'
        self.root.mkdir()
        (self.root / 'config').mkdir(mode=0o700)
        (self.root / 'config' / 'deploy.lock').touch(mode=0o600)
        self.sources = Path(self.temporary.name) / 'reviewed-source'
        self.sources.mkdir()
        (self.sources / 'worker_watchdog.py').write_text('print("reviewed watchdog")\n')
        (self.sources / 'install-worker-watchdog.sh').write_bytes(INSTALLER.read_bytes())
        self.installer.ROOT = self.root
        self.installer.EXPECTED_UID = os.getuid()
        self.installer.EXPECTED_USER = pwd.getpwuid(os.getuid()).pw_name
        self.cron = 'MAILTO=ops@example.test\n0 1 * * * /existing/job\n'
        self.fail_install = False
        self.calls = []
        self.installer.command = self.command
        hostname = patch.object(self.installer.socket, 'gethostname', return_value='zoj-editor')
        hostname.start()
        self.addCleanup(hostname.stop)

    def command(self, *arguments, data=None):
        self.calls.append((arguments, data))
        if arguments[:2] == (self.installer.DOCKER, 'info'):
            return subprocess.CompletedProcess(arguments, 0, '29.0.0\n', '')
        if arguments == (self.installer.CRONTAB, '-l'):
            return subprocess.CompletedProcess(arguments, 0, self.cron, '')
        if arguments == (self.installer.CRONTAB, '-'):
            if self.fail_install:
                return subprocess.CompletedProcess(arguments, 1, '', 'fixture failure')
            self.cron = data
            return subprocess.CompletedProcess(arguments, 0, '', '')
        self.fail('Unexpected command: ' + repr(arguments))

    def install(self, revision='a' * 40):
        self.installer.main([str(self.sources), revision])

    def test_installs_private_pinned_copies_and_removes_only_managed_cron(self):
        original = self.cron
        self.install()
        destination = self.root / 'config' / 'worker-watchdog'
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
        for name in ('worker_watchdog.py', 'install-worker-watchdog.sh', 'manifest.json', 'crontab.before'):
            self.assertEqual((destination / name).stat().st_mode & 0o777, 0o600)
        manifest = json.loads((destination / 'manifest.json').read_text())
        self.assertEqual(manifest['revision'], 'a' * 40)
        self.assertEqual(manifest['sha256']['worker_watchdog.py'],
                         hashlib.sha256((destination / 'worker_watchdog.py').read_bytes()).hexdigest())
        self.assertEqual((destination / 'crontab.before').read_text(), original)
        self.calls.clear()
        self.installer.main([str(destination), '--remove'])
        self.assertEqual(self.cron, original)
        self.assertTrue((destination / 'worker_watchdog.py').is_file())
        self.assertFalse(any(arguments[0] == self.installer.DOCKER for arguments, _ in self.calls))

    def test_failed_cron_update_restores_the_previous_reviewed_files(self):
        self.install()
        destination = self.root / 'config' / 'worker-watchdog'
        previous = {name: (destination / name).read_bytes() for name in
                    ('worker_watchdog.py', 'install-worker-watchdog.sh', 'manifest.json')}
        original_cron = self.cron
        (self.sources / 'worker_watchdog.py').write_text('print("new reviewed watchdog")\n')
        self.fail_install = True
        with self.assertRaisesRegex(self.installer.InstallerError, 'Could not install'):
            self.install('b' * 40)
        self.assertEqual(self.cron, original_cron)
        for name, content in previous.items():
            self.assertEqual((destination / name).read_bytes(), content)

    def test_revision_cannot_inject_cron_and_pending_recovery_blocks_installation(self):
        before = self.cron
        with self.assertRaisesRegex(self.installer.InstallerError, 'exact reviewed Git SHA'):
            self.install('a' * 40 + '\n* * * * * bad-command')
        self.assertEqual(self.calls, [])
        (self.root / 'config' / 'recovery-required').touch()
        with self.assertRaisesRegex(self.installer.InstallerError, 'pending deployment recovery'):
            self.install()
        self.assertEqual(self.cron, before)
        self.assertFalse((self.root / 'config' / 'worker-watchdog').exists())

    def test_unreadable_crontab_is_never_treated_as_empty(self):
        self.installer.command = lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, '', 'permission denied')
        with self.assertRaisesRegex(self.installer.InstallerError, 'Cannot read the existing crontab'):
            self.installer.read_crontab()

    def test_wrong_host_or_user_cannot_install_or_touch_cron(self):
        with patch.object(self.installer.socket, 'gethostname', return_value='another-host'):
            with self.assertRaisesRegex(self.installer.InstallerError, 'Unexpected production host'):
                self.install()
        self.installer.EXPECTED_UID = os.getuid() + 1
        with self.assertRaisesRegex(self.installer.InstallerError, 'dedicated editor-runner'):
            self.install()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / 'config' / 'worker-watchdog').exists())

    def test_symlink_installation_directory_cannot_redirect_source_or_cron_changes(self):
        outsider = Path(self.temporary.name) / 'unrelated'
        outsider.mkdir()
        (self.root / 'config' / 'worker-watchdog').symlink_to(outsider, target_is_directory=True)
        original = self.cron
        with self.assertRaisesRegex(self.installer.InstallerError, 'real deployment directory'):
            self.install()
        self.assertEqual(self.cron, original)
        self.assertEqual(list(outsider.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
