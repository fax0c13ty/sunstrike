# Static assets

Mount an existing public directory, not the project root. Create `static`
before importing this app. No broker is needed to serve the files.

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, profile="development")
sun.static("/static", directory="static", cache_ttl="1h", compress=True)
```

`path` is the URL prefix; `directory` is a filesystem path. This is a
Starlette StaticFiles mount for GET and HEAD, not an SPA fallback. Without
the FastAPI integration, import `Assets` from `sunstrike.assets` and use
`app.mount("/static", Assets(directory="static"))`.

## Browser caching

- `cache_ttl=None` on `sun.static` selects `7d` for `hackathon` (default)
  or zero for `development`. Direct `Assets` defaults to `7d`. Explicit
  values are nonnegative integer seconds or digit strings optionally
  suffixed with `s`, `m`, `h` or `d`. No `ms` or fractions.
- Ordinary files get `Cache-Control: public, max-age=<seconds>`. Zero means
  revalidate, not no-store. Fingerprinted basenames such as `app.a1b2c3d4.js`
  get `immutable` and at least 31,536,000 seconds **even in development**.
  The fingerprint is 8–64 hex digits at the start or after `.`, `_` or `-`,
  followed by a dot. Change the filename when the content changes.
- Validators apply to the selected representation. If-None-Match (including
  weak matches and `*`) takes precedence over If-Modified-Since. A match
  returns 304. HEAD sends headers without a body.

## Compression

`compress=True` adds `Vary: Accept-Encoding`. Quality weights rank Brotli,
gzip and explicit identity in that tie order. Wildcards apply to compressed
formats; implicit identity is the fallback unless excluded by `*;q=0`.
Range requests prefer identity whenever allowed. No acceptable available
representation means 406. `compress=False` serves the original without
encoding negotiation.

For each preferred compression format, the original must exist. A nonempty
regular `.br` or `.gz` sibling at least as new as the original wins for that
format. Otherwise the server can compress on demand if the result is smaller:

- 512 bytes through 2 MiB inclusive; `text/*`, SVG, JavaScript, JSON,
  manifest+json, WebAssembly or XML.
- Dynamic Brotli needs the optional `brotli` module. Prebuilt Brotli and
  gzip do not. Precompress large bundles and regenerate siblings on changes.

This policy controls HTTP caching, not `@sun.cache`. See `sunstrike docs cache`.

## SPA routing

Use `sunstrike serve` or `from sunstrike.spa import attach_frontend` and
`attach_frontend(app, "web/dist", api_prefix="/api")` once, not both.
Existing routes, redirects, method errors and WebSockets take precedence.
Only unmatched GET/HEAD paths outside the API prefix are considered.
HTML navigations accepting HTML/XHTML can fall back to index.html, but
missing assets under `/assets` and dotted filenames do not. The index
requires revalidation (`no-cache`); Vite JS/CSS bundles with eight-character
hashes can be cached immutably for a year. Never serve the source tree.
