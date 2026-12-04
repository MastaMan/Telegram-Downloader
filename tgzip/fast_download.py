"""Faster downloads: several connections per Telegram data centre and several parts in flight.

Telethon's ``iter_download`` requests one 512 KB part at a time per file, and every
file from a data centre shares one connection, so the round trip and that single
connection limit the speed, even for Premium accounts. Official Telegram clients
open several download connections per data centre and keep several parts in
flight. This module does the same with Telethon's own building blocks: the
account's authorization key in its home data centre, and one exported
authorization per other data centre, reused by all of that centre's connections.
"""
import asyncio
from collections import deque
import copy
import time

from telethon import errors, utils
from telethon.network import MTProtoSender
from telethon.tl import functions
from telethon.tl.alltlobjects import LAYER

from .storage import CHUNK

CONNECTIONS_PER_DC = 4
# Parts requested at once across all files: start, floor and ceiling of the adaptive limit.
PARTS_START, PARTS_MIN, PARTS_MAX = 16, 4, 48
PARTS_PER_FILE = (1, 8)
# A part that has not arrived by then is requested again over the next connection.
PART_TIMEOUT = 15
PART_ATTEMPTS = 3
FLOOD_WAITS = (errors.FloodWaitError, errors.FloodPremiumWaitError)


def forget_file_wait(client):
    """Telethon remembers a wait per request type, not per file. Telegram may keep
    answering one file with short waits while it sends every other file at once;
    the remembered wait would then fail every other file's parts at once, without
    asking Telegram. Each file asks for itself and gets its own answer."""
    waits = getattr(client, '_flood_waited_requests', None)
    if isinstance(waits, dict):
        waits.pop(functions.upload.GetFileRequest.CONSTRUCTOR_ID, None)


def parts_per_file(active, limited=False, budget=PARTS_START):
    """Read-ahead of one file: its share of the in-flight budget; a speed limit disables it."""
    if limited:
        return 1
    low, high = PARTS_PER_FILE
    return max(low, min(high, budget // max(1, active)))


class AdaptiveLimit:
    """How many parts may be in flight at once, adapted to Telegram's answers.

    A Telegram wait halves the limit once per wait (requests that fail during
    the same wait do not halve it again). After a whole limit's worth of parts
    arrive without a wait or a stall, the limit grows by two, up to the ceiling.
    A stalled part lowers it by a quarter.
    """
    def __init__(self, start=PARTS_START, low=PARTS_MIN, high=PARTS_MAX, clock=time.monotonic, report=None):
        self.limit, self.low, self.high, self.clock = start, low, high, clock
        self.report = report or (lambda old, new, reason: None)
        self.active = 0
        self.streak = 0
        self.calm_after = 0.0
        self.changed = asyncio.Condition()

    async def acquire(self):
        async with self.changed:
            await self.changed.wait_for(lambda: self.active < self.limit)
            self.active += 1

    async def release(self):
        async with self.changed:
            self.active -= 1
            self.changed.notify_all()

    def set(self, value, reason):
        value = max(self.low, min(self.high, value))
        if value != self.limit:
            old, self.limit = self.limit, value
            self.report(old, value, reason)
        self.streak = 0

    async def success(self):
        self.streak += 1
        if self.streak >= self.limit and self.clock() >= self.calm_after and self.limit < self.high:
            self.set(self.limit + 2, 'no Telegram waits')
            async with self.changed:
                self.changed.notify_all()

    def flood(self, seconds):
        now = self.clock()
        if now >= self.calm_after:
            self.set(self.limit // 2, f'Telegram asked to wait {seconds} s')
        # Growth resumes only after the wait has passed.
        self.calm_after = max(self.calm_after, now + seconds)

    def stall(self):
        self.set(self.limit - max(1, self.limit // 4), f'a part did not arrive within {PART_TIMEOUT} s')


class SenderPool:
    """Download connections of one signed-in client, created on first use."""
    def __init__(self, client, size=CONNECTIONS_PER_DC, report=None):
        self.client, self.size = client, size
        self.limit = AdaptiveLimit(report=report)
        self.stalls = 0
        self.senders = {}
        self.auth_keys = {}
        self.turns = {}
        self.locks = {}

    async def sender(self, dc_id):
        """The next connection of a data centre, round robin; closed ones reconnect."""
        async with self.locks.setdefault(dc_id, asyncio.Lock()):
            senders = self.senders.setdefault(dc_id, [])
            turn = self.turns.get(dc_id, 0)
            self.turns[dc_id] = turn + 1
            if len(senders) < self.size:
                sender = await self.create(dc_id)
                senders.append(sender)
                return sender
            sender = senders[turn % len(senders)]
            if not sender.is_connected():
                # Telethon stops reconnecting after a few failures; the key stays valid.
                await self.connect(sender, dc_id)
            return sender

    async def connect(self, sender, dc_id):
        client = self.client
        dc = await client._get_dc(dc_id)
        await sender.connect(client._connection(dc.ip_address, dc.port, dc.id, loggers=client._log,
                                                proxy=client._proxy, local_addr=client._local_addr))

    async def create(self, dc_id):
        client = self.client
        home = dc_id == client.session.dc_id
        auth_key = client.session.auth_key if home else self.auth_keys.get(dc_id)
        sender = MTProtoSender(auth_key, loggers=client._log)
        await self.connect(sender, dc_id)
        try:
            if auth_key is None:
                # Once per data centre, exactly as Telethon's own borrowed senders do.
                auth = await client(functions.auth.ExportAuthorizationRequest(dc_id))
                query = functions.auth.ImportAuthorizationRequest(id=auth.id, bytes=auth.bytes)
            else:
                query = functions.help.GetConfigRequest()
            init = copy.copy(client._init_request)
            init.query = query
            # Download connections never receive account updates.
            await sender.send(functions.InvokeWithLayerRequest(LAYER, functions.InvokeWithoutUpdatesRequest(init)))
        except BaseException:
            await sender.disconnect()
            raise
        if not home:
            self.auth_keys[dc_id] = sender.auth_key
        return sender

    async def part(self, dc_id, location, offset, limit=CHUNK):
        """One part within the shared in-flight limit; a stalled request is repeated
        over the next connection, a Telegram wait lowers the limit."""
        for attempt in range(1, PART_ATTEMPTS + 1):
            await self.limit.acquire()
            try:
                sender = await self.sender(dc_id)
                result = await asyncio.wait_for(self.client._call(
                    sender, functions.upload.GetFileRequest(location, offset, limit)), PART_TIMEOUT)
            except FLOOD_WAITS as exc:
                forget_file_wait(self.client)
                self.limit.flood(exc.seconds)
                raise
            except asyncio.TimeoutError:
                self.stalls += 1
                self.limit.stall()
                if attempt == PART_ATTEMPTS:
                    raise
                continue
            finally:
                await self.limit.release()
            await self.limit.success()
            return result.bytes

    def open(self, message, offset, size, parts=lambda: PARTS_PER_FILE[0]):
        return PartStream(self, message.media, offset, size, parts)

    async def close(self):
        senders = [sender for group in self.senders.values() for sender in group]
        self.senders.clear()
        await asyncio.gather(*(sender.disconnect() for sender in senders), return_exceptions=True)


class PartStream:
    """The parts of one file in order, with several requested at once."""
    def __init__(self, pool, media, offset, size, parts):
        self.pool, self.size, self.parts = pool, size, parts
        self.dc_id, self.location = utils.get_input_location(media)
        if offset % CHUNK:
            raise ValueError('Downloads resume at whole parts.')
        self.next = offset
        self.pending = deque()

    def __aiter__(self):
        return self

    async def __anext__(self):
        while self.next < self.size and len(self.pending) < max(1, self.parts()):
            self.pending.append(asyncio.ensure_future(self.request(self.next)))
            self.next += CHUNK
        if not self.pending:
            raise StopAsyncIteration
        data = await self.pending[0]
        self.pending.popleft()
        return data

    async def request(self, offset):
        while True:
            try:
                return await self.pool.part(self.dc_id, self.location, offset)
            except errors.FileMigrateError as exc:
                self.dc_id = exc.new_dc

    async def close(self):
        for task in self.pending:
            task.cancel()
        # Retrieve every outcome so failed read-ahead parts are not reported as lost.
        await asyncio.gather(*self.pending, return_exceptions=True)
        self.pending.clear()
