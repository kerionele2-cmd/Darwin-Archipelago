"""A real, isolated Tk page where available; never start the bot or contact Discord."""
import json
from pathlib import Path
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from durable_json import write_object
from protection_tab import ProtectionTab


class ProtectionTabTests(unittest.TestCase):
    def test_panel_cannot_start_or_update_during_metadata_restoration(self):
        from darwin_panel import App
        app = App.__new__(App)
        app.runner = Mock(running=False)
        app.stopping = False
        app.protection = SimpleNamespace(repairing=True)
        app.turn_on()
        app.runner.start.assert_not_called()
        self.assertFalse(app.can_install_update())

    def test_review_is_opt_in_and_repairs_require_an_offline_confirmed_action(self):
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest('Tk display unavailable; exercised by native Windows CI')
        self.addCleanup(root.destroy)
        root.withdraw()
        with tempfile.TemporaryDirectory(prefix='farol-tab-') as directory:
            data = Path(directory)
            cookie = data / '.archipelago-webhost-session.json'
            write_object(cookie, {'cookies': {'session': 'offline-private'}})
            cookie.write_bytes(b'{broken')
            offline = False
            page = ProtectionTab(ttk.Frame(root), data_dir=lambda: data, can_restore=lambda: offline)
            with patch('protection_tab.messagebox.askyesno', return_value=True) as confirm:
                page.tick()
                self.assertFalse(page.report.findings)  # no automatic check or popup
                page.run_check()
                deadline = time.monotonic() + 5
                while page.busy and time.monotonic() < deadline:
                    root.update()
                    page.tick()
                    time.sleep(.01)
                self.assertFalse(page.busy)
                self.assertEqual(len(page.report.findings), 1)
                confirm.assert_not_called()
                page.tree.selection_set('0')
                page.restore_selected()
                confirm.assert_not_called()
                self.assertEqual(cookie.read_bytes(), b'{broken')
                offline = True
                page.restore_selected()
                self.assertTrue(page.repairing)
                deadline = time.monotonic() + 5
                while page.busy and time.monotonic() < deadline:
                    root.update()
                    page.tick()
                    time.sleep(.01)
                self.assertFalse(page.busy)
                self.assertFalse(page.repairing)
                self.assertEqual(json.loads(cookie.read_bytes())['cookies']['session'], 'offline-private')
                self.assertFalse(page.report.findings)
                confirm.assert_called_once()
