import unittest

from electrum_aionostr.util import is_valid_relay_url


class TestUtil(unittest.TestCase):

    def test_is_valid_relay_url(self):
        for url in ('wss://relay.example', 'ws://127.0.0.1:1234', 'relay.example', 'WSS://Relay.Example/',
                    'wss://relay.example/r?u=http://x'):
            with self.subTest(url=url):
                self.assertTrue(is_valid_relay_url(url))
        for url in ('wss://', 'ws://', 'wss:///', 'http://relay.example', 'not a url',
                    'wss://relay.example:abc', None, 5):
            with self.subTest(url=url):
                self.assertFalse(is_valid_relay_url(url))
