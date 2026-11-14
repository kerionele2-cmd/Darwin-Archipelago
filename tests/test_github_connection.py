"""Private update login uses GCM without exposing or changing stored credentials."""
import os
from pathlib import Path
import queue
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import actualizador as updater
from update_tab import CHECK_INTERVAL_SECONDS, UpdatesTab, _connect_worker


SECRET = 'offline-credential-never-display'


def response(code=0, out='', error=''):
    return SimpleNamespace(returncode=code, stdout=out, stderr=error)


class GithubConnectionTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.executable = patch('actualizador._git_executable', return_value='/offline/git')
        self.executable.start()
        self.addCleanup(self.executable.stop)

    def git(self, *args, **kwargs):
        command = args[0]
        self.commands.append((command, kwargs))
        if 'config' in command:
            return response(out='manager\n')
        if command[-2:] == ['credential', 'fill']:
            return response(out=f'username=offline-user\npassword={SECRET}\n\n')
        if command[-2:] == ['credential', 'approve']:
            return response()
        raise AssertionError('Unexpected test command: ' + repr(command))

    def test_git_is_found_in_standard_windows_directory_with_old_path(self):
        self.executable.stop()
        with tempfile.TemporaryDirectory(prefix='darwin-find-git-') as directory:
            binary = Path(directory) / 'Git' / 'cmd' / 'git.exe'
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b'Offline fixture, never executed')
            with patch('actualizador.shutil.which', return_value=None), \
                    patch.dict(os.environ, {'ProgramFiles': directory}, clear=True):
                self.assertEqual(updater._git_executable(), str(binary))

    def test_missing_git_has_specific_instructions(self):
        self.executable.stop()
        with patch('actualizador.shutil.which', return_value=None), patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(updater.AuthRequired, 'No encuentro Git para Windows'):
                updater._git_executable()

    def test_browser_oauth_is_enabled_only_for_explicit_connect(self):
        with patch('actualizador.subprocess.run', side_effect=self.git):
            updater._git_credential(interactive=True)
        arguments, options = self.commands[-1]
        self.assertIn('credential.interactive=true', arguments)
        self.assertEqual(options['env']['GCM_GUI_PROMPT'], '1')
        self.assertEqual(options['env']['GCM_GITHUB_AUTHMODES'], 'browser')
        self.assertEqual(options['env']['GIT_TERMINAL_PROMPT'], '0')
        self.assertNotIn(SECRET, repr(arguments))

    def test_background_lookup_never_opens_browser_or_terminal(self):
        with patch('actualizador.subprocess.run', side_effect=self.git):
            updater._git_credential(interactive=False)
        arguments, options = self.commands[-1]
        self.assertIn('credential.interactive=false', arguments)
        self.assertEqual(options['env']['GCM_INTERACTIVE'].lower(), 'never')
        self.assertEqual(options['env']['GCM_GUI_PROMPT'], '0')
        self.assertEqual(options['env']['GIT_TERMINAL_PROMPT'], '0')

    def test_installed_but_unconfigured_manager_is_used_only_for_this_call(self):
        def git(command, **options):
            self.commands.append((command, options))
            if 'config' in command:
                return response(1)
            if 'credential-manager' in command:
                return response(out='2.7.0\n')
            return response(out=f'username=offline\npassword={SECRET}\n\n')
        with patch('actualizador.subprocess.run', side_effect=git):
            credential = updater._git_credential(interactive=True)
        self.assertEqual(credential['_git_command'], ['/offline/git', '-c', 'credential.helper=', '-c', 'credential.helper=manager'])
        self.assertTrue(all('--global' not in command and 'configure' not in command for command, _ in self.commands))
        self.assertEqual(credential['password'], SECRET)

    def test_legacy_manager_core_is_detected_without_reinstalling_git(self):
        results = [response(1), response(1), response(out='2.0.0'),
                   response(out=f'password={SECRET}\n')]
        with patch('actualizador.subprocess.run', side_effect=results):
            credential = updater._git_credential(interactive=True)
        self.assertIn('credential.helper=manager-core', credential['_git_command'])

    def test_missing_credential_manager_is_distinguished_from_missing_git(self):
        with patch('actualizador.subprocess.run', return_value=response(1, SECRET, SECRET)):
            with self.assertRaises(updater.AuthRequired) as failure:
                updater._git_credential(interactive=True)
        self.assertIn('Git está instalado', str(failure.exception))
        self.assertNotIn(SECRET, str(failure.exception))

    def test_login_failure_categories_do_not_expose_helper_output(self):
        for reason, expected in (
            ('User canceled authentication ' + SECRET, 'se canceló'),
            ('Could not resolve host ' + SECRET, 'conexión segura'),
            ('credential-manager is not a git command ' + SECRET, 'no está disponible'),
            (SECRET, 'no pudo abrir o completar'),
        ):
            with self.subTest(reason=expected), patch('actualizador.subprocess.run', side_effect=[
                response(out='manager'), response(1, SECRET, reason),
            ]):
                with self.assertRaises(updater.AuthRequired) as failure:
                    updater._git_credential(interactive=True)
                self.assertIn(expected, str(failure.exception))
                self.assertNotIn(SECRET, str(failure.exception))

    def test_login_timeout_does_not_expose_process_output(self):
        with patch('actualizador.subprocess.run', side_effect=[
            response(out='manager'), subprocess.TimeoutExpired('git', 300, output=SECRET, stderr=SECRET),
        ]):
            with self.assertRaises(updater.AuthRequired) as failure:
                updater._git_credential(interactive=True)
        self.assertIn('Se agotó el tiempo', str(failure.exception))
        self.assertNotIn(SECRET, str(failure.exception))
        self.assertTrue(failure.exception.__suppress_context__)

    def test_approval_uses_the_same_executable_and_selected_helper(self):
        command = ['/offline/git', '-c', 'credential.helper=', '-c', 'credential.helper=manager']
        credential = {'username': 'offline-user', 'password': SECRET, '_git_command': command}
        with patch('actualizador._git_credential', return_value=credential), \
                patch('actualizador._request', return_value=b'{}'), \
                patch('actualizador.subprocess.run', return_value=response()) as approve:
            updater.connect_github(Path('/offline/Darwin'))
        self.assertEqual(approve.call_args.args[0], command + ['credential', 'approve'])
        self.assertNotIn(SECRET, repr(approve.call_args.args))
        self.assertIn('password=' + SECRET, approve.call_args.kwargs['input'])
        self.assertEqual(approve.call_args.kwargs['env']['GCM_INTERACTIVE'], 'Never')

    def test_inaccessible_repository_does_not_approve_credentials(self):
        with patch('actualizador._git_credential', return_value={'password': SECRET}), \
                patch('actualizador._request', side_effect=updater.AuthRequired('La cuenta no tiene acceso')), \
                patch('actualizador.subprocess.run') as approve:
            with self.assertRaisesRegex(updater.AuthRequired, 'cuenta no tiene acceso'):
                updater.connect_github(Path('/offline/Darwin'))
        approve.assert_not_called()


class ConnectionFeedbackTests(unittest.TestCase):
    def test_known_auth_or_network_errors_reach_the_panel(self):
        for error in (updater.AuthRequired('Git está instalado, pero falta su gestor'),
                      updater.UpdateError('Comprueba la conexión')):
            results = queue.Queue()
            with self.subTest(error=str(error)), patch('actualizador.connect_github', side_effect=error):
                _connect_worker(Path('/offline'), results)
                kind, result = results.get_nowait()
                self.assertEqual(kind, 'connect')
                self.assertEqual(result['message'], str(error))

    def test_unexpected_errors_still_hide_exception_details(self):
        results = queue.Queue()
        with patch('actualizador.connect_github', side_effect=RuntimeError(SECRET)):
            _connect_worker(Path('/offline'), results)
        self.assertNotIn(SECRET, results.get_nowait()[1]['message'])

    def test_manual_connect_delays_automatic_check_so_it_does_not_hide_feedback(self):
        tab = UpdatesTab.__new__(UpdatesTab)
        tab.closed = tab.busy = False
        tab.project, tab.results = Path('/offline'), queue.Queue()
        tab.status, tab.render = Mock(), Mock()
        with patch('update_tab.time.monotonic', return_value=100), patch('update_tab.threading.Thread'):
            tab.connect()
        self.assertEqual(tab.next_check, 100 + CHECK_INTERVAL_SECONDS)
