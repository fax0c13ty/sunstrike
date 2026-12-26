# Python API signatures

Call these methods on instances. `await` marks coroutine calls. `Sunstrike`
exposes `memoize` and `invalidate` on the instance, not the class.
`_Payload` means JSON-compatible data. `_Endpoint`, `_AsyncFunction`
and `_Handler` preserve the decorated callable's type. These are type
variables or aliases, not imports required by applications.

Import `Sunstrike`, `Broker`, `AsyncBroker`, `Job`, `Subscription` and
`BrokerError` from `sunstrike`. A Job has `receipt: int` and `payload: str`.
Use `subscribe` or `watch` to obtain a Subscription. Import `Assets` from
`sunstrike.assets` and `attach_frontend` from `sunstrike.spa`.

## Sunstrike

- `Sunstrike(app: FastAPI, *, profile: Literal['hackathon', 'development']='hackathon', namespace: str | None=None, broker: AsyncBroker | None=None, monitor: bool=True, wait: float=2.0, lease: str='15s')`
- `await Sunstrike.get(key: str) -> str | None` Return the UTF-8 value or None if the key is missing.
- `await Sunstrike.set(key: str, value: str, ttl: str | None=None, *, nx: bool=False) -> bool` Store a value, returning False if nx prevents an overwrite.
- `await Sunstrike.delete(key: str) -> int` Delete the key and return 1 if it existed, otherwise 0.
- `await Sunstrike.incr(key: str, amount: int=1) -> int` Add to a counter and return its new value, starting from zero.
- `await Sunstrike.expire(key: str, ttl: str | int) -> int` Set expiry as a duration or integer seconds and return 0 if absent.
- `await Sunstrike.enqueue(queue: str, payload: _Payload, delay: str | None=None, *, deduplication_key: str | None=None) -> int` Queue a JSON-encoded payload and return the job ID.
- `await Sunstrike.publish(channel: str, message: str) -> int` Publish to a literal channel and count subscribers accepting delivery.
- `Sunstrike.cache(ttl: str='1m', *, stale: str | None=None, tag: str | None=None) -> Callable[[_Endpoint], _Endpoint]` Cache public, side-effect-free GET responses. Place below @app.get.
- `Sunstrike.static(path: str, *, directory: str | PathLike[str], cache_ttl: str | int | None=None, compress: bool=True) -> None` Mount a public directory with optional compression and browser caching.
- `Sunstrike.memoize(ttl: str='1m', *, tag: str | None=None) -> Callable[[_AsyncFunction], _AsyncFunction]` Cache a pure async function with JSON-native arguments and results.
- `await Sunstrike.invalidate(tag: str) -> None` Rotate the tag so concurrent older computations cannot repopulate it.

## AsyncBroker

- `AsyncBroker(*, host: str='127.0.0.1', port: int | None=None, socket_path: str | bytes | os.PathLike[str] | None=None, timeout: float=0.5, pool_size: int=8, namespace: str='')`
- `await AsyncBroker.close() -> None` Close idle and active connections and reject further requests.
- `await AsyncBroker.command(*args: bytes | str | int) -> bytes | int | None | list` Send one unprefixed command. The timeout includes waiting for a slot.
- `await AsyncBroker.get(key: str) -> str | None` Return the UTF-8 value or None if the key is missing.
- `await AsyncBroker.set(key: str, value: str, ttl: str | None=None, nx: bool=False) -> bool` Store a value, returning False if nx prevents an overwrite.
- `await AsyncBroker.delete(key: str) -> int` Delete the key and return 1 if it existed, otherwise 0.
- `await AsyncBroker.pttl(key: str) -> int` Return milliseconds left, -1 for no expiry or -2 for a missing key.
- `await AsyncBroker.incr(key: str, amount: int=1) -> int` Add to a counter and return its new value, starting from zero.
- `await AsyncBroker.expire(key: str, ttl: str | int) -> int` Set a duration such as '500ms' or an integer number of seconds.
- `await AsyncBroker.push(queue: str, payload: str, delay: str | None=None, *, deduplication_key: str | None=None) -> int` Queue a string with an optional delay and return the job ID.
- `await AsyncBroker.take(queue: str, lease: str | None=None) -> Job | None` Lease a ready job or return None immediately.
- `await AsyncBroker.ack(queue: str, receipt: int) -> int` Acknowledge a delivery and return 1 for a live receipt, otherwise 0.
- `await AsyncBroker.job_id(queue: str, receipt: int) -> int | None` Return the original push ID for a live receipt.
- `await AsyncBroker.renew(queue: str, receipt: int, lease: str='30s') -> int` Renew a live lease from now; return 0 for a stale receipt.
- `await AsyncBroker.fail(queue: str, receipt: int, *, retries: int=3, retry_delay: str='1s', dead_letter: str | None=None) -> int` Return 1 for retry, 2 for dead-letter transfer or 0 for a stale receipt.
- `await AsyncBroker.worker(queue: str, handler: Callable[[Any], Awaitable[object]], *, once: bool=False, lease: str='30s', poll_interval: float=0.1, retries: int | None=None, retry_delay: str='1s', dead_letter: str | None=None) -> bool` Run an async JSON handler with lease renewal and bounded failure retries.
- `await AsyncBroker.depth(queue: str) -> int` Count ready, delayed and leased jobs.
- `await AsyncBroker.enqueue(queue: str, payload: _Payload, delay: str | None=None, *, deduplication_key: str | None=None) -> int` Queue a JSON-encoded payload and return the job ID.
- `await AsyncBroker.publish(channel: str, message: str) -> int` Publish to a literal channel and count subscribers accepting delivery.

## Broker

- `Broker(host: str='127.0.0.1', port: int=6380, *, namespace: str='', timeout: float | None=None)`
- `Broker.close() -> None` Close the command connection without closing subscriptions.
- `Broker.command(*args: str) -> str | int | None | list` Send a raw, single-reply command. Names are not prefixed.
- `Broker.get(key: str) -> str | None` Return the UTF-8 value or None if the key is missing.
- `Broker.set(key: str, value: str, ttl: str | None=None, nx: bool=False) -> bool` Store a value, returning False if nx prevents an overwrite.
- `Broker.delete(key: str) -> int` Delete the key and return 1 if it existed, otherwise 0.
- `Broker.pttl(key: str) -> int` Return milliseconds left, -1 for no expiry or -2 for a missing key.
- `Broker.push(queue: str, payload: str, delay: str | None=None, *, deduplication_key: str | None=None) -> int` Queue a string with an optional delay and return the job ID.
- `Broker.take(queue: str, lease: str | None=None) -> Job | None` Lease a ready job or return None immediately.
- `Broker.ack(queue: str, receipt: int) -> int` Acknowledge a delivery and return 1 for a live receipt, otherwise 0.
- `Broker.job_id(queue: str, receipt: int) -> int | None` Return the original push ID for a live receipt.
- `Broker.renew(queue: str, receipt: int, lease: str='30s') -> int` Renew a live lease from now; return 0 for a stale receipt.
- `Broker.fail(queue: str, receipt: int, *, retries: int=3, retry_delay: str='1s', dead_letter: str | None=None) -> int` Return 1 for retry, 2 for dead-letter transfer or 0 for a stale receipt.
- `Broker.depth(queue: str) -> int` Count ready, delayed and leased jobs.
- `Broker.publish(channel: str, message: str) -> int` Publish to a literal channel and count subscribers accepting delivery.
- `Broker.subscribe(channel: str) -> Subscription` Stream [message, channel, payload] events for a literal channel.
- `Broker.watch(prefix: str='') -> Subscription` Stream [change, key, action] events matching the namespaced prefix.
- `Broker.enqueue(queue: str, payload: _Payload, delay: str | None=None, *, deduplication_key: str | None=None) -> int` Queue a JSON-encoded payload and return the job ID.
- `Broker.task(queue: str) -> Callable[[_Handler], _Handler]` Register a synchronous handler for decoded JSON jobs on this queue.
- `Broker.worker(queue: str, *, once: bool=False, lease: str='30s', poll_interval: float=0.1, retries: int | None=None, retry_delay: str='1s', dead_letter: str | None=None) -> bool` Renew active leases and acknowledge on success; continuous workers retry failures.

## Subscription

- `Subscription.close() -> None` Stop reading events and disconnect.

## Assets

- `Assets(directory: str | os.PathLike[str], *, cache_ttl: str | int='7d', compress: bool=True)`
- `await Assets.get_response(path: str, scope: Scope) -> Response` Serve the negotiated representation with cache headers and validators.

## SPA routing

- `attach_frontend(app: FastAPI, directory: str, api_prefix: str='/api') -> None` Attach dist files and an HTML navigation fallback to an existing app.
