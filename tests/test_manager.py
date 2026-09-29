from electrum_aionostr import Manager, get_anything, add_event
from electrum_aionostr.key import PrivateKey

from .relay_server import RelayTestCase, make_event


class TestManager(RelayTestCase):

    async def test_manager_deduplicates_relays(self):
        manager = Manager(['wss://relay.example', 'wss://relay.example/', 'WSS://RELAY.EXAMPLE'])
        self.assertEqual(['wss://relay.example'], [relay.url for relay in manager.relays])
        await manager.close()

    async def test_query_and_publish_through_the_module_helpers(self):
        server = await self.start_relay()
        stored = make_event(kind=1)
        await server.add_event(stored.to_json_object())

        events = await get_anything({'kinds': [1]}, relays=[server.url])
        self.assertEqual([stored.id], [e.id for e in events])

        event_id = await add_event([server.url], private_key=PrivateKey().hex(), kind=1, content='hi')
        self.assertIn(event_id, server.published_ids())
