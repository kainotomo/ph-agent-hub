# Browser worker

Internal service behind the hub's interactive browser tool (Issue #783).

* Owns the stateful headless Chromium contexts and the element-ref map.
* Attached only to the `browser-net` Docker network (no route to mariadb,
  redis or minio) and guarded by `BROWSER_WORKER_TOKEN`.
* Every request the browser makes passes the `context.route` egress guard in
  `app/guard.py` — the same rules the hub applies in
  `backend/src/tools/_url_safety.py`. **Keep the two files in sync.**
* Reads `BROWSER_SESSION_TTL_SECONDS` / `BROWSER_SNAPSHOT_MAX_CHARS` from the
  environment (the suffix-less `SESSION_TTL_SECONDS` / `SNAPSHOT_MAX_CHARS` are
  accepted as a fallback) — Issue #801.

Run the tests (no Chromium needed — nothing launches a browser):

```bash
cd browser_worker && pytest -q
```

See `docs/browser-tool.md` for the HTTP surface and the hub side.
