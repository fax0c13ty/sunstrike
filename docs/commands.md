# Command reference

Commands and option names are case-insensitive. Names and values are case-sensitive.
Durations are positive integers followed by `ms`, `s`, `m`, `h`, or `d`, up to
365 days. Examples: `250ms`, `30s`, `5m`, `1h`, `7d`. `(nil)` denotes a null reply,
not an empty string.

## Keys and namespaces

| Command | Reply |
| --- | --- |
| `SET key value [TTL duration] [NX]` | `OK`, or null if `NX` found an existing key. Overwriting without a TTL removes any old expiry. `EX seconds` and `PX milliseconds` are alternatives to `TTL`. |
| `GET key` | Value or null. |
| `DEL key` | `1` if deleted, otherwise `0`. |
| `GETDEL key` | Read and remove a key atomically; null on a miss. |
| `EXISTS key` | `1` for a live key, otherwise `0`. |
| `EXPIRE key duration` | Replace the TTL, returning `1` on success or `0` if absent. |
| `INCR key`, `INCRBY key amount` | Signed 64-bit counter, initially zero. Preserves the deadline; rejects overflow. |
| `DELIF key expected` | Delete only on a byte-for-byte match. Returns `1` or `0`. |
| `SETIF lock token key value TTL duration` | If the lock matches, set the value and remove the lock in one command. Returns `1` or `0`. |
| `PTTL key` | Milliseconds remaining, `-1` for no expiry, `-2` if missing. |
| `DBSIZE` | Live key count in the current namespace, including nested prefixes. |
| `USE path` | Prefix subsequent names on this connection with `path/`. `USE /` resets to root. Maximum path length: 256 bytes. |
| `KEYS [prefix]`, `QUEUES [prefix]` | Sorted names relative to the namespace. Literal prefix, not a glob. |

`USE demo` followed by `SET status ready` writes `demo/status`. Use the interactive
CLI for commands that share a session. The SDK `namespace` option prefixes keys,
watch filters and queues client-side, but leaves channel names literal. Wire-level
`USE` also scopes channels. Neither mechanism isolates tenants.

## Work queues

| Command | Reply |
| --- | --- |
| `QPUSH queue payload [DELAY duration] [DEDUP key]` | Job ID. A nonempty key returns the existing outstanding ID on that queue without replacing its payload or delay. |
| `QTAKE queue [LEASE duration]` | `[receipt, payload]` or null immediately. Default lease: 30 seconds. |
| `QID queue receipt` | Original push ID for a live delivery, otherwise null. |
| `QRENEW queue receipt duration` | Set a live lease to this duration from now. Returns `1` on success, `0` if stale or wrong queue. |
| `QFAIL queue receipt retries delay deadQueue` | Atomically schedule another attempt (`1`) or move to a different queue (`2`). Returns `0` for a stale or mismatched receipt. |
| `QACK queue receipt` | `1` for a live receipt on this queue, otherwise `0`. |
| `QLEN queue` | Total ready, delayed, and leased jobs. |

Ready jobs are FIFO. Expired leases rejoin the tail. **Acknowledge the receipt
from `QTAKE`, not the ID from `QPUSH`.** Each new delivery gets a new receipt.
`QFAIL` counts reported failures, not lease expirations. `retries` (0-1000)
is the number of additional attempts. The first retry waits `delay`, then
the delay doubles up to 365 days. The push ID survives retries and transfer.
ACK or transfer releases the source deduplication key. Transfer resets the
failure count. Under `USE`, both queue names are relative. A rejected
transfer (e.g. a longer name exceeds the byte budget) leaves the lease intact.
Worker death or loss of a reply can still result in duplicate work.

## Live events

| Command | Reply |
| --- | --- |
| `PUBLISH channel message` | Number of subscriber connections that accepted the event for delivery. |
| `SUBSCRIBE channel` | `["subscribe", channel, 1]`, then `["message", channel, payload]`. |
| `WATCH prefix` | `["watch", prefix, 1]`, then `["change", key, action]`. Use `WATCH ""` for all keys. |

Actions are `set`, `del`, `expire`, and `evict`. `WATCH` is a change feed,
not Redis optimistic locking. Each stream needs its own connection. Wait for
the initial reply before publishing. Disconnect to stop. A slow consumer may
be disconnected; no event history is retained.

## Administration

| Command | Reply |
| --- | --- |
| `PING [message]` | `PONG` or the supplied message. |
| `STATS` | Global alternating names and numbers: `keys`, `queues`, `bytes`, `limit`, `clients`, `persistence`. |
| `METRICS` | Rolling 60-second FastAPI metrics as JSON, including per-route aggregates. |
| `OBSERVE route elapsed_us status bytes cache` | Record a sample (`hit`, `miss`, `stale` or `bypass`). Normally sent by the SDK. |
| `SAVE` | `OK` after a checkpoint, or an error without `--data-dir`. |
| `HELP` | Command syntax. |

## Operating limits

- Server: `./build/sunstrike [--port 6380] [--socket PATH] [--data-dir PATH] [--max-bytes N] [--max-clients N]`.
  Port `0` selects a free port. The CLI takes `--port` before the command.
- `--socket PATH` adds an owner-only Unix socket alongside loopback TCP. Use
  `./build/sunstrike-cli --socket PATH PING`. Existing socket paths are not overwritten.
- One poll loop, `--max-clients` defaults to 128 (1-65535, subject to OS limits).
  TCP and Unix connections share this limit. Requests are
  RESP2 arrays of 1–16 bulk strings, up to 1 MiB including framing. No inline
  protocol, `HELLO`, RESP3, `SELECT`, or transactions. Disable transactions
  when using redis-py pipelines. List replies are limited to 8 MiB; use a prefix.
- Logical storage charge: 32 bytes per key or job plus the byte lengths of
  its name, value or payload and optional deduplication key. Zero means unlimited. Indexes, network buffers
  and temporary snapshots require additional memory. `GET` and `SET` refresh LRU.
- Use a dedicated local filesystem directory for persistence. Checkpoints occur
  at startup after recovery, on `SAVE`, graceful shutdown, and when the
  journal would reach 16 MiB. Each mutation commits a checksummed v3 operation
  frame before the reply. Reads update recency on the next commit.
  A truncated final record is discarded on recovery; checksum failures stop startup.
  A lost reply does not prove a write failed. Check state before retrying.
  The reader accepts old snapshots, v1 images and v2 deltas. **Before upgrading**
  stop the previous server and copy the entire directory. Startup writes a new
  snapshot format. Older servers cannot open it. Never run two versions on the
  same directory. An old copy does not include writes since the upgrade.
