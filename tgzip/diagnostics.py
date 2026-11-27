"""Activity log files and download statistics for diagnosing slow downloads."""
from collections import Counter
from datetime import datetime
from pathlib import Path
import time

LOG_DAYS = 30
REPORT_INTERVAL = 600


def size_text(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{int(n)} B'
        n /= 1024


def duration_text(seconds):
    seconds = max(0, round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f'{hours} h {minutes} min'
    if minutes:
        return f'{minutes} min {seconds} s'
    return f'{seconds} s'


class ActivityLog:
    """Append Activity messages to logs/activity-<date>.log; keep the newest 30 days."""
    def __init__(self, folder, keep=LOG_DAYS, now=datetime.now):
        self.folder, self.keep, self.now = Path(folder), keep, now
        self.day = None

    def write(self, text):
        now = self.now()
        day = now.strftime('%Y-%m-%d')
        line = ' | '.join(str(text).splitlines())
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.folder / f'activity-{day}.log', 'a', encoding='utf-8') as stream:
                stream.write(f'{now:%Y-%m-%d %H:%M:%S}  {line}\n')
            if day != self.day:
                self.day = day
                self.prune()
        except OSError:
            pass  # Diagnostics never interrupt downloads.

    def prune(self):
        logs = sorted(path for path in self.folder.glob('activity-????-??-??.log') if path.is_file())
        for old in logs[:-self.keep] if self.keep else logs:
            old.unlink(missing_ok=True)


class DownloadStats:
    """Counters of one download pass, reported every ten minutes and at the end."""
    def __init__(self, interval=REPORT_INTERVAL, clock=time.monotonic):
        self.interval, self.clock = interval, clock
        self.pass_started = clock()
        self.pass_files = self.pass_bytes = self.pass_failed = 0
        self.window(self.pass_started)

    def window(self, now):
        self.started = now
        self.files = self.file_bytes = self.failed = self.received = 0
        self.samples = self.active = self.waiting = self.limit = 0
        self.waits = Counter()
        self.longest_wait = 0
        self.retries = self.reconnects = 0

    def sample(self, active, waiting, limit):
        self.samples += 1
        self.active += active
        self.waiting += waiting
        self.limit += limit

    def finished(self, size):
        self.files += 1
        self.file_bytes += size
        self.pass_files += 1
        self.pass_bytes += size

    def failure(self):
        self.failed += 1
        self.pass_failed += 1

    def wait(self, kind, seconds):
        self.waits[kind] += 1
        self.longest_wait = max(self.longest_wait, seconds)

    def report(self, final=False):
        """Return the statistics line when the interval has passed (or at the end), else None."""
        now = self.clock()
        elapsed = now - self.started
        if not final and elapsed < self.interval:
            return None
        if self.samples == 0 or (final and elapsed < 60 and not self.files):
            self.window(now)
            return None
        waits = ', '.join(f'{kind} {count}' for kind, count in self.waits.most_common())
        text = (f'Download statistics, last {duration_text(elapsed)}: {self.files} finished '
                f'({size_text(self.file_bytes)}), {self.failed} failed; received {size_text(self.received)}, '
                f'{size_text(self.received / max(elapsed, 1))}/s on average; '
                f'{self.active / self.samples:.1f} transfers active on average with limit '
                f'{self.limit / self.samples:.0f}, of them {self.waiting / self.samples:.1f} waiting for Telegram '
                f'or the network; Telegram waits: {sum(self.waits.values())}'
                + (f' ({waits}, longest {self.longest_wait} s)' if waits else '')
                + f'; connection retries {self.retries}; reconnections {self.reconnects}.')
        self.window(now)
        return text

    def pass_summary(self):
        elapsed = self.clock() - self.pass_started
        return (f'Download pass: {self.pass_files} downloaded ({size_text(self.pass_bytes)}), '
                f'{self.pass_failed} failed in {duration_text(elapsed)}.')
