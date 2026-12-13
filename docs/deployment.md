# Deployment Guide — PH Agent Hub

This document describes how PH Agent Hub is deployed using Docker and Docker Compose. The platform provides two compose files:

- **`docker-compose.yml`** — development (nginx, exposed ports, phpMyAdmin)
- **`docker-compose.prod.yml`** — production (Traefik, no exposed ports, external volumes)

---

# 1. Deployment Overview

PH Agent Hub is deployed as a multi-service Docker stack consisting of:

- **Backend** — Agent Framework server
- **Frontend** — single React web app containing chat and admin areas
- **MariaDB** — primary relational database
- **Redis** — caching, queues, memory store
- **Optional Vector DB** — for RAG (Qdrant, Milvus, Weaviate)
- **Nginx** — reverse proxy (dev only)
- **phpMyAdmin** — database admin UI (dev: port 8080; prod: via Traefik subdomain)

All services run inside a shared `phagent-network` bridge network.

---

# 2. Repository Structure for Deployment

```
/infrastructure
  build.sh                    # Build & push images (resolves PHUB_REMOTE_VERSION)
  docker-compose.yml          # Development
  docker-compose.prod.yml     # Production (Traefik)
  nginx.conf                  # Dev reverse proxy
  env.example                 # Environment variable template
/remote
  cmd/phub-remote/            # phub-remote helper source (SSH execution plane)
  dist/                       # Built + checksummed release artifacts (gitignored)
```

Each application (`backend`, `frontend`) contains its own Dockerfile.

---

# 3. Architecture

## 3.1 Development

```
┌──────────────────────────────────────────────┐
│                  Nginx Proxy                 │
│  - localhost routing                         │
│  - /api/ → backend, / → frontend, /pma/ →   │
│    phpMyAdmin                                │
└───────────────────────┬──────────────────────┘
                        │
                        ▼
┌──────────────────────────────────────────────┐
│            Application Layer                 │
│  backend  frontend  phpMyAdmin               │
└───────────────────────┬──────────────────────┘
                        │
                        ▼
┌──────────────────────────────────────────────┐
│                Data Layer                    │
│  MariaDB  Redis  MinIO  Vector DB (optional)  │
└──────────────────────────────────────────────┘
```

## 3.2 Production

```
┌──────────────────────────────────────────────┐
│              Traefik Proxy                   │
│  - SSL termination (Let's Encrypt)           │
│  - Host-based routing                        │
│  - HTTP → HTTPS redirect                     │
└───────────────────────┬──────────────────────┘
                        │
                        ▼
┌──────────────────────────────────────────────┐
│            Application Layer                 │
│  backend  frontend  phpMyAdmin               │
└───────────────────────┬──────────────────────┘
                        │
                        ▼
┌──────────────────────────────────────────────┐
│                Data Layer                    │
│  MariaDB  Redis  MinIO  Vector DB (optional)  │
└──────────────────────────────────────────────┘
```

---

# 4. Compose Files

## 4.1 Development (`docker-compose.yml`)

See the actual file at `infrastructure/docker-compose.yml`. Key characteristics:

- Uses **nginx** as reverse proxy (no SSL)
- All ports exposed for debugging (`:3306`, `:6379`, `:8000`, `:3000`, `:9000`, `:9001`, `:8080`)
- phpMyAdmin available at `http://localhost:8080` or `http://localhost/pma/`
- Volumes are auto-created by Docker Compose
- Network `phagent-network` is auto-created

### Hot-reload (bind mounts)

Both backend and frontend source directories are bind-mounted into their containers:

- **Backend**: `../backend:/app` overlay + `uvicorn --reload` watches for `.py` changes and auto-restarts the server.
- **Frontend**: `../frontend:/app` overlay plus an anonymous volume at `/app/node_modules` so the container keeps its own dependency tree instead of the host's. Vite HMR handles live updates in the browser. Because that volume outlives image rebuilds, the dev entrypoint (`frontend/entrypoint.dev.sh`) hashes `package.json` + `package-lock.json` on every start and runs `npm ci` automatically when the bind-mounted files no longer match the stamp stored in the volume.

Code edits take effect immediately — no rebuild or restart needed.

```bash
cd infrastructure
# First run or after dependency changes:
docker compose up --build

# Subsequent runs (code-only changes):
docker compose up
```

> **When `--build` is needed:** After changes to `backend/requirements.txt`, `frontend/package.json` or `frontend/package-lock.json`. Code-only changes don't require a rebuild.
>
> `--build` rebuilds the image, but Compose reuses the existing anonymous `/app/node_modules` volume, so the frontend entrypoint reinstalls dependencies when the lockfile changed. To force a clean reinstall, recreate just that volume:
>
> ```bash
> docker compose up -d --build --force-recreate --renew-anon-volumes frontend
> ```
>
> Do **not** use `docker compose down -v` for this — it also deletes the MariaDB, Redis and MinIO volumes.

## 4.2 Production (`docker-compose.prod.yml`)

See the actual file at `infrastructure/docker-compose.prod.yml`. Key characteristics:

- Uses **Traefik** for SSL termination (Let's Encrypt) and host-based routing
- No infrastructure ports exposed — only Traefik listens on 80/443
- `restart: unless-stopped` on all services
- Volumes are **external** (must be created before first run)
- Network `phagent-network` is **external** (must be created before first run)
- Requires a running Traefik stack with `traefik-public` network

### Prerequisites (one-time)

```bash
docker network create phagent-network
docker volume create phagent_mariadb_data
docker volume create phagent_redis_data
docker volume create phagent_minio_data
```

### Start

```bash
cd infrastructure
docker compose -f docker-compose.prod.yml up -d
```

### Traefik routing

| Service    | Domain env var     | Example                          |
|------------|--------------------|----------------------------------|
| Backend    | `API_DOMAIN`       | `api.phagent.example.com`        |
| Frontend   | `APP_DOMAIN`       | `app.phagent.example.com`        |
| phpMyAdmin | `PMA_DOMAIN`       | `pma.phagent.example.com`        |

---

# 5. Environment Variables

All services share a common `infrastructure/env` file (copy from `env.example`). See `infrastructure/env.example` for the full list with documentation.

Key variables:

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | MariaDB connection string |
| `REDIS_URL` | Redis connection string |
| `MINIO_ENDPOINT` | MinIO internal endpoint |
| `JWT_SECRET` | JWT signing key |
| `ENCRYPTION_KEY` | Fernet key for DB field encryption |
| `VITE_API_URL` | Frontend API base path (`/api`) |
| `API_DOMAIN` | Production backend domain (Traefik) |
| `APP_DOMAIN` | Production frontend domain (Traefik) |
| `PMA_DOMAIN` | Production phpMyAdmin domain (Traefik) |
| `MAX_FREE_TENANTS` | Max tenants allowed on free tier (default: `3`) |
| `LICENSE_PUBLIC_KEY` | Ed25519 public key for Pro license verification (base64, 32 bytes). Leave empty to disable. |
| `EMBED_GUEST_TOKEN_SECRET` | Separate JWT secret for guest (widget) tokens. Generate with `python -c "import secrets; print(secrets.token_hex(32))"`. Required for the embeddable chat widget. |
| `WIDGET_ALLOWED_ORIGINS` | Additional origins allowed to embed the widget in an iframe (CSP `frame-ancestors`). Space-separated, e.g. `https://kainotomo.com`. `'self'` is always included. |
| `WIDGET_CONFIG_LIMIT` | Per-IP rate limit for `GET /widget/config/{token}` (default: `"30/hour"`) |
| `A2A_SERVER_ENABLED` | Enable A2A server endpoints (`/.well-known/agent-card.json`, `POST /message:send`, etc.) (default: `"false"`) |
| `A2A_PUBLIC_URL` | Public-facing base URL shown in the Agent Card (e.g. `https://api.example.com`) |
| `A2A_ORGANIZATION_NAME` | Organization name shown in the Agent Card `provider` field (default: `"PH Agent Hub"`) |
| `A2A_ORGANIZATION_URL` | Organization URL shown in the Agent Card `provider` field |
| `A2A_DOCS_URL` | Documentation URL shown in the Agent Card |
| `WIDGET_MESSAGE_LIMIT` | Per-guest message rate limit for `POST /widget/session/message`, short window (default: `"20/minute"`) |
| `WIDGET_TOTAL_MESSAGE_LIMIT` | Per-guest total message rate limit for `POST /widget/session/message`, long window (default: `"100/hour"`) |
| `WIDGET_SESSION_READ_LIMIT` | Per-guest read rate limit for `GET /widget/session`, `GET /widget/session/messages`, and `DELETE /widget/session/stream` (default: `"60/minute"`) |
| `AUTOPILOT_MAX_TURNS` | Max agent-invocation turns before autopilot forces summary (default: `20`) |
| `AUTOPILOT_MAX_TOKENS` | Max cumulative tokens for autopilot; `0` = unlimited (default: `0`) |
| `MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER` | Max concurrent background tasks per user (default: `3`) |
| `BACKGROUND_TASK_TIMEOUT_SECONDS` | Max wall-clock time for a background task in seconds (default: `3600`) |
| `AGENT_MAX_STEPS` | Max tool-call rounds before the agent loop terminates; a parallel batch counts as one round (default: `50`). This is the fallback for per-skill/template `agent_config.max_steps` budgets — a skill or template `agent_config.max_steps` overrides it (Issue #595). MAF's own tool loop is aligned to this + 1 (Issue #579) |
| `AGENT_MAX_INPUT_TOKENS` | Global fallback for per-skill/template `max_input_tokens`; cumulative provider-reported input tokens per agent invocation; `0` = unlimited (default: `0`) |
| `AGENT_BUDGET_WARN_RATIO` | Fraction of a run budget at which a `budget_warning` stream event is emitted (default: `0.6`) |
| `AGENT_MAX_STEPS_CEILING` | Upper bound accepted for a per-skill/template `max_steps` (default: `500`) |
| `AGENT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST` | MAF function-invocation: consecutive tool errors before the request aborts (default: `3`) |
| `AGENT_LOOP_DETECTION_ENABLED` | Terminate a turn early when the same tool call repeats (default: `True`) |
| `AGENT_LOOP_REPEAT_THRESHOLD` | Consecutive identical tool calls that trigger loop detection (default: `4`) |
| `AGENT_PARALLEL_TOOLS_ENABLED` | Enable parallel tool execution (default: `True`) |
| `TOOL_OUTPUT_CAP_MAX_CHARS` | Absolute ceiling (characters) for one tool result entering the model context, independent of the declared window; `0` disables the ceiling (default: `40000`, Issue #652) |
| `COMPACTION_TOKEN_CEILING` | Absolute ceiling (tokens) for the mid-run compaction budget; `0` disables the ceiling (default: `150000`, Issue #652) |
| `AGENT_CONTEXT_PRESSURE_MULTIPLIER` | Cumulative-input multiple of the model window that emits a once-per-turn `context_pressure` event and warning; `0` disables (default: `20`, Issue #653) |
| `STORAGE_TOOL_OUTPUT_MAX_CHARS` | Character budget for a tool result stored in a persisted message; `0` stores it in full (default: `64000`) |
| `AUTO_SELECT_TOOLS_TOP_K` | Number of tools presented for auto-selection (default: `8`) |
| `WORKSPACE_REMOTE_EXECUTION_ENABLED` | Enable the remote workspace execution plane over SSH (default: `true`) |
| `WORKSPACE_HELPER_AUTO_INSTALL` | Install/update `phub-remote` on the target from the image's baked artifact (default: `true`) |
| `WORKSPACE_HELPER_ARTIFACT_DIR` | Directory holding the pinned helper artifacts (default: `/opt/phub-remote`) |
| `WORKSPACE_HELPER_PROTOCOL` | Hub/helper protocol required by the hub (default: `phub-remote/3`) |
| `SCHEDULER_POLL_INTERVAL_SECONDS` | How often scheduler polls for due tasks in seconds (default: `30`) |
| `A2A_TASK_TTL_SECONDS` | Default TTL for completed/canceled A2A task records (default: `86400`) |
| `A2A_DEFAULT_RETRY_MAX_ATTEMPTS` | Default max retry attempts for A2A transient errors (default: `3`) |
| `A2A_DEFAULT_CIRCUIT_BREAKER_THRESHOLD` | Default consecutive failures to trip circuit breaker (default: `5`) |
| `GOOGLE_CLIENT_ID` | Google OAuth client ID for Gmail/Calendar/Tasks |
| `GOOGLE_CLIENT_SECRET` | Google OAuth client secret |
| `MS_CLIENT_ID` | Microsoft OAuth client ID for Outlook/Calendar/Tasks |
| `MS_CLIENT_SECRET` | Microsoft OAuth client secret |
| `API_BASE_URL` | Public-facing API base URL for OAuth callbacks (default: `http://localhost:8000`) |
| `FRONTEND_URL` | Public-facing frontend URL for OAuth redirects (default: `http://localhost:3000`) |

**Remote workspaces (SSH).** The published backend image bakes the pinned
`phub-remote` release (built by `infrastructure/build.sh`, which resolves
`PHUB_REMOTE_VERSION` from the image tag); the hub pushes that binary to each
workspace host over the connection's verified SSH session, so the backend must
have outbound TCP access to the target's SSH port. There is no egress
allowlist — apply network policy yourself. The development stack mounts
`remote/dist` into `/opt/phub-remote` instead (run `make dist` in `remote/`;
a missing directory only disables auto-install). Set
`WORKSPACE_REMOTE_EXECUTION_ENABLED=false` to disable the execution plane.
`infrastructure/workspace-test.sh` is a dev-only SSH fixture and must never be
added to `docker-compose.prod.yml`.

**Important:** `infrastructure/env` is in `.gitignore` — keep secrets out of version control.

---

# 6. Reverse Proxy

## 6.1 Development (nginx)

See `infrastructure/nginx.conf`. Routes:

| Path | Target |
|------|--------|
| `/api/` | `backend:8000` (SSE-ready) |
| `/pma/` | `phpmyadmin:80` |
| `/` | `frontend:3000` |

The frontend router handles `/chat/*` and `/admin/*` inside the same web app.

## 6.2 Production (Traefik)

Production uses Traefik (external stack) with Let's Encrypt auto-SSL. Each service declares its own routing via Docker labels in `docker-compose.prod.yml`. No separate nginx config is needed.

---

# 7. Ollama Setup (Local Models)

PH Agent Hub supports local LLMs via [Ollama](https://ollama.com). Ollama provides an OpenAI-compatible API, so it integrates as a first-class model provider alongside cloud providers.

## 7.1 Install Ollama

```bash
# Linux (curl method)
curl -fsSL https://ollama.com/install.sh | sh

# macOS — download from https://ollama.com
# Docker — see https://hub.docker.com/r/ollama/ollama
```

## 7.2 Pull a Model

```bash
ollama pull llama3.2
# or
ollama pull mistral
# or
ollama pull qwen2.5
```

## 7.3 Verify Ollama is Running

```bash
# Ollama serves its API on port 11434 by default
curl http://localhost:11434/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"llama3.2","messages":[{"role":"user","content":"Hello"}]}'
```

## 7.4 Configure in PH Agent Hub

1. Go to **Admin → Models → Create Model**
2. Set **Provider** to `Ollama`
3. Set **Model ID** to the model name you pulled (e.g., `llama3.2`)
4. Set **Base URL** to your Ollama server URL — the `/v1` suffix is **required** (e.g., `http://localhost:11434/v1` or `http://host.docker.internal:11434/v1` when running PH Agent Hub in Docker and Ollama on the host). If you omit `/v1`, the hub now appends it automatically, but it's still best practice to include it. A base URL without `/v1` (e.g. `http://host:11434`) historically caused the request to hit the wrong endpoint and the chat to "start and then stop without a message".
5. **API Key** is not required for Ollama — it's auto-filled with a placeholder
6. Set **Max Tokens**, **Temperature**, and **Context Window** as desired (these are for PH Agent Hub's internal context management, not passed to Ollama)
7. Click **OK**

## 7.5 Docker Considerations

When running PH Agent Hub in Docker:

- If Ollama is on the **host machine**, use `http://host.docker.internal:11434/v1` as Base URL (Docker Desktop) or the host's LAN IP
- If Ollama runs in its **own container**, add it to the `phagent-network` and use `http://ollama:11434/v1`
- Local models run on CPU by default. For GPU acceleration, install the NVIDIA Container Toolkit and add GPU reservations to the Ollama container

## 7.6 Limitations

- **Thinking/reasoning mode** is not surfaced in the UI for Ollama. Thinking models (e.g. `qwen3`-family or models that emit a `reasoning` field) produce their reasoning internally, but only the final `content` is streamed to the chat. The response itself still arrives normally.
- **Tool calling** depends on the model — only recent models (e.g., `llama3.2`, `qwen2.5`) support native function calling
- **Performance** varies by hardware — Ollama runs on CPU by default; GPU acceleration significantly improves throughput

## 7.7 Troubleshooting

- **Chat "starts working then stops with no message"** — almost always the OpenAI-compatible endpoint. Make sure the model's **Base URL** points at Ollama's `/v1/chat/completions` route (e.g. `http://host:11434/v1`). PH Agent Hub uses the Chat Completions API for Ollama; the Responses API (`/v1/responses`) is **not** implemented by Ollama.
- **Verify from the host**: `curl http://<host>:11434/v1/chat/completions -H "Content-Type: application/json" -d '{"model":"<model>","messages":[{"role":"user","content":"hi"}]}'` should return a `200` with an assistant message.
- **No pricing configured** — Ollama models have no price by default, so usage is not deducted from the tenant balance. This is expected; the warning in the logs can be ignored.
- **Dev UI behaves like the previous release after upgrading** — the frontend container keeps `node_modules` in an anonymous volume that outlives image rebuilds, so a dependency bump can silently keep the old tree. Check what the container actually runs: `docker compose exec frontend node -p "require('antd/package.json').version"` (expected `6.7.3` for 3.23.0). If it reports an older major, refresh the tree with `docker compose up -d --build --force-recreate --renew-anon-volumes frontend`, restart nginx (`docker compose restart nginx` — nginx resolves `upstream frontend` at startup) and hard-reload the browser.

---

# 7. Deployment Modes

## **7.1 Local Development**
```bash
cd infrastructure
docker compose up --build   # first run or after dependency changes
docker compose up           # subsequent runs (code changes only)
```

After updating a checkout, `docker compose up --build` rebuilds the images; the frontend container re-installs its dependencies automatically when `frontend/package.json` or `frontend/package-lock.json` changed (see the note in §4.1).

Access:
- App: `http://localhost`
- API: `http://localhost/api/`
- phpMyAdmin: `http://localhost:8080` or `http://localhost/pma/`
- MinIO Console: `http://localhost:9001`

Alembic migrations run automatically inside the backend container on startup before the application server starts.

### Migration Verification (Issue #482)

Before deploying to production, verify all migrations are safe:

**Pre-deploy checklist:**

1. **Review migration risk registry** — Check `backend/tests/test_migrations.py` for the `RISK_REGISTRY` dict which classifies each migration as HIGH/MEDIUM/LOW risk.
2. **Preview SQL** — Generate the raw SQL that will be executed:
   ```bash
   cd backend
   alembic upgrade heads --sql
   ```
3. **Run migration tests** — Execute the DAG integrity and round-trip tests:
   ```bash
   cd backend
   pytest tests/test_migrations.py -v
   ```
4. **Test on staging** — Apply migrations against a staging database that mirrors production schema and data volume.
5. **Back up production DB** — Take a MariaDB dump or snapshot before deployment:
   ```bash
   docker compose exec mariadb mysqldump -u root -p phagent_hub > pre_migration_backup.sql
   ```

**HIGH-risk operations to watch for:**

| Operation | Risk | Mitigation |
|-----------|------|------------|
| `DROP TABLE` | Irreversible data loss | Verify no production data exists or archive first |
| `DROP COLUMN` | Data loss | Confirm column is truly unused |
| `MODIFY COLUMN ... ENUM(...)` | Full table rebuild (downtime) | Check table size; plan maintenance window |
| Data backfill (`UPDATE`) | Partial failure risk | Test on staging copy of production data |
| `ADD UNIQUE` on existing data | Failure on duplicates | Verify dedup logic works (e.g., `n1o2p3q4r5s7`) |

**Rollback procedure:**

If a migration causes issues in production:

```bash
# 1. Check current migration version
docker compose exec backend alembic current

# 2. Downgrade one step (replace REVISION with the previous revision ID)
docker compose exec backend alembic downgrade -1

# 3. Verify downgrade succeeded
docker compose exec backend alembic current

# 4. Restore database from backup if needed
# docker compose exec -T mariadb mysql -u root -p phagent_hub < pre_migration_backup.sql
```

> **Note**: Merge migrations (`4ffaa9dfdcb5`, `b5c6d7e8f9a0`, `930b42d7f5c0`) have empty `downgrade()` — they are no-ops and cannot be "undone". Always test on staging first.

**Current migration chain:**
- Root: `6b6bd31267a0` (initial_schema)
- Current head: `a5b6c7d8e9f0` (add_goal_based_skill_type)
- Total migrations: 65
- Merge migrations: 3 (all branches resolved)

### Hot-reload behavior
- **Backend**: Edit any `.py` file → uvicorn logs `WatchFiles detected changes… Reloading…` and restarts the server in ~2 seconds.
- **Frontend**: Edit any `.tsx`/`.ts` file → Vite HMR updates the browser instantly without a full page reload.
- **Dependencies**: After changing `requirements.txt` or `package.json`, restart with `--build` to rebuild the image layer.

## **7.2 Production Deployment**

```bash
cd infrastructure
docker compose -f docker-compose.prod.yml up -d
```

Recommended setup:

- Deploy on a single VPS (e.g. $10–$20/month)
- Requires a running Traefik stack with `traefik-public` network
- Set domains in `infrastructure/env` (`API_DOMAIN`, `APP_DOMAIN`, `PMA_DOMAIN`)
- Keep `infrastructure/env` out of version control
- Optionally manage via Portainer or Coolify for a web UI
- For horizontal scaling, add a load balancer and replicate the backend service

---

# 8. Scaling Considerations

### **Backend**
- Can be horizontally scaled
- Stateless except for DB + Redis

### **Frontend**
- Static or SPA-style web frontend
- Easily replicated

### **MariaDB**
- Use managed DB or replication for production

### **Redis**
- Use persistent storage or managed Redis

### **Vector DB**
- Optional but recommended for RAG-heavy deployments

---

# 9. Backup Strategy

### **MariaDB**
- Nightly dumps
- Binary log backup (optional)

### **Redis**
- Snapshotting (RDB)
- AOF persistence (optional)

### **Configuration**
- Backup `/infrastructure/env`
- Backup `/backend/config`

---

# 10. Goals of the Deployment Architecture

- simple local development
- clean production deployment
- one backend and one frontend deployable
- easy scaling
- secure API routing
- support for multi-tenant workloads
- support for Microsoft Agent Framework-based workflows
