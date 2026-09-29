import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Optional, Callable, Dict, Sequence, Protocol, Tuple, TYPE_CHECKING

from aiohttp import WSMsgType

from .event import Event, create_event
from .key import PrivateKey
from .util import normalize_url

try:
    import orjson
    loads = orjson.loads
    dumps = lambda obj: orjson.dumps(obj).decode()  # orjson.dumps returns bytes
except ImportError:
    import json
    loads = json.loads
    dumps = json.dumps

if TYPE_CHECKING:
    from ssl import SSLContext
    from aiohttp import ClientSession, ClientWebSocketResponse


AUTH_EVENT_KIND = 22242  # NIP-42


@dataclass(frozen=True)
class PublishResult:
    url: str
    accepted: bool
    message: str


class PublishError(Exception):
    """No relay accepted the event. `results` holds what each relay answered."""

    def __init__(self, results: Sequence[PublishResult], reason: str = ''):
        self.results = list(results)
        details = '; '.join(f"{r.url}: {r.message or 'rejected'}" for r in self.results)
        msg = reason or 'event was not accepted by any relay'
        super().__init__(f"{msg} ({details})" if details else msg)


class SubscriptionSink(Protocol):
    """Receives what one relay delivers for one subscription. Implementations must not block."""
    def on_req_sent(self, url: str) -> None: ...
    def on_event(self, url: str, event: Event) -> None: ...
    def on_eose(self, url: str) -> None: ...
    def on_disconnected(self, url: str) -> None: ...


class Relay:
    """
    One websocket connection to a relay. A single supervisor task owns the connection and
    reconnects with backoff; subscriptions are kept and re-sent after every reconnect.
    Created and shared by RelayPool.
    """
    DELAY_INC_MSG_PROCESSING_SLEEP = 0.005  # seconds between messages, mitigates CPU-DoS (sigchecks)
    MAX_MESSAGE_LEN = 64000
    HEARTBEAT_SEC = 30.0  # aiohttp pings; a connection without pong is considered dead
    BACKOFF_BASE_SEC = 1.0
    BACKOFF_MAX_SEC = 300.0
    BACKOFF_RESET_AFTER_SEC = 60.0  # connected at least this long -> backoff starts from scratch
    WAKE_MIN_INTERVAL_SEC = 10.0  # rate limit for skipping a backoff sleep on demand
    CLOSE_TIMEOUT_SEC = 2.0

    def __init__(
        self,
        url: str,
        *,
        get_client_session: Callable[[], 'ClientSession'],
        get_connect_timeout: Callable[[], float],
        on_state_change: Callable[[], None] = lambda: None,
        origin: str = 'aionostr',
        auth_private_key: Optional[str] = None,
        ssl_context: Optional['SSLContext'] = None,
        log: Optional[logging.Logger] = None,
    ):
        self.url = normalize_url(url)
        self.log = log or logging.getLogger(__name__)
        self._get_client_session = get_client_session
        self._get_connect_timeout = get_connect_timeout
        self._on_state_change = on_state_change
        self._origin = origin
        self._auth_private_key = auth_private_key
        self._ssl_context = ssl_context
        self.connected = asyncio.Event()  # set once all subscriptions were (re-)sent
        self.first_attempt_done = asyncio.Event()  # the first connection attempt succeeded or failed
        self._subs = {}  # type: Dict[str, Tuple[Tuple[dict, ...], SubscriptionSink]]
        self._pending_oks = {}  # type: Dict[str, asyncio.Future]
        self._ws = None  # type: Optional[ClientWebSocketResponse]  # set while REQ/CLOSE can be sent
        self._auth_key = None  # type: Optional[PrivateKey]  # random, per websocket
        self._send_lock = asyncio.Lock()
        self._supervisor = None  # type: Optional[asyncio.Task]
        self._tasks = set()  # type: set[asyncio.Task]
        self._closed = False
        self._generation = 0  # bumped by restart(), an older supervisor must stop
        self._attempt = 0
        self._in_backoff = False
        self._wake_event = asyncio.Event()
        self._last_wake = float('-inf')

    def start(self) -> None:
        assert self._supervisor is None and not self._closed
        self._supervisor = self._start_supervisor()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks = [t for t in (self._supervisor, *self._tasks) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def wake(self) -> None:
        """If we are waiting in backoff, try to connect right away (rate-limited)."""
        if not self._in_backoff:
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_wake < self.WAKE_MIN_INTERVAL_SEC:
            return
        self._last_wake = now
        self._wake_event.set()

    async def restart(self) -> None:
        """Abort whatever the supervisor is doing (backoff, connecting, connected) and reconnect now."""
        if self._closed:
            return
        old = self._supervisor
        self._generation += 1
        try:
            if old is not None:
                old.cancel()
                await asyncio.wait({old})
        finally:
            if not self._closed and self._supervisor is old:
                self._attempt = 0
                self._supervisor = self._start_supervisor()

    def add_subscription(self, sub_id: str, filters: Sequence[dict], sink: SubscriptionSink) -> None:
        self._subs[sub_id] = (tuple(filters), sink)
        if (ws := self._ws) is not None:
            self._spawn(self._send_req(sub_id, ws))
        # otherwise the supervisor sends it once connected

    def remove_subscription(self, sub_id: str) -> None:
        if self._subs.pop(sub_id, None) is None:
            return
        if (ws := self._ws) is not None:
            self._spawn(self._send_close(sub_id, ws))

    async def publish(self, event: dict, timeout: float) -> PublishResult:
        """Send the event and wait for the relay's OK."""
        ws = self._ws
        if ws is None or not self.connected.is_set():
            return PublishResult(self.url, False, 'not connected')
        event_id = event['id']
        fut = self._pending_oks.get(event_id)
        if fut is None:  # concurrent publishes of the same event share one OK
            fut = self._pending_oks[event_id] = asyncio.get_running_loop().create_future()
            try:
                await self._send(["EVENT", event], ws=ws)
            except Exception as e:
                if not fut.done():
                    fut.set_result((False, f'send failed: {e!r}'))
        try:
            await asyncio.wait_for(asyncio.shield(fut), timeout)
        except asyncio.TimeoutError:
            if not fut.done():
                fut.set_result((False, 'timeout'))
        finally:
            if fut.done() and self._pending_oks.get(event_id) is fut:
                del self._pending_oks[event_id]
        accepted, message = fut.result()
        return PublishResult(self.url, accepted, message)

    # --- supervisor ---

    def _start_supervisor(self) -> asyncio.Task:
        task = asyncio.create_task(self._supervise())
        task.add_done_callback(self._on_supervisor_done)
        return task

    def _on_supervisor_done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log.error(f"{self.url}: connection supervisor died", exc_info=task.exception())

    async def _supervise(self) -> None:
        loop = asyncio.get_running_loop()
        generation = self._generation

        def superseded() -> bool:
            # checked explicitly, as before python 3.12 asyncio.wait_for can swallow a cancellation
            return self._closed or self._generation != generation

        while not superseded():
            try:
                ws = await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.debug(f"{self.url}: connection attempt failed: {e!r}")
                self.first_attempt_done.set()
                if superseded():
                    return
                await self._backoff()
                continue
            if superseded():
                await self._close_ws(ws)
                return
            connected_at = loop.time()
            try:
                await self._on_open(ws)
                self.first_attempt_done.set()
                await self._receive_loop(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.debug(f"{self.url}: connection lost: {e!r}")
            finally:
                self.first_attempt_done.set()
                try:
                    self._on_socket_closed(ws)
                finally:
                    await self._close_ws(ws)
            if loop.time() - connected_at >= self.BACKOFF_RESET_AFTER_SEC:
                self._attempt = 0
            if superseded():
                return
            await self._backoff()

    async def _connect_once(self) -> 'ClientWebSocketResponse':
        client = self._get_client_session()
        return await asyncio.wait_for(
            client.ws_connect(
                self.url,
                origin=self._origin,
                ssl=self._ssl_context if self._ssl_context is not None else True,
                heartbeat=self.HEARTBEAT_SEC,
            ),
            timeout=self._get_connect_timeout(),
        )

    async def _on_open(self, ws: 'ClientWebSocketResponse') -> None:
        # One synchronous step: every subscription added from now on sends its own REQ,
        # every earlier one is in the snapshot. Never iterate self._subs across an await.
        self._ws = ws
        self._auth_key = None
        snapshot = list(self._subs.items())
        for sub_id, (filters, sink) in snapshot:
            if sub_id not in self._subs:  # removed while we were replaying
                continue
            await self._send(["REQ", sub_id, *filters], ws=ws)
            self._notify(sink.on_req_sent, self.url)
        self.connected.set()
        self.log.info(f"connected to {self.url}")
        self._notify(self._on_state_change)

    def _on_socket_closed(self, ws: 'ClientWebSocketResponse') -> None:
        if self._ws is not ws:
            return
        self._ws = None
        was_connected = self.connected.is_set()
        self.connected.clear()
        for fut in self._pending_oks.values():
            if not fut.done():
                fut.set_result((False, 'disconnected'))
        self._pending_oks.clear()
        for _filters, sink in list(self._subs.values()):
            self._notify(sink.on_disconnected, self.url)
        if was_connected:
            self.log.info(f"disconnected from {self.url}")
        self._notify(self._on_state_change)

    async def _close_ws(self, ws: 'ClientWebSocketResponse') -> None:
        try:
            await asyncio.wait_for(ws.close(), self.CLOSE_TIMEOUT_SEC)
        except Exception:
            pass

    async def _backoff(self) -> None:
        self._attempt += 1
        cap = min(self.BACKOFF_MAX_SEC, self.BACKOFF_BASE_SEC * 2 ** min(self._attempt, 16))
        delay = random.uniform(min(self.BACKOFF_BASE_SEC, cap), cap)
        self._wake_event.clear()
        self._in_backoff = True
        try:
            await asyncio.wait_for(self._wake_event.wait(), delay)
        except asyncio.TimeoutError:
            pass
        finally:
            self._in_backoff = False

    async def _receive_loop(self, ws: 'ClientWebSocketResponse') -> None:
        while True:
            msg = await ws.receive()
            if msg.type == WSMsgType.TEXT:
                try:
                    self._handle_message(msg.data)
                except Exception as e:
                    # drop only this message: other consumers share this connection
                    self.log.debug(f"{self.url}: dropping bad message: {e!r}")
            elif msg.type == WSMsgType.BINARY:
                pass
            else:  # CLOSE, CLOSING, CLOSED, ERROR
                return
            await asyncio.sleep(self.DELAY_INC_MSG_PROCESSING_SLEEP)

    def _handle_message(self, data: str) -> None:
        if len(data) > self.MAX_MESSAGE_LEN:
            self.log.debug(f"{self.url}: message too long: {len(data)}")
            return
        message = loads(data)
        if not isinstance(message, list) or not message:
            raise ValueError("message is not a non-empty list")
        msg_type = message[0]
        if msg_type == 'EVENT':
            entry = self._subs.get(message[1])
            if entry is not None:
                # note: Event.from_json does basic validation and the (expensive) sigcheck
                event = Event.from_json(message[2])
                self._notify(entry[1].on_event, self.url, event)
        elif msg_type == 'EOSE':
            entry = self._subs.get(message[1])
            if entry is not None:
                self._notify(entry[1].on_eose, self.url)
        elif msg_type == 'OK':
            self._handle_ok(message)
        elif msg_type == 'AUTH':
            if not isinstance(message[1], str):
                raise ValueError("malformed AUTH")
            self._spawn(self._authenticate(message[1], self._ws))
        elif msg_type == 'NOTICE':
            self.log.debug(f"notice from {self.url}: {str(message[1])[:200]}")
        else:
            self.log.debug(f"unknown message from {self.url}: {data[:200]}")

    def _handle_ok(self, message: list) -> None:
        if len(message) < 3:
            raise ValueError("malformed OK")
        event_id, accepted = message[1], message[2]
        reason = message[3] if len(message) > 3 else ''
        if not (isinstance(event_id, str) and isinstance(accepted, bool) and isinstance(reason, str)):
            raise ValueError("malformed OK")
        fut = self._pending_oks.pop(event_id, None)
        if fut is not None and not fut.done():
            fut.set_result((accepted, reason))

    async def _authenticate(self, challenge: str, ws: Optional['ClientWebSocketResponse']) -> None:
        if ws is None:
            return
        key = self._auth_private_key
        if key is None:
            if self._auth_key is None:
                self._auth_key = PrivateKey()
            key = self._auth_key
        auth_event = create_event(key, kind=AUTH_EVENT_KIND, tags=[['challenge', challenge], ['relay', self.url]])
        await self._send(["AUTH", auth_event.to_json_object()], ws=ws)

    async def _send(self, message: list, *, ws: 'ClientWebSocketResponse') -> None:
        async with self._send_lock:
            if ws is not self._ws or ws.closed:
                raise ConnectionError(f"{self.url}: not connected")
            await ws.send_str(dumps(message))

    async def _send_req(self, sub_id: str, ws: 'ClientWebSocketResponse') -> None:
        entry = self._subs.get(sub_id)
        if entry is None:
            return
        await self._send(["REQ", sub_id, *entry[0]], ws=ws)
        self._notify(entry[1].on_req_sent, self.url)

    async def _send_close(self, sub_id: str, ws: 'ClientWebSocketResponse') -> None:
        try:
            await asyncio.wait_for(self._send(["CLOSE", sub_id], ws=ws), self.CLOSE_TIMEOUT_SEC)
        except Exception as e:
            self.log.debug(f"{self.url}: could not send CLOSE: {e!r}")

    def _notify(self, callback: Callable, *args) -> None:
        """Call a sink or pool callback. A bug there must not kill a connection others share."""
        try:
            callback(*args)
        except Exception:
            self.log.exception(f"{self.url}: callback {callback!r} failed")

    def _spawn(self, coro) -> None:
        if self._closed:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled() or task.exception() is None:
            return
        exc = task.exception()
        if isinstance(exc, ConnectionError):
            self.log.debug(f"{self.url}: {exc!r}")
        else:
            self.log.warning(f"{self.url}: background task failed", exc_info=exc)
