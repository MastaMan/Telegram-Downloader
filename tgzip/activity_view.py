"""Colour-coded Activity window: filters by kind, Copy, and access to the daily log files."""
from datetime import date
import html
from pathlib import Path
import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication, QTextCursor
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

MAX_LINES = 5000
LOG_LINE = re.compile(r'^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})  (.*)$')

# Kind: (filter label, text colour, chip background).
KINDS = {
    'download': ('Downloaded', '#6ee0a8', '#14302a'),
    'wait': ('Telegram waits', '#f1c36b', '#3a3020'),
    'network': ('Network', '#b9a4ff', '#2d2443'),
    'error': ('Errors', '#ff9aa3', '#3b1f29'),
    'stats': ('Statistics', '#7fb8ff', '#16304a'),
    'check': ('Archive checks', '#80d7e4', '#1c3540'),
    'info': ('Other', '#c7d2e3', '#233149'),
}
FILTERS = ('all', 'download', 'wait', 'network', 'error', 'stats', 'check')
TIME_COLOUR = '#6d7b90'
STATS_BACKGROUND = '#13233a'

STYLE = '''
QPushButton#chip { border-radius: 9px; padding: 1px 9px; min-height: 16px; font-weight: 600; border: 1px solid transparent; }
QPushButton#chip:checked { border-color: #eaf0fa; }
QPlainTextEdit#activityLog { font-family: Consolas, "Cascadia Mono", Menlo, monospace; font-size: 12px; color: #c7d2e3; }
'''


def line_kind(text):
    """Classify an Activity message by its wording."""
    if text.startswith(('Error', 'File #')) or ' failed (' in text or 'was not created' in text:
        return 'error'
    if text.startswith('Downloaded '):
        return 'download'
    if ('Telegram rate limit' in text or 'download limit' in text or 'requested a ' in text
            or text.startswith('Parts downloading at once') or 'asking every file to wait' in text):
        return 'wait'
    if (text.startswith(('Connection retry', 'Reconnect', 'Telegram connection lost', 'Telegram is still unreachable'))
            or 'network problem' in text or 'file connection' in text):
        return 'network'
    if text.startswith(('Download statistics', 'Download pass', 'Telegram account', 'Scan complete',
                        'Queue pass complete', 'Download encryption')):
        return 'stats'
    if ('WinRAR' in text or 'Archive intact' in text or 'archive' in text.lower() and 'moved to' in text
            or 'Damaged archive' in text or 'Password-protected archive' in text or text.startswith('Archive check')):
        return 'check'
    return 'info'


def today_log(folder):
    return Path(folder) / f'activity-{date.today():%Y-%m-%d}.log' if folder else None


class ActivityDialog(QDialog):
    def __init__(self, parent=None, log_folder=None):
        super().__init__(parent)
        self.setWindowTitle('Activity')
        self.resize(760, 420)
        self.setStyleSheet(STYLE)
        self.log_folder = Path(log_folder) if log_folder else None
        self.entries = []
        self.filter = 'all'
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.info = QLabel()
        self.info.setObjectName('muted')
        top.addWidget(self.info, 1)
        self.copy_btn = QPushButton('Copy')
        self.copy_btn.setToolTip('Copy the lines shown, with the current filter, to the clipboard.')
        self.copy_btn.clicked.connect(self.copy)
        self.file_btn = QPushButton('Open log file')
        self.file_btn.setObjectName('accent')
        self.file_btn.clicked.connect(self.open_file)
        self.folder_btn = QPushButton('Open folder')
        self.folder_btn.setObjectName('accent')
        self.folder_btn.clicked.connect(self.open_folder)
        for widget in (self.copy_btn, self.file_btn, self.folder_btn):
            top.addWidget(widget)
        if self.log_folder is None:
            for widget in (self.file_btn, self.folder_btn):
                widget.setEnabled(False)
                widget.setToolTip('Log files are written only when connected to the Telegram worker.')
        else:
            self.file_btn.setToolTip(f'Open today\'s log file:\n{today_log(self.log_folder)}')
            self.folder_btn.setToolTip(f'Open the folder with the daily log files (30 days are kept):\n{self.log_folder}')
        layout.addLayout(top)

        # The filter row scrolls sideways in narrow windows instead of widening them.
        strip = QWidget()
        strip.setObjectName('transparent')
        chips = QHBoxLayout(strip)
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(6)
        self.chip_group = QButtonGroup(self)
        self.chips = {}
        for kind in FILTERS:
            chip = QPushButton()
            chip.setObjectName('chip')
            chip.setCheckable(True)
            if kind == 'all':
                chip.setStyleSheet('QPushButton#chip { background: #305588; color: #ffffff; }')
            else:
                _, colour, background = KINDS[kind]
                chip.setStyleSheet(f'QPushButton#chip {{ background: {background}; color: {colour}; }}')
            chip.clicked.connect(lambda _=False, kind=kind: self.set_filter(kind))
            self.chip_group.addButton(chip)
            self.chips[kind] = chip
            chips.addWidget(chip)
        chips.addStretch()
        self.chips['all'].setChecked(True)
        self.chip_scroll = QScrollArea()
        self.chip_scroll.setWidget(strip)
        self.chip_scroll.setWidgetResizable(True)
        self.chip_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.chip_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.chip_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.chip_scroll.setFixedHeight(strip.sizeHint().height() + 12)
        layout.addWidget(self.chip_scroll)

        self.view = QPlainTextEdit()
        self.view.setObjectName('activityLog')
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(MAX_LINES)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.view.setPlaceholderText('Connection, scan, and download updates will appear here.')
        layout.addWidget(self.view, 1)
        self.load_history()
        self.refresh_counts()

    def load_history(self):
        """Earlier sessions of today, read once from the daily log file."""
        path = today_log(self.log_folder)
        try:
            lines = path.read_text(encoding='utf-8', errors='replace').splitlines()[-MAX_LINES:] if path else []
        except OSError:
            lines = []
        for line in lines:
            match = LOG_LINE.match(line)
            if match:
                self.entries.append((match[1], line_kind(match[2]), match[2]))
        self.render()

    def add(self, stamp, text):
        entry = (stamp, line_kind(text), text)
        self.entries.append(entry)
        if len(self.entries) > MAX_LINES:
            del self.entries[:len(self.entries) - MAX_LINES]
        if self.visible(entry):
            self.append_line(entry)
        self.refresh_counts()

    def visible(self, entry):
        return self.filter == 'all' or entry[1] == self.filter

    def set_filter(self, kind):
        self.filter = kind
        self.chips[kind].setChecked(True)
        self.render()

    def render(self):
        self.view.setUpdatesEnabled(False)
        self.view.clear()
        for entry in self.entries:
            if self.visible(entry):
                self.append_line(entry)
        self.view.setUpdatesEnabled(True)
        self.view.moveCursor(QTextCursor.MoveOperation.End)

    def append_line(self, entry):
        stamp, kind, text = entry
        colour = KINDS[kind][1]
        background = f' background-color:{STATS_BACKGROUND};' if kind == 'stats' else ''
        marker = '' if kind == 'info' else '● '
        bar = self.view.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        self.view.appendHtml(f'<span style="color:{TIME_COLOUR};">{stamp}</span>&nbsp;&nbsp;'
                             f'<span style="color:{colour};{background}">{marker}{html.escape(text)}</span>')
        if at_end:
            bar.setValue(bar.maximum())

    def refresh_counts(self):
        counts = {kind: 0 for kind in KINDS}
        for _, kind, _ in self.entries:
            counts[kind] += 1
        for kind, chip in self.chips.items():
            label = 'All' if kind == 'all' else KINDS[kind][0]
            chip.setText(f'{label} {len(self.entries) if kind == "all" else counts[kind]:,}')
        source = f' · log file {date.today():%Y-%m-%d}' if self.log_folder else ''
        self.info.setText(f'Today, {len(self.entries):,} lines{source}')

    def visible_text(self):
        return '\n'.join(f'{stamp}  {text}' for stamp, kind, text in self.entries if self.visible((stamp, kind, text)))

    def copy(self):
        QGuiApplication.clipboard().setText(self.visible_text())
        self.copy_btn.setText('Copied')

    def open_file(self):
        path = today_log(self.log_folder)
        if path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path if path.exists() else self.log_folder)))

    def open_folder(self):
        if self.log_folder is not None:
            self.log_folder.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_folder)))

    def showEvent(self, event):
        self.copy_btn.setText('Copy')
        super().showEvent(event)
