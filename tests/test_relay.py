import asyncio
import json
from unittest import mock

from aiohttp import ClientSession

from electrum_aionostr.event import Event
from electrum_aionostr.key import PrivateKey
from electrum_aionostr.relay import Relay, PublishResult

from .relay_server import RelayTestCase, make_event


class RecordingSink:
    def __init__(self):
        self.events = []

    def on_req_sent(self, url): pass
    def on_event(self, url, event): self.events.append(event)
    def on_eose(self, url): pass
    def on_disconnected(self, url): pass


class TestRelay(RelayTestCase):

    async def start_client(self, url: str) -> Relay:
        client = ClientSession()
        self.addAsyncCleanup(client.close)
        relay = Relay(url, get_client_session=lambda: client, get_connect_timeout=lambda: 2)
        self.addAsyncCleanup(relay.close)
        relay.start()
        return relay

    async def test_reconnect_resends_only_active_subscriptions(self):
        server = await self.start_relay()
        relay = await self.start_client(server.url)
        active, removed = RecordingSink(), RecordingSink()
        relay.add_subscription('active', [{'kinds': [1]}], active)
        relay.add_subscription('removed', [{'kinds': [2]}], removed)
        await self.wait_until(relay.connected.is_set)
        relay.remove_subscription('removed')
        await self.wait_until(lambda: server.closes())

        await server.drop_all()
        await self.wait_until(lambda: len(server.reqs()) == 3)

        self.assertEqual(['active', 'removed', 'active'], [m[1] for m in server.reqs()])
        event = make_event(kind=1)
        await server.add_event(event.to_json_object())
        await self.wait_until(lambda: active.events)
        self.assertEqual([event.id], [e.id for e in active.events])

    async def test_publish_reports_what_the_relay_answered(self):
        server = await self.start_relay()
        relay = await self.start_client(server.url)
        await self.wait_until(relay.connected.is_set)

        self.assertEqual(PublishResult(relay.url, True, ''), await relay.publish(make_event().to_json_object(), 2))
        server.ok_mode = 'reject'
        result = await relay.publish(make_event().to_json_object(), 2)
        self.assertFalse(result.accepted)
        self.assertIn('blocked', result.message)
        server.ok_mode = 'silent'
        result = await relay.publish(make_event().to_json_object(), 0.2)
        self.assertEqual(PublishResult(relay.url, False, 'timeout'), result)
        # a dropped connection answers pending publishes right away instead of after the timeout
        pending = asyncio.create_task(relay.publish(make_event().to_json_object(), 10))
        await self.wait_until(lambda: len(server.published_ids()) == 4)
        await server.drop_all()
        result = await asyncio.wait_for(pending, 2)
        self.assertEqual(PublishResult(relay.url, False, 'disconnected'), result)

    async def test_bad_messages_are_dropped_without_stalling_the_connection(self):
        server = await self.start_relay()
        relay = await self.start_client(server.url)
        sink = RecordingSink()
        relay.add_subscription('sub', [{'kinds': [1]}], sink)
        await self.wait_until(relay.connected.is_set)

        await server.send_raw('not json')
        await server.send_raw('["EVENT", "sub", {"garbage": true}]')
        # validly signed, but verifying the malformed delegation tag raises
        key = PrivateKey()
        unsigned = Event(pubkey=key.public_key.hex(), kind=1, tags=[['delegation', 'x']])
        sig = Event._sign_event_id(private_key_hex=key.hex(), event_id=unsigned.id)
        await server.send_raw(json.dumps(['EVENT', 'sub', dict(unsigned.to_json_object(), sig=sig)]))
        good = make_event(kind=1)
        await server.add_event(good.to_json_object())

        # used to stall 5 s per bad message
        await self.wait_until(lambda: sink.events, timeout=2)
        self.assertEqual([good.id], [e.id for e in sink.events])
        self.assertEqual(1, server.connections)  # and did not drop the connection over it

    async def test_restart_replaces_the_connection_and_skips_backoff(self):
        server = await self.start_relay()
        relay = await self.start_client(server.url)
        await self.wait_until(relay.connected.is_set)

        await relay.restart()  # e.g. after a proxy change: the old socket must not stay around
        await self.wait_until(lambda: server.connections == 2 and server.open_sockets == 1)

        with mock.patch.object(Relay, 'BACKOFF_BASE_SEC', 30), mock.patch.object(Relay, 'BACKOFF_MAX_SEC', 30):
            await server.drop_all()
            await self.wait_until(lambda: not relay.connected.is_set())
            await asyncio.sleep(0.05)  # now sleeping in backoff
            await relay.restart()
            await self.wait_until(relay.connected.is_set, timeout=2)
        self.assertEqual(3, server.connections)
