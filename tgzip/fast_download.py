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

from telethon import errors, utils
from telethon.network import MTProtoSender
from telethon.tl import functions
from telethon.tl.alltlobjects import LAYER

from .storage import CHUNK

CONNECTIONS_PER_DC = 4
# Parts requested at once across all files (20 MB), shared by the active files.
PARTS_IN_FLIGHT = 40
PARTS_PER_FILE = (2, 8)


def parts_per_file(active, limited=False):
    """Parts one file may have in flight; a speed limit disables read-ahead."""
    if limited:
        return 1
    low, high = PARTS_PER_FILE
    return max(low, min(high, PARTS_IN_FLIGHT // max(1, active)))


class SenderPool:
    """Download connections of one signed-in client, created on first use."""
    def __init__(self, client, size=CONNECTIONS_PER_DC):
        self.client, self.size = client, size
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
        sender = await self.sender(dc_id)
        result = await self.client._call(sender, functions.upload.GetFileRequest(location, offset, limit))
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
