"""The application icon and the Start menu and desktop shortcuts. PowerShell is never started."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtGui import QGuiApplication, QImage

from tgzip import shortcuts


class IconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def test_icon_file_holds_every_size_as_png(self):
        with tempfile.TemporaryDirectory() as temp:
            path = shortcuts.write_icon(Path(temp) / 'app.ico')
            data = path.read_bytes()
            reserved, kind, count = struct.unpack_from('<HHH', data)
            self.assertEqual((reserved, kind, count), (0, 1, len(shortcuts.ICON_SIZES)))
            for index, size in enumerate(shortcuts.ICON_SIZES):
                width, height, _, _, _, _, length, offset = struct.unpack_from('<BBBBHHII', data, 6 + 16 * index)
                self.assertEqual((width, height), (size % 256, size % 256))
                image = QImage.fromData(data[offset:offset + length], 'PNG')
                self.assertEqual((image.width(), image.height()), (size, size))
                # The blue tile in the middle, transparent corners.
                self.assertEqual(image.pixelColor(size // 2, size // 5).name(), shortcuts.ICON_COLOUR)
                self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
            modified = path.stat().st_mtime_ns
            shortcuts.write_icon(path)
            self.assertEqual(path.stat().st_mtime_ns, modified)

    def test_window_icon_has_every_size(self):
        sizes = {size.width() for size in shortcuts.app_icon().availableSizes()}
        self.assertEqual(sizes, set(shortcuts.ICON_SIZES))


class ShortcutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def test_desktop_shortcut_is_created_once_and_start_menu_always(self):
        calls = []
        def run(command, **kwargs):
            calls.append((command, kwargs))
            return type('Result', (), {'returncode': 0})()
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            shortcuts.install(data_dir, run).join(5)
            shortcuts.install(data_dir, run).join(5)
            self.assertEqual(json.loads((data_dir / 'shortcuts.json').read_text()), {'desktop': True})
            self.assertTrue((data_dir / 'app.ico').is_file())
        first, second = (kwargs['env'] for _, kwargs in calls)
        # The first start offers the desktop shortcut; later starts only refresh one that still exists.
        self.assertEqual((first['TD_DESKTOP'], second['TD_DESKTOP']), ('create', 'update'))
        command, kwargs = calls[0]
        self.assertEqual(kwargs['creationflags'], shortcuts.NO_WINDOW)
        self.assertIn('CreateShortcut', command[-1])
        self.assertIn("GetFolderPath('Programs')", command[-1])
        self.assertEqual(first['TD_ARGUMENTS'], f'"{shortcuts.ROOT / "bootstrap.py"}"')
        self.assertEqual(first['TD_FOLDER'], str(shortcuts.ROOT))
        self.assertTrue(first['TD_ICON'].endswith('app.ico'))
        self.assertEqual(first['TD_TARGET'], str(shortcuts.launcher_interpreter()))
        # Paths travel as data, never inside the script text.
        self.assertNotIn(str(shortcuts.ROOT), command[-1])

    def test_failed_attempt_offers_the_desktop_shortcut_again(self):
        offered = []
        def run(command, **kwargs):
            offered.append(kwargs['env']['TD_DESKTOP'])
            return type('Result', (), {'returncode': 1 if len(offered) == 1 else 0})()
        with tempfile.TemporaryDirectory() as temp, patch('builtins.print'):
            data_dir = Path(temp)
            shortcuts.install(data_dir, run).join(5)
            self.assertFalse((data_dir / 'shortcuts.json').exists())
            shortcuts.install(data_dir, run).join(5)
            self.assertTrue((data_dir / 'shortcuts.json').exists())
            shortcuts.install(data_dir, run).join(5)
        self.assertEqual(offered, ['create', 'create', 'update'])
        self.assertIn("$ErrorActionPreference = 'Stop'", shortcuts.SCRIPT)

    def test_failing_powershell_never_stops_the_app(self):
        def run(command, **kwargs):
            raise OSError('PowerShell missing')
        with tempfile.TemporaryDirectory() as temp, patch('builtins.print') as printed:
            shortcuts.install(Path(temp), run).join(5)
        self.assertIn('Shortcuts were not updated (OSError)', printed.call_args.args[0])

    def test_launcher_prefers_the_base_runtime_pythonw(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'runtime'
            base.mkdir()
            (base / 'pythonw.exe').write_bytes(b'')
            with patch.object(shortcuts.sys, '_base_executable', str(base / 'python.exe'), create=True):
                self.assertEqual(shortcuts.launcher_interpreter(), base / 'pythonw.exe')


if __name__ == '__main__':
    unittest.main()
