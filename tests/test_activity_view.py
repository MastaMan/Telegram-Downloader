"""Offscreen checks of the colour-coded Activity window. No files or folders are opened."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from shiboken6 import delete, isValid

from tgzip.activity_view import ActivityDialog, line_kind
from tgzip.ui import Window


class ActivityViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        for window in self.app.topLevelWidgets():
            if isValid(window):
                delete(window)

    def test_messages_are_classified_by_kind(self):
        samples = {
            'Downloaded a.rar (1.0 MB) in 3 s, 0.3 MB/s; file DC 4; waits 0 s, connection retries 0.': 'download',
            'Telegram rate limit for GetFile: waiting 38 seconds. Stop remains available.': 'wait',
            'Telegram non-Premium download limit: waiting 3 seconds. Stop remains available.': 'wait',
            'Parts downloading at once: 16 → 8 (Telegram asked to wait 38 s).': 'wait',
            'Scan: Telegram requested a 20-second wait. Scanning continues automatically.': 'wait',
            'Telegram is asking every file to wait. Files wait in their download slots instead of being set aside.': 'wait',
            'File #12: Telegram kept asking to wait for this file (5 waits, no data for 1 min 0 s). Set aside so other files continue; partial data is kept and Start retries it.': 'error',
            'Connection retry 1/5 (TimeoutError). Partial file saved.': 'network',
            'Telegram connection lost. Reconnecting automatically; partial files are kept.': 'network',
            'Reconnected to Telegram after 12 s.': 'network',
            'Reconnecting 1 closed Telegram file connection(s). Downloads continue automatically.': 'network',
            'File #12: Telegram did not respond in time (network timeout).': 'error',
            'Error: Choose a download folder first.': 'error',
            'Faster download connections failed (AttributeError). Downloads continue over the standard connection.': 'error',
            'Download statistics, last 10 min 0 s: 1 finished (1.0 GB), 0 failed.': 'stats',
            'Download pass: 3 archives to download in this chat, up to 20 at a time.': 'stats',
            'Telegram account: Premium.': 'stats',
            'a.rar: Archive intact: every file passed the WinRAR CRC test.': 'check',
            'a.rar: moved to wrong_archives\\damaged. Damaged archive: CRC or structure errors.': 'check',
            'Last selected chat restored: Design Resources.': 'info',
        }
        for text, kind in samples.items():
            self.assertEqual(line_kind(text), kind, text)

    def test_today_history_filters_counts_and_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'logs'
            folder.mkdir()
            (folder / f'activity-{date.today():%Y-%m-%d}.log').write_text(
                '2026-11-27 09:00:01  Telegram account: Premium.\n'
                'not a log line\n'
                '2026-11-27 09:00:05  Telegram rate limit for GetFile: waiting 30 seconds.\n', encoding='utf-8')
            dialog = ActivityDialog(None, folder)
            dialog.add('09:01:00', 'Downloaded a.rar (1.0 MB) in 3 s, 0.3 MB/s.')
            dialog.add('09:01:02', 'Telegram rate limit for GetFile: waiting 12 seconds. <b>not markup</b>')
            self.assertEqual(dialog.chips['all'].text(), 'All 4')
            self.assertEqual(dialog.chips['wait'].text(), 'Telegram waits 2')
            self.assertEqual(dialog.chips['download'].text(), 'Downloaded 1')
            self.assertEqual(dialog.view.blockCount(), 4)
            dialog.chips['wait'].click()
            self.assertEqual(dialog.filter, 'wait')
            self.assertEqual(dialog.view.blockCount(), 2)
            self.assertIn('<b>not markup</b>', dialog.view.toPlainText())
            # Lines of another kind arrive without showing up in the filtered view.
            dialog.add('09:02:00', 'Downloaded b.rar (2.0 MB) in 4 s.')
            self.assertEqual(dialog.view.blockCount(), 2)
            dialog.copy()
            self.assertEqual(QApplication.clipboard().text(),
                             '09:00:05  Telegram rate limit for GetFile: waiting 30 seconds.\n'
                             '09:01:02  Telegram rate limit for GetFile: waiting 12 seconds. <b>not markup</b>')
            self.assertEqual(dialog.copy_btn.text(), 'Copied')
            dialog.chips['all'].click()
            self.assertEqual(dialog.view.blockCount(), 5)
            self.assertIn('Today, 5 lines · log file', dialog.info.text())

    def test_open_buttons_open_todays_file_and_the_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'logs'
            dialog = ActivityDialog(None, folder)
            opened = []
            with patch('tgzip.activity_view.QDesktopServices.openUrl', lambda url: opened.append(url.toLocalFile())):
                dialog.file_btn.click()
                dialog.folder_btn.click()
                today = folder / f'activity-{date.today():%Y-%m-%d}.log'
                today.write_text('', encoding='utf-8')
                dialog.file_btn.click()
            # Without a file yet, Open log file opens the folder instead.
            self.assertEqual([Path(path) for path in opened], [folder, folder, today])

    def test_window_without_a_worker_has_no_log_files(self):
        window = Window(demo=True)
        dialog = window.activity_dialog
        self.assertFalse(dialog.file_btn.isEnabled())
        self.assertFalse(dialog.folder_btn.isEnabled())
        self.assertGreater(int(dialog.chips['wait'].text().split()[-1]), 0)
        self.assertIs(window.activity, dialog.view)
        window.log('Telegram account: Premium.')
        self.assertTrue(dialog.view.toPlainText().endswith('Telegram account: Premium.'))

    def test_window_reads_logs_from_the_worker_data_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            bridge = SimpleNamespace(data_dir=Path(temp), event=SimpleNamespace(connect=lambda slot: None),
                                     ready=SimpleNamespace(is_set=lambda: False),
                                     thread=SimpleNamespace(is_alive=lambda: True))
            with patch.object(Window, 'boot', lambda self: None):
                window = Window(bridge)
            self.assertEqual(window.activity_dialog.log_folder, Path(temp) / 'logs')
            self.assertTrue(window.activity_dialog.file_btn.isEnabled())


if __name__ == '__main__':
    unittest.main()
