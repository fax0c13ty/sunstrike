# Blue-green traffic switches and code-only rollback

This is a single-host switch between **already running** releases, not a
server provisioner. It requires the database extra and a versioned schema.
Your process manager starts both releases. Your reverse proxy and switch
hook handle routing, graceful reload and draining. Keep the old process
available on its original port during the rollback window.

Use a stable control directory. Keep the database, uploads, backups,
secrets and a shared broker outside replaceable release directories.
Do not launch two independent broker owners against the same data dir.
Both releases should use the same external broker address. Use versioned
cache namespaces for incompatible response formats. Keep old queue
consumers compatible or version the queue and drain old jobs separately.

## Configure the operator-controlled proxy

Add to `sunstrike.toml` alongside `[database]` (see `sunstrike docs database`):

```toml
[deploy]
root = "/srv/shop"
health_path = "/health/ready"
hook = "/srv/shop/bin/switch-proxy"
```

The default root is `.sunstrike` and the default path is `/health`.
All operators must use the same root and live database. Use absolute
paths for shared storage and the hook. Create `ROOT/releases/blue` and
`ROOT/releases/green`. Each must have a `release.json` compatibility
manifest. Replace these example IDs with actual tested schema revisions:

```json
{"accepted_revisions":["abc123","def456"]}
```

The hook is an executable file (an `.exe` on Windows), invoked directly
as `HOOK RELEASE PORT`, without a shell, with a 15-second timeout. It
must switch the proxy to the requested loopback port, validate the reload
and routed release, and return zero only on success. It must be idempotent.
Do not return success merely for writing a file. The CLI does not install
or configure a proxy for you. Use a dedicated readiness path that returns
2xx only when this release can serve traffic, not a SPA fallback. The
probe does not authenticate the application or follow redirects.

## Ship an expansion

1. Test both builds against the expanded schema. Record compatibility in
   their manifests. Register the initial healthy blue service by running
   `sunstrike deploy blue --port 8001` before introducing pending changes.
2. Generate on development only. Review and test the exact migrations on
   staging. `sunstrike deploy --dry-run` shows the schema plan. When a
   release is registered, its manifest must accept the target before
   `db migrate` can apply it. Migrate explicitly as in `sunstrike docs database`.
3. Start green separately. Check it directly, switch and verify the proxy:

```sh
sunstrike deploy green --port 8002 --dry-run
sunstrike deploy green --port 8002
sunstrike releases
```

The candidate preview checks the manifest, port, hook file and direct
readiness without running the hook or changing routing. Pending migrations
block activation. Keep the old build compatible while new writes arrive.
If necessary run `sunstrike rollback`. The previous service must still
be healthy and explicitly accept the **current** database revision. No
database restore, down migration, deletion or queue replay is performed.

Successful switches are recorded in `ROOT/release-state.json` by atomic
file replacement. A hook or state-write failure attempts to switch back
when a previous target exists. The proxy and file cannot commit atomically:
if interrupted, the first switch fails, or compensation fails, verify the
actual route and reconcile state manually before another operation.

For a rename, add a nullable column, support both versions, backfill in
batches, reconcile concurrent writes and verify counts. Retire old writers
and wait out rollback before separately reviewing removal. Never combine
an incompatible contraction with a traffic switch.
