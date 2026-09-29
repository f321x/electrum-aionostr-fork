import asyncio
import logging
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Optional, Iterable, Union, AsyncGenerator, Dict, Set, TYPE_CHECKING

from aiohttp import ClientSession

from .event import Event
from .relay import Relay, PublishResult, PublishError
from .util import normalize_url, is_valid_relay_url

if TYPE_CHECKING:
    from ssl import SSLContext
    from aiohttp_socks import ProxyConnector


class PoolClosed(Exception):
    pass


class SessionClosed(Exception):
    pass


@dataclass(frozen=True)
class RelayInfo:
    url: str
    connected: bool


class _Subscription:
    """One get_events() call. Implements relay.SubscriptionSink and never blocks the relay."""
    MAX_QUEUED_EVENTS = 1000
    MAX_SEEN_IDS = 10_000

    def __init__(self, *, filters: tuple, only_stored: bool, log: logging.Logger):
        self.sub_id = secrets.token_hex(8)
        self.filters = filters
        self.only_stored = only_stored
        self.log = log
        self._events = deque()  # type: deque[Event]
        self._seen = OrderedDict()  # type: OrderedDict[str, None]  # LRU of delivered event ids
        self._pending_eose = set()  # type: Set[str]  # relays we sent the REQ to and wait on
        self._got_req = False
        self._stored_done = False
        self._closed = False
        self._wakeup = asyncio.Event()
        self._dropped = 0

    def on_req_sent(self, url: str) -> None:
        if self.only_stored and not self._stored_done:
            self._got_req = True
            self._pending_eose.add(url)

    def on_event(self, url: str, event: Event) -> None:
        if event.id in self._seen:
            self._seen.move_to_end(event.id)
            return
        if len(self._events) >= self.MAX_QUEUED_EVENTS:
            self._dropped += 1
            if self._dropped % 100 == 1:
                self.log.warning(f"subscription {self.sub_id}: consumer too slow, dropped {self._dropped} events")
            return
        self._seen[event.id] = None
        if len(self._seen) > self.MAX_SEEN_IDS:
            self._seen.popitem(last=False)
        self._events.append(event)
        self._wakeup.set()

    def on_eose(self, url: str) -> None:
        self._relay_done(url)

    def on_disconnected(self, url: str) -> None:
        self._relay_done(url)

    def relay_removed(self, url: str) -> None:
        self._relay_done(url)

    def _relay_done(self, url: str) -> None:
        self._pending_eose.discard(url)
        if self.only_stored and self._got_req and not self._pending_eose and not self._stored_done:
            self._stored_done = True
            self._wakeup.set()

    def close(self) -> None:
        self._closed = True
        self._wakeup.set()

    async def next_event(self, inactivity_timeout: Optional[float]) -> Optional[Event]:
        """The next event, or None once the subscription is finished."""
        while True:
            if self._events:
                return self._events.popleft()
            if self._closed or self._stored_done:
                return None
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), inactivity_timeout)
            except asyncio.TimeoutError:
                return None


class NostrSession:
    """A consumer's handle on the pool: its own relay set, subscriptions and publishing."""
    EOSE_TIMEOUT_SEC = 60  # only_stored queries end after this long without any progress

    def __init__(self, pool: 'RelayPool', *, name: str, use_default_relays: bool, extra_relays: Iterable[str]):
        self.name = name
        self._pool = pool
        self._use_default_relays = use_default_relays
        self._extra_relays = pool._valid_urls(extra_relays)
        self._relays = frozenset()  # type: frozenset[str]
        self._subs = {}  # type: Dict[str, _Subscription]
        self._closed = False

    @property
    def relays(self) -> frozenset:
        return self._relays

    def connected_relays(self) -> list:
        return sorted(url for url in self._relays if self._pool._is_connected(url))

    async def wait_connected(self, timeout: Optional[float] = None) -> bool:
        """Wait until any relay of this session is connected. False on timeout."""
        self._check_open()
        self._pool._wake(self._relays)
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            changed = self._pool._state_changed
            self._check_open()
            if self.connected_relays():
                return True
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0:
                return False
            try:
                await asyncio.wait_for(changed.wait(), remaining)
            except asyncio.TimeoutError:
                return False

    async def set_extra_relays(self, urls: Iterable[str]) -> None:
        self._check_open()
        self._extra_relays = self._pool._valid_urls(urls)
        self._pool._update_session_relays(self)

    async def get_events(
        self,
        *filters: dict,
        only_stored: bool = True,
        single_event: bool = False,
        filter_future_events_sec: Optional[int] = 3600,
    ) -> AsyncGenerator[Event, None]:
        """
        Request events matching *filters (NIP-01 filters) from this session's relays.
        only_stored: finish once the relays sent all events they currently have (EOSE),
                     instead of waiting for new ones.
        """
        self._check_open()
        sub = _Subscription(filters=filters, only_stored=only_stored, log=self._pool.log)
        self._subs[sub.sub_id] = sub
        for url in self._relays:
            self._pool._relays[url].add_subscription(sub.sub_id, sub.filters, sub)
        self._pool._wake(self._relays)
        try:
            while True:
                event = await sub.next_event(self.EOSE_TIMEOUT_SEC if only_stored else None)
                if event is None:
                    return
                if filter_future_events_sec is not None and event.created_at > time.time() + filter_future_events_sec:
                    self._pool.log.debug(f"event {event.id} too far into future")
                    continue
                yield event
                if single_event:
                    return
        finally:
            # no await in here: this also runs when the generator gets garbage collected
            self._remove_subscription(sub)

    async def publish(
        self,
        event: Union[Event, dict],
        *,
        relays: Optional[Iterable[str]] = None,
        timeout: Optional[float] = None,
    ) -> PublishResult:
        """
        Publish to all relays of this session (or the given subset of them), including relays
        that connect before the deadline. Returns once the first relay accepted the event.
        Raises PublishError if none did within `timeout` (default: the pool's connect_timeout).
        Publishing continues in the background until the deadline, also to relays that leave
        this session's relay set (or after the session closed) in the meantime.
        """
        self._check_open()
        event_json = event.to_json_object() if isinstance(event, Event) else dict(event)
        if relays is None:
            targets = set(self._relays)
        else:
            targets = {normalize_url(url) for url in relays}
            if not targets <= self._relays:
                raise ValueError(f"not relays of this session: {sorted(targets - self._relays)}")
        if not targets:
            raise PublishError([], 'no relays to publish to')
        if timeout is None:
            timeout = self._pool.connect_timeout
        return await self._pool._publish(event_json, targets, timeout)

    async def close(self) -> None:
        self._close()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for sub in list(self._subs.values()):
            self._remove_subscription(sub)
            sub.close()  # wakes the consumer, its get_events() returns
        self._pool._forget_session(self)

    def _remove_subscription(self, sub: _Subscription) -> None:
        if self._subs.pop(sub.sub_id, None) is None:
            return
        for url in self._relays:
            if (relay := self._pool._relays.get(url)) is not None:
                relay.remove_subscription(sub.sub_id)

    def _wanted_relays(self) -> frozenset:
        if self._closed:
            return frozenset()
        if self._use_default_relays:
            return self._pool._default_relays | self._extra_relays
        return self._extra_relays

    def _check_open(self) -> None:
        if self._pool._closed:
            raise PoolClosed()
        if self._closed:
            raise SessionClosed(self.name)


class RelayPool:
    """
    Shares one connection per relay between all sessions of a process.
    Relays no session uses any more are closed after `linger_sec`.
    """

    def __init__(
        self,
        *,
        origin: str = 'aionostr',
        log: Optional[logging.Logger] = None,
        ssl_context: Optional['SSLContext'] = None,
        proxy: Optional['ProxyConnector'] = None,
        connect_timeout: float = 5.0,
        linger_sec: float = 180.0,
        auth_private_key: Optional[str] = None,
    ):
        self.log = log or logging.getLogger(__name__)
        self.connect_timeout = connect_timeout
        self.linger_sec = linger_sec
        self._origin = origin
        self._ssl_context = ssl_context
        self._proxy = proxy
        self._auth_private_key = auth_private_key
        self._client = None  # type: Optional[ClientSession]
        self._relays = {}  # type: Dict[str, Relay]
        self._users = {}  # type: Dict[str, Set[NostrSession]]
        self._linger_timers = {}  # type: Dict[str, asyncio.TimerHandle]
        self._sessions = set()  # type: Set[NostrSession]
        self._default_relays = frozenset()  # type: frozenset[str]
        self._proxy_lock = asyncio.Lock()
        self._state_changed = asyncio.Event()  # replaced by a new Event on every change
        self._tasks = set()  # type: Set[asyncio.Task]
        self._closed = False

    async def __aenter__(self) -> 'RelayPool':
        return self

    async def __aexit__(self, ex_type, ex, tb) -> None:
        await self.close()

    def set_default_relays(self, urls: Iterable[str]) -> None:
        self._check_open()
        self._default_relays = self._valid_urls(urls)
        for session in list(self._sessions):
            if session._use_default_relays:
                self._update_session_relays(session)

    def open_session(
        self,
        *,
        name: str = '',
        use_default_relays: bool = True,
        extra_relays: Iterable[str] = (),
    ) -> NostrSession:
        self._check_open()
        session = NostrSession(self, name=name, use_default_relays=use_default_relays, extra_relays=extra_relays)
        self._sessions.add(session)
        self._update_session_relays(session)
        return session

    async def set_proxy(self, proxy: Optional['ProxyConnector'], *, connect_timeout: float) -> None:
        """Reconnect every relay through `proxy` (None: direct). Subscriptions are kept."""
        self._check_open()
        async with self._proxy_lock:
            old_client, old_proxy = self._client, self._proxy
            self._client = None  # the next connection attempt creates one with the new proxy
            self._proxy = proxy
            self.connect_timeout = connect_timeout
            await asyncio.gather(*(relay.restart() for relay in list(self._relays.values())))
            await self._close_client(old_client, old_proxy)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for session in list(self._sessions):
            session._close()
        for handle in self._linger_timers.values():
            handle.cancel()
        self._linger_timers.clear()
        relays = list(self._relays.values())
        self._relays.clear()
        await asyncio.gather(*(relay.close() for relay in relays))
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_client(self._client, self._proxy)
        self._client = self._proxy = None
        self._notify_state_change()

    # --- internals, used by NostrSession ---

    def _get_client_session(self) -> ClientSession:
        if self._client is None:
            if self._proxy is not None:
                self._client = ClientSession(connector=self._proxy, connector_owner=True)
            else:
                self._client = ClientSession()
        return self._client

    @staticmethod
    async def _close_client(client: Optional[ClientSession], proxy: Optional['ProxyConnector']) -> None:
        if client is not None:
            await client.close()  # also closes the proxy connector it owns
        elif proxy is not None:
            await proxy.close()

    def _update_session_relays(self, session: NostrSession) -> None:
        # synchronous: subscriptions must not change while we iterate them
        old, new = session._relays, session._wanted_relays()
        for url in new - old:
            relay = self._acquire(url, session)
            for sub in session._subs.values():
                relay.add_subscription(sub.sub_id, sub.filters, sub)
        for url in old - new:
            relay = self._relays.get(url)
            for sub in session._subs.values():
                if relay is not None:
                    relay.remove_subscription(sub.sub_id)
                sub.relay_removed(url)
            self._release(url, session)
        session._relays = new
        self._notify_state_change()

    def _forget_session(self, session: NostrSession) -> None:
        for url in session._relays:
            self._release(url, session)
        session._relays = frozenset()
        self._sessions.discard(session)
        self._notify_state_change()

    def _acquire(self, url: str, session: NostrSession) -> Relay:
        if (handle := self._linger_timers.pop(url, None)) is not None:
            handle.cancel()
        relay = self._relays.get(url)
        if relay is None:
            relay = Relay(
                url,
                get_client_session=self._get_client_session,
                get_connect_timeout=lambda: self.connect_timeout,
                on_state_change=self._notify_state_change,
                origin=self._origin,
                auth_private_key=self._auth_private_key,
                ssl_context=self._ssl_context,
                log=self.log,
            )
            self._relays[url] = relay
            relay.start()
        else:
            relay.wake()
        self._users.setdefault(url, set()).add(session)
        return relay

    def _release(self, url: str, session: NostrSession) -> None:
        users = self._users.get(url)
        if users is not None:
            users.discard(session)
            if users:
                return
            del self._users[url]
        if self._closed or url not in self._relays:
            return
        if (handle := self._linger_timers.pop(url, None)) is not None:
            handle.cancel()
        if self.linger_sec <= 0:
            self._expire(url)
        else:
            self._linger_timers[url] = asyncio.get_running_loop().call_later(self.linger_sec, self._expire, url)

    def _expire(self, url: str) -> None:
        self._linger_timers.pop(url, None)
        if self._users.get(url):
            return
        # remove it synchronously, so that a session acquiring this url from now on gets a new relay
        relay = self._relays.pop(url, None)
        if relay is not None:
            self._spawn(relay.close())

    async def _publish(self, event_json: dict, targets: Set[str], timeout: float) -> PublishResult:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        first_accepted = loop.create_future()
        results = []

        async def publish_to(relay: Relay) -> None:
            result = None
            if not relay.connected.is_set():
                try:
                    await asyncio.wait_for(relay.connected.wait(), max(0.0, deadline - loop.time()))
                except asyncio.TimeoutError:
                    result = PublishResult(relay.url, False, 'not connected')
            if result is None:
                result = await relay.publish(event_json, timeout=max(0.0, deadline - loop.time()))
            results.append(result)
            if result.accepted and not first_accepted.done():
                first_accepted.set_result(result)

        tasks = []
        for url in targets:
            relay = self._relays[url]
            relay.wake()
            tasks.append(self._spawn(publish_to(relay)))  # pool-owned: late relays still get it
        all_done = asyncio.ensure_future(asyncio.wait(tasks))
        try:
            await asyncio.wait({first_accepted, all_done}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            all_done.cancel()  # does not cancel the publish tasks themselves
        if first_accepted.done():
            return first_accepted.result()
        raise PublishError(results)

    def _is_connected(self, url: str) -> bool:
        relay = self._relays.get(url)
        return relay is not None and relay.connected.is_set()

    def _wake(self, urls: Iterable[str]) -> None:
        for url in urls:
            if (relay := self._relays.get(url)) is not None:
                relay.wake()

    def _notify_state_change(self) -> None:
        event, self._state_changed = self._state_changed, asyncio.Event()
        event.set()

    def _valid_urls(self, urls: Iterable[str]) -> frozenset:
        if isinstance(urls, str):
            raise TypeError("expected an iterable of relay urls, not a str")
        valid = set()
        for url in urls:
            if not is_valid_relay_url(url):
                self.log.info(f"ignoring invalid relay url: {url!r:.100}")
                continue
            valid.add(normalize_url(url))
        return frozenset(valid)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.log.warning("background task failed", exc_info=task.exception())

    def _check_open(self) -> None:
        if self._closed:
            raise PoolClosed()


class NotInitialized(Exception):
    pass


class Manager:
    """
    Compatibility wrapper around a private RelayPool with a single session: the relays given
    here, no default relays, and connections closed as soon as they are not used any more.
    """

    def __init__(
        self,
        relays: Optional[Iterable[str]] = None,
        origin: Optional[str] = 'aionostr',
        private_key: Optional[str] = None,
        log: Optional[logging.Logger] = None,
        ssl_context: Optional['SSLContext'] = None,
        proxy: Optional['ProxyConnector'] = None,
        connect_timeout: Optional[float] = None,
    ):
        self.log = log or logging.getLogger(__name__)
        self._pool = RelayPool(
            origin=origin or 'aionostr',
            log=self.log,
            ssl_context=ssl_context,
            proxy=proxy,
            connect_timeout=connect_timeout or (10 if proxy else 5),
            linger_sec=0,
            auth_private_key=private_key or None,
        )
        self._relay_urls = sorted(self._pool._valid_urls(relays or []))
        self._session = None  # type: Optional[NostrSession]
        self._connect_lock = asyncio.Lock()
        self.connected = False

    @property
    def relays(self) -> list:
        urls = sorted(self._session.relays) if self._session is not None else self._relay_urls
        return [RelayInfo(url, self._pool._is_connected(url)) for url in urls]

    async def connect(self) -> None:
        """Returns once every relay connected or failed its first attempt (bounded by connect_timeout)."""
        async with self._connect_lock:
            if self.connected:
                return
            if self._session is None:
                self._session = self._pool.open_session(
                    name='manager', use_default_relays=False, extra_relays=self._relay_urls)
            waiters = [asyncio.ensure_future(self._pool._relays[url].first_attempt_done.wait())
                       for url in self._session.relays]
            try:
                if waiters:
                    await asyncio.wait(waiters, timeout=self._pool.connect_timeout)
            finally:
                for waiter in waiters:
                    waiter.cancel()
            self.connected = True
            self.log.info("Connected to %d out of %d relays", len(self._session.connected_relays()), len(waiters))

    async def close(self) -> None:
        await self._pool.close()
        self.connected = False

    async def __aenter__(self) -> 'Manager':
        try:
            await self.connect()
        except BaseException:
            await self.close()  # __aexit__ does not run if __aenter__ raises
            raise
        return self

    async def __aexit__(self, ex_type, ex, tb) -> None:
        await self.close()

    async def get_events(
        self,
        *filters: dict,
        only_stored: bool = True,
        single_event: bool = False,
        filter_future_events_sec: Optional[int] = 3600,
    ) -> AsyncGenerator[Event, None]:
        await self.connect()
        async for event in self._session.get_events(
                *filters, only_stored=only_stored, single_event=single_event,
                filter_future_events_sec=filter_future_events_sec):
            yield event

    async def add_event(self, event: Union[Event, dict]) -> str:
        """Publish the event, returns its id. Raises PublishError if no relay accepted it."""
        await self.connect()
        await self._session.publish(event)
        return event.id if isinstance(event, Event) else event['id']

    async def update_relays(self, relays: Iterable[str]) -> None:
        if not self.connected:
            raise NotInitialized("Manager is not connected")
        await self._session.set_extra_relays(relays)
