"""Legacy desktop entry points must recover before caching app dependencies."""
import builtins
from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch


class PanelEntryTests(unittest.TestCase):
    def test_direct_script_enters_launcher_before_importing_app_dependencies(self):
        launcher = ModuleType('iniciar_darwin')
        launcher.main = Mock(return_value=0)
        original_import = builtins.__import__
        forbidden = {'bot_runner', 'session_actions', 'session_overview', 'status_panel',
                     'update_tab', 'tkinter'}

        def checked_import(name, *args, **kwargs):
            if name.partition('.')[0] in forbidden:
                self.fail(f'App dependency imported before launcher recovery: {name}')
            return original_import(name, *args, **kwargs)

        entry = Path(__file__).resolve().parents[1] / 'darwin_panel.py'
        with patch.dict(sys.modules, {'iniciar_darwin': launcher}), \
                patch('builtins.__import__', side_effect=checked_import):
            with self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(entry), run_name='__main__')
        self.assertEqual(stopped.exception.code, 0)
        launcher.main.assert_called_once_with(['--panel'])


if __name__ == '__main__':
    unittest.main()
