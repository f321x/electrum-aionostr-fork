"""An in-process nostr relay (NIP-01 subset) and a test base class for relay/pool tests."""
import asyncio
import json
import unittest
from typing import TYPE_CHECKING
from unittest import mock

from aiohttp import web, WSMsgType

from electrum_aionostr.event import Event, create_event
from electrum_aionostr.key import PrivateKey
from electrum_aionostr.relay import Relay

if TYPE_CHECKING:
    from electrum_aionostr.pool import RelayPool


def matches(flt: dict, event: dict) -> bool:
    if 'ids' in flt and event['id'] not in flt['ids']:
        return False
    if 'kinds' in flt and event['kind'] not in flt['kinds']:
        return False
    if 'authors' in flt and event['pubkey'] not in flt['authors']:
        return False
    if 'since' in flt and event['created_at'] < flt['since']:
        return False
    for key, values in flt.items():
        if key.startswith('#'):
            if not any(len(tag) > 1 and tag[0] == key[1:] and tag[1] in values for tag in event['tags']):
                return False
    return True


class LocalRelay:
    """
    A relay on 127.0.0.1. Switches:
      refuse:    reject websocket handshakes (the relay looks down)
      ok_mode:   'accept' | 'reject' | 'silent' (never answers EVENTs)
      send_eose: answer REQs with EOSE after the stored events
    """

    def __init__(self):
        self.events = []  # stored events (dicts)
        self.received = []  # every message clients sent us, parsed
        self.handshakes = 0  # websocket upgrade attempts, including refused ones
        self.connections = 0  # accepted websocket connections
        self.refuse = False
        self.ok_mode = 'accept'
        self.send_eose = True
        self.url = None
        self._sockets = {}  # type: dict[web.WebSocketResponse, dict[str, list]]
        self._runner = None

    @property
    def open_sockets(self) -> int:
        return len(self._sockets)

    def reqs(self) -> list:
        return [m for m in self.received if m[0] == 'REQ']

    def closes(self) -> list:
        return [m for m in self.received if m[0] == 'CLOSE']

    def published_ids(self) -> list:
        return [m[1]['id'] for m in self.received if m[0] == 'EVENT']

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get('/', self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, '127.0.0.1', 0)
        await site.start()
        self.url = f'ws://127.0.0.1:{self._runner.addresses[0][1]}'

    async def stop(self) -> None:
        await self.drop_all()
        await self._runner.cleanup()

    async def drop_all(self) -> None:
        for ws in list(self._sockets):
            await ws.close()

    async def send_raw(self, text: str) -> None:
        for ws in list(self._sockets):
            await ws.send_str(text)

    async def add_event(self, event: dict) -> None:
        """Store the event and send it to matching subscriptions, like a client published it."""
        self.events.append(event)
        for ws, subs in list(self._sockets.items()):
            for sub_id, filters in list(subs.items()):
                if any(matches(f, event) for f in filters):
                    await ws.send_json(['EVENT', sub_id, event])

    async def _handle(self, request):
        self.handshakes += 1
        if self.refuse:
            return web.Response(status=503)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        subs = self._sockets[ws] = {}
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    message = json.loads(msg.data)
                    self.received.append(message)
                    await self._on_message(ws, subs, message)
        finally:
            self._sockets.pop(ws, None)
        return ws

    async def _on_message(self, ws, subs: dict, message: list) -> None:
        if message[0] == 'REQ':
            sub_id, filters = message[1], message[2:]
            subs[sub_id] = filters
            for event in list(self.events):
                if any(matches(f, event) for f in filters):
                    await ws.send_json(['EVENT', sub_id, event])
            if self.send_eose:
                await ws.send_json(['EOSE', sub_id])
        elif message[0] == 'CLOSE':
            subs.pop(message[1], None)
        elif message[0] == 'EVENT' and self.ok_mode != 'silent':
            event = message[1]
            accepted = self.ok_mode == 'accept'
            await ws.send_json(['OK', event['id'], accepted, '' if accepted else 'blocked: test relay'])
            if accepted:
                await self.add_event(event)


def make_event(kind: int = 1, content: str = 'test', tags=None) -> Event:
    return create_event(PrivateKey(), kind=kind, content=content, tags=tags)


def collect(gen, into: list) -> asyncio.Task:
    """Consume an event generator in the background."""
    async def run():
        async for event in gen:
            into.append(event)
    return asyncio.create_task(run())


class RelayTestCase(unittest.IsolatedAsyncioTestCase):
    """Shrinks the relay supervisor's timings so that reconnect tests are fast."""

    async def asyncSetUp(self):
        fast = dict(BACKOFF_BASE_SEC=0.05, BACKOFF_MAX_SEC=0.2, WAKE_MIN_INTERVAL_SEC=0.0,
                    DELAY_INC_MSG_PROCESSING_SLEEP=0.0)
        for name, value in fast.items():
            patcher = mock.patch.object(Relay, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def start_relay(self) -> LocalRelay:
        relay = LocalRelay()
        await relay.start()
        self.addAsyncCleanup(relay.stop)
        return relay

    def new_pool(self, **kwargs) -> 'RelayPool':
        from electrum_aionostr.pool import RelayPool
        kwargs.setdefault('connect_timeout', 2)
        pool = RelayPool(**kwargs)
        self.addAsyncCleanup(pool.close)
        return pool

    async def wait_until(self, predicate, timeout: float = 3.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail("condition not reached in time")
            await asyncio.sleep(0.01)
