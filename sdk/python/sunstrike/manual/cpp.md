# Embedded C++ broker

Include `<sunstrike/broker.hpp>` and link the CMake target `sunstrike_core`.
`sunstrike::Broker` is an in-process, single-threaded store, not a network
client. Serialise all access. Names and payloads are `std::string` with no
automatic prefix or JSON conversion. `Broker::Duration` is
`std::chrono::milliseconds`. Live deadlines use a monotonic clock.

```cpp
#include <sunstrike/broker.hpp>
using namespace std::chrono_literals;

int main() {
    sunstrike::Broker db;
    db.push("labels", "fragile");
    if (auto job = db.take("labels", 30s)) {
        db.set("last-label", job->payload, 5min);
        return db.ack("labels", job->receipt) ? 0 : 1;
    }
    return 1;
}
```

## Keys and notifications

- `set(key, value, ttl)` returns void. Omitted or zero TTL replaces any
  deadline with persistent storage. Negative TTL deletes immediately.
  `get(key)` returns `std::optional<std::string>` and updates recency on hit.
  `del(key)` returns whether a live key was removed.
- `increment(key, delta)` defaults to +1 from zero if missing and preserves
  existing expiry. It returns the new `std::optional<std::int64_t>` result
  or `std::nullopt` for invalid numeric text or overflow.
- `pttl(key)` returns remaining milliseconds rounded up, -1 persistent or
  -2 missing. `size()` counts live keys. `keys(prefix)` and `queues(prefix)`
  return sorted vectors of matching full names. Pass `""` for all.
- Assign `on_change` a synchronous callback taking key and action as
  `const std::string&`. Actions are `set`, `del`, `expire` and `evict`.
  The callback must not throw or reenter the broker.

## Queues

`push(queue, payload, delay)` returns a `std::uint64_t` push ID. Delay
defaults to zero; nonpositive delays are immediate. `take(queue, lease)`
requires an explicit positive lease or throws `std::invalid_argument`.
It polls the ready FIFO and returns `std::optional<sunstrike::Job>` with
a fresh `std::uint64_t receipt` and string `payload`, or `std::nullopt`.
`ack(queue, receipt)` removes a live delivery and returns true only on
success. A push ID is not a receipt. Expired leases allow redelivery.
`renew(queue, receipt, lease)` extends a live delivery from now.
`fail(queue, receipt, retries, delay, dead)` returns 0 for stale, 1 for
retry or 2 for transfer. `push` accepts a fourth argument for outstanding
deduplication; `job_id(queue, receipt)` looks up the stable push ID.
`depth(queue)` counts ready, delayed and leased jobs. ID exhaustion throws
`std::overflow_error`.

## Memory and snapshots

`sweep()` expires keys and promotes due delays and expired leases. Call it
before `bytes()` for current logical usage: 32 bytes plus name and data
lengths per key or job including any deduplication key. `set_limit(bytes)` sets a shared budget (zero is
unlimited, the default). Pressure evicts least recently used keys, never
jobs. Impossible writes or limits below job usage throw `std::length_error`.

`dump()` returns a binary snapshot string. `restore(std::string_view)`
atomically replaces data, retaining the local limit and observer without
notifications. Invalid snapshots throw `std::invalid_argument`. Elapsed
wall time counts towards expiry and delays. Interrupted leases become
ready again; old receipts cannot acknowledge them.

See `sunstrike docs storage` and `sunstrike docs queues` for network clients.
