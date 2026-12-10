# Dependency review — 2026-12-10

Companion to release **3.22.0**. This review re-checked every direct dependency
against PyPI / the npm registry, moved both runtimes onto supported lines, and
made installs reproducible.

Run context: all version data was read live from `pypi.org/pypi/<pkg>/json` and
`registry.npmjs.org` on 2026-12-10; advisories were checked through the OSV API
and `npm audit`.

---

## 1. Runtime decisions

| Runtime | Was | Now | Why |
|---|---|---|---|
| Python | 3.11 (image + CI), 3.12 (dev venv) | **3.14** | 3.11/3.12/3.13 are all in security-only maintenance; 3.14 is the only line still receiving bugfix releases (EOL 2030-10) |
| Node | 20 (EOL 2026-04-30) | **24 LTS** | Node 24 is the floor for `jsdom@31` (`^24.15`) and `vitest@5`; Node 26 LTS is only ~2 months old |

Support status at review time ([devguide](https://devguide.python.org/versions/)):

| Python | Status | EOL |
|---|---|---|
| 3.11 | security-only | 2027-10 |
| 3.12 | security-only | 2028-10 |
| 3.13 | security-only | 2029-10 |
| 3.14 | **bugfix** | 2030-10 |
| 3.15 | bugfix | 2031-10 |

### Why not Python 3.15

`markitdown` (declared) caps `requires_python` at `<3.15`. The resolver does not
fail on that — it silently back-solves to `markitdown==0.0.2`, a March 2025
release, which would quietly cripple document ingestion. Verified by resolving
the full tree with `uv pip compile --python-version 3.15`.

Revisit 3.15 once markitdown relaxes the cap.

### Why not TypeScript 7

`typescript@7` is the native (Go) compiler rewrite. It is a separate risk with
no feature value for this app, so the project stays on `5.9.3`. Revisit
independently.

---

## 2. Backend (Python)

Pinned resolution: **162 packages** (`backend/requirements.lock`), validated to
install cleanly on Python 3.14 / `x86_64-manylinux_2_28`.

Key resolved versions:

| Package | Resolved |
|---|---|
| `agent-framework-core` | 1.27.0 (exact pin) |
| `fastapi` | 0.166.0 |
| `sqlalchemy` | 2.1.10 |
| `pandas` | 3.1.2 |
| `numpy` | 2.5.5 |
| `scipy` | 1.18.1 |
| `cryptography` | 51.0.1 |
| `openai` | 3.66.0 (`<4` cap) |
| `mcp` | 2.3.0 (`<3` cap) |
| `pytest` | 9.2.0 |

Notes:

- **`numpy` / `scipy` stay unpinned.** On 3.14 they resolve to 2.5.5 / 1.18.1;
  a floor in the manifest would only re-block 3.11 for no benefit.
- **`agent-framework-core` stays exactly pinned.** MAF marks breaking changes
  inside 1.x minors, so bumps are deliberate and re-tested.
- **Upper caps are not binding.** `openai<4`, `mcp<3` and `tenacity<10` all
  already resolve to the newest available release, so none is holding anything
  back today.

### Accepted risk: python-jose

`GHSA-3qf3-8w2g-rqmx` / `PYSEC-2026-4298` (HS256 algorithm confusion via
DER-encoded public keys) affects `python-jose` **through 3.5.0**, which is also
the newest release — there is no fixed version to move to.

Not exploitable in this codebase: both decode paths pass an explicit
`algorithms=["HS256"]` with a symmetric secret (`src/core/jwt.py`), which is
precisely the guard the advisory says must be bypassed. The risk is recorded in
`requirements.txt` next to the dependency so it is re-checked on the next
review, and the durable fix (moving to PyJWT) is a separate change.

---

## 3. Frontend (npm)

| Package | Was | Now |
|---|---|---|
| `react` / `react-dom` | 18.3.1 | **19.3.1** |
| `antd` | 5.29.3 | **6.7.3** |
| `@ant-design/icons` | 5.6.1 | **6.3.4** |
| `react-router-dom` | 6.30.4 | **7.18.7** |
| `vite` | 5.4.21 | **8.4.2** |
| `vitest` | 4.1.9 | **5.1.2** |
| `jsdom` | 29.1.1 | **31.0.1** |
| `@vitejs/plugin-react` | 4.7.0 | **6.3.1** |
| `@testing-library/jest-dom` | 6.9.1 | **8.0.0** |
| `vite-plugin-pwa` | 0.20.5 | **2.0.0** |
| `react-markdown` | 9.1.0 | **10.1.0** |
| `react-syntax-highlighter` | 15.6.6 | **16.1.2** |
| `react-virtuoso` | 4.18.7 | **4.18.24** |
| `@tanstack/react-query` | 5.101.0 | **5.108.7** |

### Removed: Refine

`@refinedev/core`, `@refinedev/antd` and `@refinedev/react-router-v6` were
imported by **zero** source files. Upgrading them would have forced a Refine 5
migration coupled to React Router v7 for code that does not exist, so they were
deleted along with the `vendor-refine` chunk in `vite.config.ts`.

### antd 6 migration surface

Checked against the official v5→v6 deprecation list:

| API | Sites | Change |
|---|---|---|
| `Space direction` | 37 | → `orientation` |
| `Table size="middle"` | 5 | → `"medium"` |
| `Divider orientation="left"` | 5 | → `titlePlacement` (`orientation` now means horizontal/vertical) |
| `Drawer maskClosable` | 1 | → `mask.closable` |
| `ConfigProvider theme.cssVar` | 3 | dropped — CSS variables are the default |

`Progress strokeWidth` was **not** changed: antd 6 does not deprecate it.

No stylesheet targets `.ant-*` internals, so the v6 DOM restructuring carried no
CSS risk. The behavioural changes worth knowing about are `Tag` losing its
trailing margin and the overlay-mask blur default — both cosmetic.

### Vite 8 / rolldown

Vite 8 rejects the object form of `manualChunks` ("manualChunks is not a
function"). The same vendor grouping is now expressed as a function, which
rolldown accepts; chunk output is unchanged in shape.

### Security

`npm audit` still reports ~122 advisories, essentially all in the
Babel/workbox build chain, with `fixAvailable: false` inside the current ranges.
They are build-time only (nothing ships to the browser from that set) and are
not resolvable without the Node/Vite bump that this release performs.

---

## 4. Test harness repairs

Two genuinely broken things surfaced and were fixed:

1. **`tests/test_tool_descriptions.py`** imported `backend.src.…` (21 sites)
   while every other test imports `src.…`. It cannot work when pytest runs from
   `backend/`, which is how CI runs it.
2. **antd 6 in jsdom** — antd 6 measures through `@rc-component/resize-observer`;
   jsdom implements neither `ResizeObserver` nor `IntersectionObserver`, so
   mounting any observed component threw `ResizeObserver is not defined`. Both
   are stubbed in `test-setup.ts`. Tests asserting on antd internals were
   updated to the v6 DOM.

### Result

- Frontend: `tsc` clean, **614/614 tests pass**, production build + PWA
  service worker generate successfully.
- Backend: **3317 tests collected**, suite green apart from the two
  pre-existing failures recorded in the changelog, which are unrelated to this
  review (a capability-string assertion and an error-message regex).

### Parallel execution is not reliable

`pytest -n auto` puts every worker on the same MariaDB schema. Two distinct
symptoms showed up:

1. `Event loop is closed` — caused by six tests in
   `test_chat_workflow_resume.py` calling
   `asyncio.get_event_loop().run_until_complete(...)` on the session-scoped
   loop that pytest-asyncio manages. Replaced with `asyncio.run(...)`.
2. `(1213, 'Deadlock found when trying to get lock')` — genuine concurrent
   INSERT contention on `rag_documents`. This is a test-isolation limitation,
   not a version regression: the same tests pass when run sequentially.

A deterministic CI needs either a schema per xdist worker or a sequential run.
That is test-infrastructure work and is deliberately left out of 3.22.0.


---

## 5. Follow-ups (not in 3.22.0)

- Python 3.15 once `markitdown` lifts its `<3.15` cap.
- TypeScript 7 as its own change.
- `python-jose` → PyJWT, or upstream fix.
- `npm audit` backlog in the workbox/Babel chain — needs an upstream release,
  not a local fix.
