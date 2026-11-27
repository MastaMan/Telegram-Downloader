"""Lost Telegram connections, Telegram waits and download diagnostics."""
import asyncio
import errno
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon import errors
from telethon.client.telegrambaseclient import _ExportState

from tgzip.connection import reset_closed_file_connections
from tgzip.diagnostics import ActivityLog, DownloadStats
from tgzip.engine import Engine
from tgzip.storage import Store


class MemoryVault:
    def save(self, values):
        pass

    def load(self):
        return {}


class Sender:
    def __init__(self, connected):
        self.connected = connected

    def is_connected(self):
        return self.connected


class FlakyClient:
    """A main connection Telethon gave up on: requests fail until connect() succeeds."""
    def __init__(self, size=100, connected=False, connect_failures=0):
        self.size, self.connected, self.connect_failures = size, connected, connect_failures
        self.connects = 0
        self.fetches = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connects += 1
        if self.connect_failures:
            self.connect_failures -= 1
            raise ConnectionError('Connection to Telegram failed 3 time(s)')
        self.connected = True

    async def get_messages(self, entity, ids):
        if not self.connected:
            raise ConnectionError('Cannot send requests while disconnected')
        self.fetches += 1
        return SimpleNamespace(document=SimpleNamespace(id=ids, size=self.size, dc_id=4), media=ids)


class GetFileRequest:
    pass


async def no_wait(*args):
    pass


class ConnectionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = []
        self.engine = Engine(self.root, lambda name, value: self.events.append((name, value)))
        self.engine.vault = MemoryVault()
        self.engine.account = 123
        self.engine.chat = -100
        self.engine.dialogs = {-100: SimpleNamespace(id=-100, name='Group', is_group=True, is_channel=False,
                                                     input_entity=-100)}
        self.engine.settings.update(download_dir=str(self.root), name_filter_enabled=False, skip_known=False)

    async def asyncTearDown(self):
        await self.engine.cancel()
        self.engine.store.close()
        self.temp.cleanup()

    def queue_files(self, count, size=100):
        for number in range(1, count + 1):
            self.engine.store.scanned(123, -100, number, {
                'document': number, 'name': f'{number}.zip', 'size': size, 'path': self.root / f'{number}.zip'})

    def logs(self, text):
        return [value for name, value in self.events if name == 'log' and text in value]

    def states(self):
        return [(job['state'], job['error']) for job in self.engine.store.jobs(123, -100)]

    async def run_queue(self, transfer):
        with patch.object(self.engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer), \
             patch('tgzip.engine.asyncio.sleep', no_wait):
            self.engine.launch('downloading', self.engine.download_queue)
            await asyncio.wait_for(self.engine.task, 5)

    async def test_lost_connection_is_restored_and_no_file_fails(self):
        # Telegram stays unreachable for more attempts than any file retry budget.
        self.queue_files(3)
        client = self.engine.client = FlakyClient(connect_failures=8)
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            progress(job['size'], 0)
        await self.run_queue(transfer)
        self.assertEqual(self.states(), [('done', '')] * 3)
        self.assertEqual(client.connects, 9)
        self.assertEqual(len(self.logs('Telegram connection lost')), 1)
        self.assertEqual(len(self.logs('Reconnected to Telegram after')), 1)
        self.assertFalse(self.logs('Connection retry'))
        self.assertFalse([value for name, value in self.events if name == 'error'])

    async def test_connection_dropping_during_transfers_resumes_every_file(self):
        self.queue_files(4)
        client = self.engine.client = FlakyClient(connected=True)
        attempts = []
        async def transfer(client_, message, job, gate, progress, *, limiter=None):
            attempts.append(job['message'])
            if attempts.count(job['message']) == 1:
                # A dead connection fails the pending request with a plain network OSError.
                client.connected = False
                raise OSError(errno.ENETUNREACH, 'Network is unreachable')
            progress(job['size'], 0)
        await self.run_queue(transfer)
        self.assertEqual(self.states(), [('done', '')] * 4)
        self.assertFalse(self.logs('Connection retry'))
        self.assertFalse([value for name, value in self.events if name == 'error'])

    async def test_closed_file_data_centre_connection_is_reopened(self):
        self.queue_files(2)
        client = self.engine.client = FlakyClient(connected=True)
        state, sender = _ExportState(), Sender(connected=False)
        state.add_borrow()
        client._borrowed_senders = {4: (state, sender)}
        async def transfer(client_, message, job, gate, progress, *, limiter=None):
            # Telethon's borrow: reconnect only when the export state asks for it.
            if state.need_connect():
                sender.connected = True
            state.add_borrow()
            try:
                if not sender.connected:
                    raise ConnectionError('Cannot send requests while disconnected')
                progress(job['size'], 0)
            finally:
                state.add_return()
        await self.run_queue(transfer)
        self.assertEqual(self.states(), [('done', '')] * 2)
        self.assertEqual(len(self.logs('Reconnecting 1 closed Telegram file connection')), 1)
        self.assertFalse(self.logs('Connection retry'))

    async def test_network_errors_with_a_live_connection_still_use_the_retry_budget(self):
        self.queue_files(1)
        self.engine.client = FlakyClient(connected=True)
        attempts = []
        async def transfer(*args, **kwargs):
            attempts.append(1)
            raise ConnectionError('reset by peer')
        await self.run_queue(transfer)
        self.assertEqual(len(attempts), 6)
        self.assertEqual(self.states()[0][0], 'error')

    async def test_telegram_waits_reuse_the_message_and_are_logged_once_a_minute(self):
        self.queue_files(1)
        client = self.engine.client = FlakyClient(connected=True)
        waits = [errors.FloodPremiumWaitError(request=GetFileRequest(), capture=4) for _ in range(5)]
        async def transfer(client_, message, job, gate, progress, *, limiter=None):
            if waits:
                raise waits.pop()
            progress(job['size'], 0)
        await self.run_queue(transfer)
        self.assertEqual(self.states(), [('done', '')])
        # Telegram was not asked for the message again after each wait.
        self.assertEqual(client.fetches, 1)
        self.assertEqual(self.logs('non-Premium download limit for GetFile: waiting 4 seconds'),
                         ['Telegram non-Premium download limit for GetFile: waiting 4 seconds. Stop remains available.'])
        report = self.logs('Download statistics')[0]
        self.assertIn('Telegram waits: 5 (non-Premium download limit 5, longest 4 s)', report)

    async def test_scan_waits_for_a_lost_connection(self):
        client = self.engine.client = FlakyClient(connect_failures=7)
        async def iter_messages(entity, *, min_id, reverse, filter):
            if not client.connected:
                raise ConnectionError('Cannot send requests while disconnected')
            yield SimpleNamespace(id=1, document=SimpleNamespace(id=901, size=100, mime_type='application/zip'),
                                  file=SimpleNamespace(name='1.zip'))
        client.iter_messages = iter_messages
        with patch('tgzip.engine.asyncio.sleep', no_wait):
            await self.engine.scan()
        self.assertEqual([job['message'] for job in self.engine.store.jobs(123, -100)], [1])
        self.assertFalse(self.logs('network problem'))

    async def test_downloads_and_pass_results_reach_the_activity_log_file(self):
        self.queue_files(2, size=2048)
        self.engine.client = FlakyClient(size=2048, connected=True)
        async def transfer(client, message, job, gate, progress, *, limiter=None):
            if job['message'] == 2:
                raise TimeoutError()
            progress(job['size'], 0)
        await self.run_queue(transfer)
        files = list((self.root / 'logs').glob('activity-*.log'))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding='utf-8')
        self.assertIn('Download pass: 2 archives to download in this chat, up to 20 at a time, speed limit Unlimited.', text)
        self.assertIn('Downloaded 1.zip (2.0 KB) in 0 s', text)
        self.assertIn('file DC 4', text)
        self.assertIn('Download pass: 1 downloaded (2.0 KB), 1 failed', text)
        self.assertIn('File #2: Telegram did not respond in time', text)

    async def test_errors_are_written_to_the_log_file(self):
        self.engine.emit('error', 'Something needs attention.')
        text = next((self.root / 'logs').glob('activity-*.log')).read_text(encoding='utf-8')
        self.assertTrue(text.rstrip().endswith('Error: Something needs attention.'))
        self.assertEqual(self.events, [('error', 'Something needs attention.')])

    def test_reset_marks_only_closed_borrowed_senders(self):
        closed, alive, idle = _ExportState(), _ExportState(), _ExportState()
        closed.add_borrow()
        alive.add_borrow()
        client = SimpleNamespace(_borrowed_senders={
            1: (closed, Sender(False)), 2: (alive, Sender(True)), 3: (idle, Sender(False))})
        self.assertEqual(reset_closed_file_connections(client), 1)
        self.assertTrue(closed.need_connect())
        self.assertFalse(alive.need_connect())
        # Borrow counts are untouched, so returning the sender stays valid.
        closed.add_return()
        self.assertEqual(reset_closed_file_connections(SimpleNamespace()), 0)


class DiagnosticsTests(unittest.TestCase):
    def test_activity_log_rotates_daily_and_keeps_thirty_days(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'logs'
            day = datetime(2026, 11, 1, 9, 30)
            log = ActivityLog(folder, now=lambda: day)
            (Path(temp) / 'unrelated.log').write_text('kept')
            for offset in range(35):
                day = datetime(2026, 11, 1, 9, 30) + timedelta(days=offset)
                log.write('first line\nsecond line')
                log.write('again')
            names = sorted(path.name for path in folder.iterdir())
            self.assertEqual(len(names), 30)
            self.assertEqual(names[0], 'activity-2026-11-06.log')
            self.assertEqual((folder / names[-1]).read_text(encoding='utf-8'),
                             '2026-12-05 09:30:00  first line | second line\n2026-12-05 09:30:00  again\n')
            self.assertTrue((Path(temp) / 'unrelated.log').exists())

    def test_activity_log_never_raises(self):
        with tempfile.TemporaryDirectory() as temp:
            blocked = Path(temp) / 'file'
            blocked.write_text('not a folder')
            ActivityLog(blocked / 'logs').write('ignored')

    def test_statistics_report_every_interval(self):
        now = [0.0]
        stats = DownloadStats(interval=600, clock=lambda: now[0])
        for _ in range(4):
            stats.sample(20, 5, 20)
        stats.received = 600 * 1024 * 1024
        stats.finished(300 * 1024 * 1024)
        stats.failure()
        stats.wait('rate limit', 30)
        stats.retries = 2
        now[0] = 300
        self.assertIsNone(stats.report())
        now[0] = 600
        self.assertEqual(stats.report(), (
            'Download statistics, last 10 min 0 s: 1 finished (300.0 MB), 1 failed; received 600.0 MB, '
            '1.0 MB/s on average; 20.0 transfers active on average with limit 20, of them 5.0 waiting for '
            'Telegram or the network; Telegram waits: 1 (rate limit 1, longest 30 s); connection retries 2; '
            'reconnections 0.'))
        # The next window starts empty; the pass totals continue.
        now[0] = 1300
        self.assertIsNone(stats.report())
        self.assertEqual(stats.pass_summary(), 'Download pass: 1 downloaded (300.0 MB), 1 failed in 21 min 40 s.')


class SummaryCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'queue.sqlite3')
        for number in (1, 2):
            self.store.scanned(1, -100, number, {'document': number, 'name': f'{number}.zip', 'size': 100,
                                                 'path': f'{number}.zip'})

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_summary_reuses_totals_until_a_row_changes(self):
        statements = []
        self.store.db.set_trace_callback(statements.append)
        first = self.store.summary(1, -100)
        self.store.stage_progress(1, -100, 1, 40)
        statements.clear()
        staged = self.store.summary(1, -100)
        self.assertEqual(statements, [])
        self.assertEqual((first['received'], staged['received']), (0, 40))
        self.store.flush_progress()
        self.assertEqual(self.store.summary(1, -100)['received'], 40)
        self.store.update(1, -100, 2, state='done', done=100)
        self.assertEqual(self.store.summary(1, -100)['complete'], 1)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET state='error' WHERE message=1")
        self.assertEqual(self.store.summary(1, -100)['failed'], 1)
        self.assertEqual(self.store.summary(1, -200)['total'], 0)


if __name__ == '__main__':
    unittest.main()
