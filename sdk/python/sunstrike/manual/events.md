# Python channel messages and key changes

`sunstrike.Broker` offers two blocking live streams. Each uses its own
connection to a running broker and waits for the subscription acknowledgement
before returning. Open the stream **before** triggering the event.

```python
from sunstrike import Broker

with Broker(namespace="shop", timeout=5) as db:
    with db.subscribe("shop/alerts") as messages:
        print(db.publish("shop/alerts", "restocked"))
        print(next(messages))  # ["message", "shop/alerts", "restocked"]

    with db.watch("stock:") as changes:
        db.set("stock:42", "8")
        print(next(changes))  # ["change", "shop/stock:42", "set"]
```

- `subscribe` matches an exact channel. Neither `subscribe` nor `publish`
  applies the namespace. `publish` returns a subscriber count, not confirmation
  of processing. `AsyncBroker` supports `await db.publish(channel, message)`
  but has no subscription or watch helper.
- `watch` matches a literal key prefix, not a glob. It adds the namespace
  to the filter and returns the **full** key. `watch()` covers all keys in
  that namespace, or all keys if unset. Actions are `set` (also increments
  and successful `EXPIRE`), `del`, `expire` (deadline reached) and `evict`
  (memory pressure). There is no value or queue event in the notification.

Iterate with `for event in stream` for continuous delivery. Close each
`Subscription` with `with` or `close()`; closing the command client alone
does not close its streams. Reads block indefinitely by default. A timeout,
disconnect or malformed event closes the stream and propagates the error.
Resubscribe explicitly after failure. There is no backlog, replay or
acknowledgement. Use a queue for work that needs redelivery.

See `sunstrike docs queues` and `sunstrike docs storage`.
