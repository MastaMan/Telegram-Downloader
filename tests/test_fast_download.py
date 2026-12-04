"""Several download connections per data centre and several parts in flight per file."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon import errors
from telethon.tl import functions, types

from tgzip.engine import Engine
from tgzip.fast_download import SenderPool, PartStream, AdaptiveLimit, parts_per_file
from tgzip.storage import CHUNK
from tgzip.transfer import download


class FakeSender:
    created = []

    def __init__(self, auth_key, *, loggers):
        self.auth_key = auth_key or f'exported-key-{len(FakeSender.created)}'
        self.connected, self.connects, self.sent = False, 0, []
        FakeSender.created.append(self)

    async def connect(self, connection):
        self.connection = connection
        self.connects += 1
        self.connected = True

    def is_connected(self):
        return self.connected

    def send(self, request):
        self.sent.append(request)
        future = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    async def disconnect(self):
        self.connected = False


class FakeClient:
    def __init__(self, data=b'', delays=None):
        self.session = SimpleNamespace(dc_id=2, auth_key='home-key')
        self._log = self._proxy = self._local_addr = None
        self._init_request = functions.InitConnectionRequest(
            api_id=1, device_model='PC', system_version='Windows', app_version='1', system_lang_code='en',
            lang_pack='', lang_code='en', query=None)
        self.data, self.delays = data, delays or {}
        self.exports = 0
        self.requests = []
        self.active = self.most_active = 0
        self.migrate_once = False

    async def _get_dc(self, dc_id):
        return SimpleNamespace(ip_address=f'10.0.0.{dc_id}', port=443, id=dc_id)

    def _connection(self, ip, port, dc_id, **kwargs):
        return (ip, port, dc_id)

    async def __call__(self, request):
        assert isinstance(request, functions.auth.ExportAuthorizationRequest)
        self.exports += 1
        return SimpleNamespace(id=7, bytes=b'authorization')

    async def _call(self, sender, request):
        if self.migrate_once:
            self.migrate_once = False
            raise errors.FileMigrateError(request=request, capture=5)
        self.requests.append((sender.connection[2], request.offset, request.limit))
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await asyncio.sleep(self.delays.get(request.offset // CHUNK, 0))
        finally:
            self.active -= 1
        return SimpleNamespace(bytes=self.data[request.offset:request.offset + request.limit])


def media(size, dc_id=2):
    return types.MessageMediaDocument(document=types.Document(
        id=11, access_hash=22, file_reference=b'ref', date=None, mime_type='application/zip', size=size,
        dc_id=dc_id, attributes=[]))


def query(sender):
    request = sender.sent[0]
    assert isinstance(request, functions.InvokeWithLayerRequest)
    assert isinstance(request.query, functions.InvokeWithoutUpdatesRequest)
    return request.query.query.query


class SenderPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSender.created = []
        patcher = patch('tgzip.fast_download.MTProtoSender', FakeSender)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_home_data_centre_uses_the_account_key_on_four_connections(self):
        client = FakeClient()
        pool = SenderPool(client)
        senders = [await pool.sender(2) for _ in range(6)]
        self.assertEqual(len(FakeSender.created), 4)
        self.assertEqual(senders[4:], senders[:2])
        self.assertTrue(all(sender.auth_key == 'home-key' for sender in FakeSender.created))
        self.assertTrue(all(isinstance(query(sender), functions.help.GetConfigRequest) for sender in FakeSender.created))
        self.assertEqual(client.exports, 0)
        # The client's own init request is never modified.
        self.assertIsNone(client._init_request.query)

    async def test_other_data_centre_exports_authorization_once(self):
        client = FakeClient()
        pool = SenderPool(client, size=3)
        for _ in range(3):
            await pool.sender(4)
        first, *others = FakeSender.created
        self.assertEqual(client.exports, 1)
        self.assertIsInstance(query(first), functions.auth.ImportAuthorizationRequest)
        self.assertEqual([sender.auth_key for sender in others], [first.auth_key] * 2)
        self.assertTrue(all(isinstance(query(sender), functions.help.GetConfigRequest) for sender in others))
        self.assertEqual(first.connection, ('10.0.0.4', 443, 4))

    async def test_closed_connection_reconnects_and_close_disconnects_all(self):
        pool = SenderPool(FakeClient(), size=2)
        first = await pool.sender(2)
        await pool.sender(2)
        first.connected = False
        self.assertIs(await pool.sender(2), first)
        self.assertEqual((first.connects, len(FakeSender.created)), (2, 2))
        await pool.close()
        self.assertFalse(any(sender.connected for sender in FakeSender.created))

    async def test_failed_setup_closes_the_new_connection(self):
        async def refuse(request):
            raise ConnectionError('export failed')
        pool = SenderPool(FakeClient())
        with patch.object(FakeClient, '__call__', lambda self, request: refuse(request)):
            with self.assertRaises(ConnectionError):
                await pool.sender(4)
        self.assertFalse(FakeSender.created[0].connected)
        self.assertEqual(pool.senders[4], [])


class RealTelethonTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_relies_only_on_existing_telethon_internals(self):
        from telethon import TelegramClient
        from telethon.network import MTProtoSender, Connection
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(), 123, 'a' * 32)
        for name in ('_get_dc', '_connection', '_log', '_proxy', '_local_addr', '_init_request', '_call'):
            self.assertTrue(hasattr(client, name), name)
        self.assertIsInstance(client._init_request, functions.InitConnectionRequest)
        connection = client._connection('149.154.167.51', 443, 2, loggers=client._log,
                                        proxy=client._proxy, local_addr=client._local_addr)
        self.assertIsInstance(connection, Connection)
        sender = MTProtoSender(None, loggers=client._log)
        self.assertFalse(sender.is_connected())
        self.assertTrue(hasattr(sender, 'auth_key'))
        await client.disconnect()


    async def test_a_wait_for_one_file_no_longer_fails_every_other_file(self):
        """Telethon remembers a wait per request type: without forgetting it, a part of
        any other file fails at once with the remembered wait, without asking Telegram."""
        import time
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        from tgzip.fast_download import forget_file_wait
        client = TelegramClient(StringSession(), 123, 'a' * 32, flood_sleep_threshold=0)
        sent = []
        class Sender:
            def send(self, request, ordered=False):
                sent.append(request)
                future = asyncio.get_running_loop().create_future()
                future.set_result(types.upload.File(types.storage.FilePartial(), 0, b'data'))
                return future
        request = functions.upload.GetFileRequest(types.InputDocumentFileLocation(1, 2, b'', ''), 0, CHUNK)
        client._flood_waited_requests[request.CONSTRUCTOR_ID] = time.time() + 9
        client._flood_waited_requests[functions.messages.GetHistoryRequest.CONSTRUCTOR_ID] = time.time() + 9
        with self.assertRaises(errors.FloodWaitError):
            await client._call(Sender(), request)
        self.assertEqual(sent, [])
        forget_file_wait(client)
        self.assertEqual((await client._call(Sender(), request)).bytes, b'data')
        self.assertEqual(len(sent), 1)
        # Waits of other requests are kept.
        self.assertIn(functions.messages.GetHistoryRequest.CONSTRUCTOR_ID, client._flood_waited_requests)
        await client.disconnect()


class PartStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSender.created = []
        patcher = patch('tgzip.fast_download.MTProtoSender', FakeSender)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def read(self, stream):
        chunks = []
        async for chunk in stream:
            chunks.append(chunk)
        await stream.close()
        return chunks

    async def test_parts_arrive_in_order_with_several_requested_at_once(self):
        data = bytes(range(256)) * (CHUNK * 7 // 256) + b'tail'
        # Later parts finish first; the stream still returns them in file order.
        client = FakeClient(data, delays={0: .03, 1: .02, 2: .01})
        pool = SenderPool(client)
        chunks = await self.read(pool.open(SimpleNamespace(media=media(len(data))), 0, len(data), lambda: 4))
        self.assertEqual(b''.join(chunks), data)
        self.assertEqual([len(chunk) for chunk in chunks], [CHUNK] * 7 + [4])
        self.assertEqual(client.most_active, 4)
        self.assertEqual({limit for _, _, limit in client.requests}, {CHUNK})
        # Requests are spread over the data centre's four connections.
        self.assertEqual(len({id(sender) for sender in FakeSender.created}), 4)

    async def test_resume_offset_budget_changes_and_migration(self):
        data = b'x' * (CHUNK * 6)
        client = FakeClient(data)
        client.migrate_once = True
        budget = [3]
        stream = PartStream(SenderPool(client), media(len(data)), CHUNK * 2, len(data), lambda: budget[0])
        first = await stream.__anext__()
        budget[0] = 1
        rest = await self.read(stream)
        self.assertEqual(len(first) + sum(map(len, rest)), CHUNK * 4)
        self.assertEqual(sorted(offset for _, offset, _ in client.requests), [CHUNK * n for n in range(2, 6)])
        # FILE_MIGRATE moves the remaining requests to the named data centre.
        self.assertEqual({dc for dc, _, _ in client.requests}, {5})
        with self.assertRaises(ValueError):
            PartStream(SenderPool(client), media(len(data)), 100, len(data), lambda: 1)

    async def test_close_cancels_read_ahead_and_failures_are_raised_in_order(self):
        data = b'y' * (CHUNK * 4)
        client = FakeClient(data, delays={1: 10, 2: 10})
        stream = PartStream(SenderPool(client), media(len(data)), 0, len(data), lambda: 3)
        self.assertEqual(await stream.__anext__(), data[:CHUNK])
        await stream.close()
        self.assertEqual(len(stream.pending), 0)
        failing = FakeClient(data)
        async def fail(sender, request):
            raise errors.FloodPremiumWaitError(request=request, capture=3)
        failing._call = fail
        stream = PartStream(SenderPool(failing), media(len(data)), 0, len(data), lambda: 2)
        with self.assertRaises(errors.FloodPremiumWaitError):
            await stream.__anext__()
        await stream.close()

    def test_parts_per_file_share_the_budget(self):
        self.assertEqual([parts_per_file(n, budget=40) for n in (1, 5, 10, 20)], [8, 8, 4, 2])
        self.assertEqual([parts_per_file(n, budget=4) for n in (1, 20)], [4, 1])
        self.assertEqual(parts_per_file(1, limited=True), 1)



class AdaptiveLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_halve_once_and_calm_periods_grow_the_limit(self):
        now = [0.0]
        changes = []
        limit = AdaptiveLimit(start=16, low=4, high=20, clock=lambda: now[0],
                              report=lambda old, new, reason: changes.append((old, new)))
        limit.flood(30)
        # Requests that fail during the same wait do not halve it again.
        limit.flood(29)
        limit.flood(28)
        self.assertEqual(limit.limit, 8)
        for _ in range(20):
            await limit.success()
        self.assertEqual(limit.limit, 8)
        now[0] = 31
        for _ in range(8):
            await limit.success()
        self.assertEqual(limit.limit, 10)
        for _ in range(100):
            await limit.success()
        self.assertEqual(limit.limit, 20)
        limit.stall()
        self.assertEqual(limit.limit, 15)
        for _ in range(5):
            limit.flood(1)
            now[0] += 2
        self.assertEqual(limit.limit, 4)
        self.assertEqual(changes[:2], [(16, 8), (8, 10)])

    async def test_acquire_waits_for_a_free_slot(self):
        limit = AdaptiveLimit(start=2, low=1, high=4)
        await limit.acquire()
        await limit.acquire()
        third = asyncio.ensure_future(limit.acquire())
        await asyncio.sleep(0)
        self.assertFalse(third.done())
        await limit.release()
        await asyncio.wait_for(third, 1)
        self.assertEqual(limit.active, 2)


class PartRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSender.created = []
        for target, value in (('tgzip.fast_download.MTProtoSender', FakeSender), ('tgzip.fast_download.PART_TIMEOUT', .05)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_stalled_part_is_requested_again_over_the_next_connection(self):
        client = FakeClient(b'p' * CHUNK)
        calls = []
        original = client._call
        async def stall_first(sender, request):
            calls.append(sender)
            if len(calls) == 1:
                await asyncio.sleep(10)
            return await original(sender, request)
        client._call = stall_first
        pool = SenderPool(client)
        self.assertEqual(await pool.part(2, None, 0), b'p' * CHUNK)
        self.assertIsNot(calls[0], calls[1])
        self.assertEqual((pool.stalls, pool.limit.limit, pool.limit.active), (1, 12, 0))

    async def test_parts_that_keep_stalling_raise_a_timeout(self):
        client = FakeClient()
        async def never(sender, request):
            await asyncio.sleep(10)
        client._call = never
        pool = SenderPool(client)
        with self.assertRaises(asyncio.TimeoutError):
            await pool.part(2, None, 0)
        self.assertEqual((pool.stalls, pool.limit.active), (3, 0))

    async def test_telegram_wait_lowers_the_limit_and_reaches_the_engine(self):
        client = FakeClient()
        async def wait(sender, request):
            raise errors.FloodWaitError(request=request, capture=40)
        client._call = wait
        reports = []
        client._flood_waited_requests = {}
        async def wait(sender, request):
            # Telethon remembers the wait for every GetFile request before raising it.
            client._flood_waited_requests[request.CONSTRUCTOR_ID] = 1.0
            raise errors.FloodWaitError(request=request, capture=40)
        client._call = wait
        pool = SenderPool(client, report=lambda *args: reports.append(args))
        with self.assertRaises(errors.FloodWaitError):
            await pool.part(2, None, 0)
        self.assertEqual(client._flood_waited_requests, {})
        self.assertEqual(pool.limit.limit, 8)
        self.assertEqual(reports, [(16, 8, 'Telegram asked to wait 40 s')])
        self.assertEqual(pool.limit.active, 0)


class TransferWithPartsTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_uses_the_part_stream_and_resumes_whole_parts(self):
        with tempfile.TemporaryDirectory() as temp:
            data = b'z' * (CHUNK * 3 + 10)
            path = Path(temp) / 'a.rar'
            Path(temp, 'a.rar.part').write_bytes(data[:CHUNK + 5])
            FakeSender.created = []
            client = FakeClient(data)
            opened = []
            def open_stream(message, offset, size):
                opened.append((offset, size))
                return SenderPool(client).open(message, offset, size, lambda: 2)
            gate = asyncio.Event()
            gate.set()
            with patch('tgzip.fast_download.MTProtoSender', FakeSender):
                await download(None, SimpleNamespace(media=media(len(data))),
                               {'path': str(path), 'size': len(data)}, gate, lambda *args: None,
                               open_stream=open_stream)
            self.assertEqual(opened, [(CHUNK, len(data))])
            self.assertEqual(path.read_bytes(), data)


class EnginePoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_in_downloads_use_the_pool_with_shared_read_ahead(self):
        with tempfile.TemporaryDirectory() as temp:
            engine = Engine(Path(temp), lambda *args: None)
            try:
                engine.account, engine.chat = 1, -100
                engine.dialogs = {-100: SimpleNamespace(input_entity=-100)}
                engine.settings.update(download_dir=temp, name_filter_enabled=False, skip_known=False)
                engine.store.scanned(1, -100, 5, {'document': 5, 'name': '5.zip', 'size': 10, 'path': Path(temp) / '5.zip'})
                async def get_messages(entity, ids):
                    return SimpleNamespace(document=SimpleNamespace(id=5, size=10, dc_id=4), media=None)
                engine.client = SimpleNamespace(get_messages=get_messages)
                budgets = []
                class Pool:
                    size = 4
                    limit = SimpleNamespace(limit=40, high=48)
                    stalls = 0
                    def open(self, message, offset, size, parts):
                        budgets.append(parts())
                        engine.limiter.set_limit(1)
                        budgets.append(parts())
                        return 'stream'
                    async def close(self):
                        budgets.append('closed')
                engine.pool = Pool()
                calls = []
                async def transfer(client, message, job, gate, progress, *, limiter=None, open_stream=None):
                    calls.append(open_stream(message, 0, job['size']))
                    progress(job['size'], 0)
                with patch.object(engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
                    await engine.download_queue()
                self.assertEqual(calls, ['stream'])
                # One active file may read ahead eight parts; a speed limit turns read-ahead off.
                self.assertEqual(budgets, [8, 1])
                await engine.close_pool()
                self.assertEqual(budgets[-1], 'closed')
                self.assertIsNone(engine.pool)
            finally:
                engine.store.close()


    async def test_failing_pool_falls_back_to_the_standard_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            events = []
            engine = Engine(Path(temp), lambda *args: events.append(args))
            try:
                engine.account, engine.chat = 1, -100
                engine.dialogs = {-100: SimpleNamespace(input_entity=-100)}
                engine.settings.update(download_dir=temp, name_filter_enabled=False, skip_known=False)
                for number in (1, 2):
                    engine.store.scanned(1, -100, number, {'document': number, 'name': f'{number}.zip', 'size': 10,
                                                           'path': Path(temp) / f'{number}.zip'})
                async def get_messages(entity, ids):
                    return SimpleNamespace(document=SimpleNamespace(id=ids, size=10), media=None)
                engine.client = SimpleNamespace(get_messages=get_messages)
                closed = []
                class Pool:
                    size = 4
                    async def close(self):
                        closed.append(True)
                engine.pool = Pool()
                used = []
                async def transfer(client, message, job, gate, progress, *, limiter=None, open_stream=None):
                    used.append(open_stream is not None)
                    if open_stream is not None:
                        raise AttributeError('changed Telethon internals')
                    progress(job['size'], 0)
                with patch.object(engine, 'checker', return_value=None), patch('tgzip.engine.download', transfer):
                    await engine.download_queue()
                self.assertEqual([job['state'] for job in engine.store.jobs(1, -100)], ['done', 'done'])
                self.assertEqual(used.count(True), 1)
                self.assertEqual(closed, [True])
                self.assertIsNone(engine.pool)
                self.assertTrue(any('Faster download connections failed (AttributeError)' in str(event[1])
                                    for event in events if event[0] == 'log'))
            finally:
                engine.store.close()


if __name__ == '__main__':
    unittest.main()
