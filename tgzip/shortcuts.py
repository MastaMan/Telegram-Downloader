"""The application icon, and Start menu and desktop shortcuts that start the app without a console window.

Start.bat stays the one way to install and start the application. Each Windows
start (re)writes a Start menu shortcut and, the first time only, a desktop
shortcut: a shortcut the user deleted is not brought back. Both run
``pythonw.exe bootstrap.py``, the same launcher as Start.bat, hidden.
"""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading

NAME = 'Telegram File Hunter'
APP_ID = 'TelegramFileHunter.Desktop'
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICON_COLOUR = '#4187ff'
NO_WINDOW = 0x08000000
ROOT = Path(__file__).resolve().parents[1]

# Values arrive as environment variables, so paths with quotes or spaces need no escaping.
SCRIPT = r'''
# Any failure ends the script with a non-zero exit code, so the desktop shortcut is offered again.
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$links = @((Join-Path ([Environment]::GetFolderPath('Programs')) "$env:TD_NAME.lnk"))
$desktop = Join-Path ([Environment]::GetFolderPath('Desktop')) "$env:TD_NAME.lnk"
if ($env:TD_DESKTOP -eq 'create' -or (Test-Path -LiteralPath $desktop)) { $links += $desktop }
foreach ($path in $links) {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $env:TD_TARGET
    $link.Arguments = $env:TD_ARGUMENTS
    $link.WorkingDirectory = $env:TD_FOLDER
    $link.IconLocation = "$env:TD_ICON,0"
    $link.Description = 'Download ZIP and RAR archives from Telegram groups and channels'
    $link.Save()
}
'''


def render_icon(size):
    """The header logo as a square image: white FH on a rounded blue tile."""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    margin = size * .04
    tile = QPainterPath()
    tile.addRoundedRect(QRectF(margin, margin, size - 2 * margin, size - 2 * margin), size * .22, size * .22)
    painter.fillPath(tile, QColor(ICON_COLOUR))
    font = QFont()
    font.setFamilies(['Segoe UI', 'Helvetica Neue', 'Arial'])
    font.setWeight(QFont.Weight.Black)
    font.setPixelSize(max(6, round(size * .5)))
    painter.setFont(font)
    painter.setPen(QColor('white'))
    painter.drawText(QRectF(0, 0, size, size * 1.02), Qt.AlignmentFlag.AlignCenter, 'FH')
    painter.end()
    return image


def app_icon():
    from PySide6.QtGui import QIcon, QPixmap
    icon = QIcon()
    for size in ICON_SIZES:
        icon.addPixmap(QPixmap.fromImage(render_icon(size)))
    return icon


def png_bytes(image):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, 'PNG')
    buffer.close()
    return bytes(data)


def ico_bytes(images):
    """A Windows .ico holding one PNG per size (supported since Windows Vista)."""
    header = struct.pack('<HHH', 0, 1, len(images))
    entries, offset = b'', 6 + 16 * len(images)
    for size, data in images:
        # Width and height 0 mean 256.
        entries += struct.pack('<BBBBHHII', size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + entries + b''.join(data for _, data in images)


def write_icon(path):
    data = ico_bytes([(size, png_bytes(render_icon(size))) for size in ICON_SIZES])
    try:
        if path.read_bytes() == data:
            return path
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_bytes(data)
    os.replace(temp, path)
    return path


def launcher_interpreter():
    """pythonw.exe of the base runtime, which survives a rebuilt environment; else this one."""
    for candidate in (getattr(sys, '_base_executable', ''), sys.executable):
        if candidate:
            path = Path(candidate).with_name('pythonw.exe')
            if path.is_file():
                return path
    return Path(sys.executable)


def shortcut_environment(data_dir, icon):
    """What the shortcut script needs. The desktop shortcut is created until one was made successfully."""
    try:
        state = json.loads((data_dir / 'shortcuts.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    desktop = 'update' if state.get('desktop') else 'create'
    return dict(os.environ, TD_NAME=NAME, TD_TARGET=str(launcher_interpreter()),
                TD_ARGUMENTS=f'"{ROOT / "bootstrap.py"}"', TD_FOLDER=str(ROOT), TD_ICON=str(icon),
                TD_DESKTOP=desktop)


def install(data_dir, run=subprocess.run):
    """Write the icon and the shortcuts in the background; failures only reach startup.log."""
    data_dir = Path(data_dir)
    try:
        icon = write_icon(data_dir / 'app.ico')
        environment = shortcut_environment(data_dir, icon)
    except OSError as exc:
        print(f'Shortcuts were not updated ({type(exc).__name__}).', file=sys.stderr)
        return None
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'

    def create():
        try:
            result = run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                          '-Command', SCRIPT], env=environment, capture_output=True, timeout=60,
                         creationflags=NO_WINDOW)
            if result.returncode:
                print(f'Shortcuts were not updated (PowerShell exit code {result.returncode}).', file=sys.stderr)
                return
            if environment['TD_DESKTOP'] == 'create':
                # Recorded only now: after a failed attempt the next start tries the desktop shortcut again.
                (data_dir / 'shortcuts.json').write_text(json.dumps({'desktop': True}), encoding='utf-8')
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f'Shortcuts were not updated ({type(exc).__name__}).', file=sys.stderr)

    worker = threading.Thread(target=create, name='Shortcuts', daemon=True)
    worker.start()
    return worker


def set_app_id():
    """Windows shows the window's own icon on the taskbar instead of Python's."""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass
