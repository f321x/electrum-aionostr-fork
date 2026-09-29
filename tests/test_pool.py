import asyncio
from unittest import mock

from electrum_aionostr.pool import NostrSession, PoolClosed, _Subscription
from electrum_aionostr.relay import Relay, PublishError

from .relay_server import RelayTestCase, make_event, collect


class TestRelayPool(RelayTestCase):

    async def test_sessions_share_one_connection_per_relay(self):
        server = await self.start_relay()
        pool = self.new_pool()
        first = pool.open_session(use_default_relays=False, extra_relays=[server.url])
        second = pool.open_session(use_default_relays=False, extra_relays=[server.url.upper() + '/'])
        got_first, got_second = [], []
        collect(first.get_events({'kinds': [1]}, only_stored=False), got_first)
        collect(second.get_events({'kinds': [2]}, only_stored=False), got_second)
        await self.wait_until(lambda: len(server.reqs()) == 2)

        kind1, kind2 = make_event(kind=1), make_event(kind=2)
        await server.add_event(kind1.to_json_object())
        await server.add_event(kind2.to_json_object())
        await self.wait_until(lambda: got_first and got_second)

        self.assertEqual([kind1.id], [e.id for e in got_first])
        self.assertEqual([kind2.id], [e.id for e in got_second])
        self.assertEqual(1, server.connections)

    async def test_session_only_uses_its_own_relays(self):
        mine, other = await self.start_relay(), await self.start_relay()
        pool = self.new_pool()
        session = pool.open_session(use_default_relays=False, extra_relays=[mine.url])
        other_session = pool.open_session(use_default_relays=False, extra_relays=[other.url])
        self.assertTrue(await other_session.wait_connected(2))

        collect(session.get_events({'kinds': [7]}, only_stored=False), [])
        await self.wait_until(lambda: mine.reqs())
        event = make_event(kind=7)
        await session.publish(event)

        self.assertIn(event.id, mine.published_ids())
        self.assertEqual([], other.reqs())
        self.assertEqual([], other.published_ids())

    async def test_unused_relay_lingers_then_closes(self):
        server = await self.start_relay()
        pool = self.new_pool(linger_sec=0.5)
        session = pool.open_session(use_default_relays=False, extra_relays=[server.url])
        self.assertTrue(await session.wait_connected(2))
        await session.close()

        session = pool.open_session(use_default_relays=False, extra_relays=[server.url])
        self.assertTrue(await session.wait_connected(0.1))  # still connected, reused
        self.assertEqual(1, server.connections)
        await session.close()
        await self.wait_until(lambda: server.open_sockets == 0)

        session = pool.open_session(use_default_relays=False, extra_relays=[server.url])
        self.assertTrue(await session.wait_connected(2))  # a fresh relay, not the closed one
        self.assertEqual(2, server.connections)

    async def test_relay_that_was_down_is_woken_when_needed_and_keeps_subscriptions(self):
        server = await self.start_relay()
        server.refuse = True
        with mock.patch.object(Relay, 'BACKOFF_BASE_SEC', 30), mock.patch.object(Relay, 'BACKOFF_MAX_SEC', 30):
            pool = self.new_pool()
            listener = pool.open_session(use_default_relays=False, extra_relays=[server.url])
            got = []
            collect(listener.get_events({'kinds': [1]}, only_stored=False), got)
            await self.wait_until(lambda: server.handshakes == 1)
            await asyncio.sleep(0.05)  # now sleeping in backoff

            server.refuse = False
            newcomer = pool.open_session(use_default_relays=False, extra_relays=[server.url])
            self.assertTrue(await newcomer.wait_connected(2))  # without waking: 30 s

            event = make_event(kind=1)
            await server.add_event(event.to_json_object())
            await self.wait_until(lambda: got)
            self.assertEqual([event.id], [e.id for e in got])

    async def test_consumer_that_stops_reading_does_not_block_others(self):
        server = await self.start_relay()
        pool = self.new_pool()
        session = pool.open_session(use_default_relays=False, extra_relays=[server.url])

        async def read_one_then_stall():  # like psbt_nostr waiting for the user
            async for _event in session.get_events({'kinds': [1]}, only_stored=False):
                await asyncio.Event().wait()

        with mock.patch.object(_Subscription, 'MAX_QUEUED_EVENTS', 5):
            asyncio.create_task(read_one_then_stall())
            got = []
            collect(session.get_events({'kinds': [2]}, only_stored=False), got)
            await self.wait_until(lambda: len(server.reqs()) == 2)
            for _ in range(20):
                await server.add_event(make_event(kind=1).to_json_object())
            wanted = make_event(kind=2)
            await server.add_event(wanted.to_json_object())
            await self.wait_until(lambda: got)
        self.assertEqual([wanted.id], [e.id for e in got])

    async def test_publish_results(self):
        accepting, rejecting = await self.start_relay(), await self.start_relay()
        rejecting.ok_mode = 'reject'
        pool = self.new_pool()
        both = pool.open_session(use_default_relays=False, extra_relays=[accepting.url, rejecting.url])
        await self.wait_until(lambda: len(both.connected_relays()) == 2)
        result = await both.publish(make_event())
        self.assertEqual(accepting.url, result.url)

        only_rejecting = pool.open_session(use_default_relays=False, extra_relays=[rejecting.url])
        with self.assertRaises(PublishError) as ctx:
            await only_rejecting.publish(make_event())
        self.assertIn('blocked', str(ctx.exception))
        rejecting.ok_mode = 'silent'
        with self.assertRaises(PublishError):
            await only_rejecting.publish(make_event(), timeout=0.3)

        no_relays = pool.open_session(use_default_relays=False)
        with self.assertRaises(PublishError):
            await asyncio.wait_for(no_relays.publish(make_event(), timeout=10), 1)  # fails right away

    async def test_publish_also_reaches_relays_that_connect_later(self):
        fast, late = await self.start_relay(), await self.start_relay()
        late.refuse = True
        pool = self.new_pool()
        session = pool.open_session(use_default_relays=False, extra_relays=[fast.url, late.url])
        await self.wait_until(lambda: session.connected_relays() == [fast.url])

        event = make_event()
        result = await session.publish(event, timeout=3)
        self.assertEqual(fast.url, result.url)
        late.refuse = False
        await self.wait_until(lambda: event.id in late.published_ids())

    async def test_stored_query_does_not_wait_for_down_or_silent_relays(self):
        stored = make_event(kind=1)
        up, down, silent = await self.start_relay(), await self.start_relay(), await self.start_relay()
        down.refuse = True
        silent.send_eose = False
        for relay in (up, silent):
            await relay.add_event(stored.to_json_object())
        pool = self.new_pool()

        session = pool.open_session(use_default_relays=False, extra_relays=[up.url, down.url])
        await self.wait_until(lambda: session.connected_relays() == [up.url])
        events = [e async for e in session.get_events({'kinds': [1]})]
        self.assertEqual([stored.id], [e.id for e in events])
        await self.wait_until(lambda: up.closes())  # a finished query does not stay subscribed

        with mock.patch.object(NostrSession, 'EOSE_TIMEOUT_SEC', 0.5):
            session = pool.open_session(use_default_relays=False, extra_relays=[up.url, silent.url])
            await self.wait_until(lambda: len(session.connected_relays()) == 2)
            events = await asyncio.wait_for(self.drain(session.get_events({'kinds': [1]})), 2)
        self.assertEqual([stored.id], [e.id for e in events])  # once, although both relays sent it

    async def test_relay_changes_and_proxy_switch_keep_subscriptions(self):
        first, second = await self.start_relay(), await self.start_relay()
        pool = self.new_pool()
        pool.set_default_relays([first.url])
        session = pool.open_session()  # follows the default relays
        got = []
        collect(session.get_events({'kinds': [1]}, only_stored=False), got)
        await self.wait_until(lambda: first.reqs())

        pool.set_default_relays([second.url])
        await self.wait_until(lambda: second.reqs() and first.closes())
        await session.set_extra_relays(['not a relay url', 'http://example.com', first.url])
        self.assertEqual({first.url, second.url}, session.relays)
        await self.wait_until(lambda: len(session.connected_relays()) == 2)

        await pool.set_proxy(None, connect_timeout=2)
        await self.wait_until(lambda: first.connections == 2 and second.connections == 2)
        event = make_event(kind=1)
        await second.add_event(event.to_json_object())
        await self.wait_until(lambda: got)
        self.assertEqual([event.id], [e.id for e in got])

    async def test_close_releases_waiting_consumers_and_stops_everything(self):
        server = await self.start_relay()
        pool = self.new_pool()
        session = pool.open_session(use_default_relays=False, extra_relays=[server.url])
        consumer = asyncio.create_task(self.drain(session.get_events({'kinds': [1]}, only_stored=False)))
        await self.wait_until(lambda: server.reqs())

        await pool.close()

        self.assertEqual([], await asyncio.wait_for(consumer, 1))  # returned normally
        await self.wait_until(lambda: server.open_sockets == 0)
        ours = [t for t in asyncio.all_tasks()
                if t.get_coro().__qualname__.split('.')[0] in ('Relay', 'RelayPool', 'NostrSession')]
        self.assertEqual([], ours)
        with self.assertRaises(PoolClosed):
            await session.publish(make_event())

    @staticmethod
    async def drain(gen) -> list:
        return [event async for event in gen]
