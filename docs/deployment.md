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

### Browser worker (Issue #783)

The interactive browser tool runs headless Chromium in its own container.
`docker-compose.prod.yml` already defines it:

| Item | Value |
|---|---|
| Service | `browser-worker` (image `${BROWSER_WORKER_IMAGE:-phalouvas/ph-agent-hub-browser-worker}:${IMAGE_TAG:-latest}`) |
| Network | `phagent-browser-net` only — a **non-external** network compose creates itself; the worker is deliberately **not** on `phagent-network`, so a page it renders has no route to mariadb / redis / minio |
| Ports | none published, no Traefik router; the backend reaches it at `http://browser-worker:8100` |
| Hardening | `read_only: true` + tmpfs on `/tmp` and `/root/.cache`, `mem_limit: 1500m`, `shm_size: 512m` |
| Image | built by `infrastructure/build.sh` (adds `phalouvas/ph-agent-hub-browser-worker`), Chromium at `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` |

The backend joins `browser-net` purely to reach the worker — it is the only
service that does. Two settings must be present in the `env` file (both
services read it):

```bash
BROWSER_WORKER_URL=http://browser-worker:8100
BROWSER_WORKER_TOKEN=<openssl rand -hex 32>   # secret, env-only, never from /admin/settings
```

`BROWSER_WORKER_TOKEN` must be identical in the backend and the worker: the
worker refuses every request without it (503 `worker_misconfigured`), and the
hub reports `browser_worker_unavailable`. Leaving `BROWSER_WORKER_URL` empty
is a supported state too — the interactive verbs are then disabled and the
three read-only browser verbs keep working.

After deploying, verify:

```bash
docker compose -f docker-compose.prod.yml ps browser-worker   # healthy
docker compose -f docker-compose.prod.yml exec browser-worker \
    curl -fsS http://localhost:8100/healthz                    # {"status":"ok",...}
```

If `docker-compose.prod.yml` was deployed before Issue #783, the new
`phagent-browser-net` network is created by compose on the next `up -d`; no
manual `docker network create` is needed.

## 4.3 MinIO image source and migration (Issue #699)

### Pinned image

| Item | Value |
|------|-------|
| Source | `elestio/minio` (Docker Hub) — third-party republish, **not** the official MinIO image |
| Image reference | `elestio/minio@sha256:25348a257f1ece1b192f25f6cd9854618fa86422ac87b494b5d4e629c556d4bd` |
| MinIO release | `RELEASE.2025-09-07T16-13-09Z` |
| MinIO binary commit | `07c3a429bfed433e49018cb0f78a52145d4bedeb` (from `minio --version`; the OCI label `org.opencontainers.image.revision` is the Elestio build revision `da2e68be8d27b8fc647e4849048e9b39990407c6`, not the MinIO source commit) |
| Platforms | `linux/amd64`, `linux/arm64` (the pinned digest is a multi-arch index) |
| Used by | `infrastructure/docker-compose.yml`, `infrastructure/docker-compose.prod.yml`, and `.github/workflows/ci.yml` (`backend-tests` and `security-tests` MinIO service blocks) |

`elestio/minio` is a third-party republish. At migration time it ran the same MinIO release/commit as the previously cached `minio/minio:latest`, and `/usr/bin/minio` had the same SHA-256; the entrypoint/CMD, `curl` and `mc` binaries, environment names, and `/data` layout were unchanged. Keep all four references on the same digest and never use a mutable tag. If the pin changes, update this section and `backend/tests/test_minio_image_pin.py`.

### Why not the official image?

The official image is not anonymously pullable any more (verified 2026-12-13):

| Registry reference | Result |
|--------------------|--------|
| Docker Hub `minio/minio` | 404 |
| Quay `quay.io/minio/minio` | 401 even after anonymous token exchange; the token grants no pull action |
| `ghcr.io/minio/minio`, `registry.min.io` | 401 |

Using the official image would require MinIO/Quay subscription credentials on every development machine and CI job, which breaks the clean-machine `docker compose up` requirement. If those credentials become available, the official image is the preferred provenance fallback: pin its digest and run the restore test below. Elestio is still a third-party supply chain; the digest pin makes the reference immutable. Chainguard (`cgr.dev/chainguard/minio`) is public but runs as non-root UID 65532 and needs compose/volume/healthcheck changes; Bitnami legacy changes environment/user names; migrating off MinIO is a separate decision.

### Verify the pin

```bash
docker image inspect elestio/minio@sha256:25348a257f1ece1b192f25f6cd9854618fa86422ac87b494b5d4e629c556d4bd --format '{{json .RepoDigests}}'
docker run --rm --entrypoint minio elestio/minio@sha256:25348a257f1ece1b192f25f6cd9854618fa86422ac87b494b5d4e629c556d4bd --version
# minio version RELEASE.2025-09-07T16-13-09Z (commit-id=07c3a429bfed433e49018cb0f78a52145d4bedeb)
```

### Production migration runbook

Record the old image, archive the volume while MinIO is stopped, restore the archive on a non-production host and verify objects/presigned access, then cut the production MinIO container over to the pinned digest. Postpone `docker compose pull` on production until the archive exists.

#### 1. Pre-flight

```bash
cd infrastructure
MINIO_CONTAINER=$(docker compose -f docker-compose.prod.yml ps -q minio)
docker compose -f docker-compose.prod.yml ps minio
docker exec "$MINIO_CONTAINER" minio --version
OLD_IMAGE=$(docker inspect --format '{{.Image}}' "$MINIO_CONTAINER")
docker tag "$OLD_IMAGE" "minio/minio:rollback-$(date -u +%Y%m%d)"
docker volume inspect phagent_minio_data --format '{{.Mountpoint}}'
du -sh "$(docker volume inspect phagent_minio_data --format '{{.Mountpoint}}')"
df -h /var/lib/docker
```

- Record the old image ID/tag and keep it until a full deploy cycle passes.
- Ensure the archive destination has roughly twice the used volume size.
- Keep `infrastructure/env` (it contains the root credentials) secure.
- Do **not** run `docker compose pull` yet.

#### 2. Back up the production volume

```bash
cd infrastructure
mkdir -p backups
docker compose -f docker-compose.prod.yml stop minio
docker run --rm \
  -v phagent_minio_data:/data:ro \
  -v "$PWD/backups":/backup \
  alpine:3.20 \
  tar czf "/backup/phagent_minio_data-$(date -u +%Y%m%dT%H%M%SZ).tgz" -C /data .
sha256sum backups/phagent_minio_data-*.tgz
docker run --rm -v "$PWD/backups":/backup:ro alpine:3.20 \
  tar tzf /backup/phagent_minio_data-<timestamp>.tgz | head
docker compose -f docker-compose.prod.yml start minio
```

- This causes brief MinIO downtime. If the host supports it, take a filesystem/disk snapshot and archive that instead.
- Copy the archive to the non-production host with `scp`/`rsync` and verify its SHA-256 there.
- Use the archive filename from this step wherever `<timestamp>` appears below.

#### 3. Prove the restore on a non-production host

Use the **same** `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` as production. Changing root credentials on an existing volume can make IAM/object metadata unreadable.

```bash
cd infrastructure
docker volume create phagent_minio_restore_test
docker run --rm \
  -v phagent_minio_restore_test:/data \
  -v /path/to/backups:/backup:ro \
  alpine:3.20 \
  tar xzpf /backup/phagent_minio_data-<timestamp>.tgz -C /data
```

Compare the restored volume with the archive (the diff must be empty):

```bash
mkdir -p /tmp/minio-archive
tar xzpf /path/to/backups/phagent_minio_data-<timestamp>.tgz -C /tmp/minio-archive
( cd /tmp/minio-archive && find . -type f -exec sha256sum {} + ) | sort > /tmp/minio-archive.sha256
docker run --rm -v phagent_minio_restore_test:/data:ro alpine:3.20 \
  sh -c 'cd /data && find . -type f -exec sha256sum {} +' | sort > /tmp/minio-restore.sha256
diff -u /tmp/minio-archive.sha256 /tmp/minio-restore.sha256
```

If the source volume is also on this host, additionally compare user objects with `find ... ! -path "./.minio.sys/*"`; the production archive should show an empty full diff because MinIO was stopped for the backup.

Start the pinned image against the restored volume:

```bash
docker run -d --name minio-restore-test \
  --env-file ./env \
  -p 19010:9000 -p 19011:9001 \
  -v phagent_minio_restore_test:/data \
  --health-cmd 'curl -f http://localhost:9000/minio/health/live' \
  --health-interval 10s --health-timeout 5s --health-retries 5 \
  elestio/minio@sha256:25348a257f1ece1b192f25f6cd9854618fa86422ac87b494b5d4e629c556d4bd \
  server /data --console-address ":9001"
curl -fsS http://127.0.0.1:19010/minio/health/live
```

List and read existing objects (`mc` is in the image):

```bash
docker exec minio-restore-test sh -c \
  'mc alias set local http://127.0.0.1:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD"'
docker exec minio-restore-test sh -c 'mc ls --recursive local | head'
docker exec minio-restore-test sh -c 'mc stat local/<bucket>/<key>'
docker exec minio-restore-test sh -c 'mc cat local/<bucket>/<key>' | sha256sum
```

Verify presigned download and upload with boto3 from the repository root (the URLs are signed for the test port, so request them from this host):

```bash
TEST_BUCKET=<bucket> TEST_KEY=<key> backend/.venv/bin/python - <<'PY'
import hashlib
import os
import urllib.request

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv("infrastructure/env")
bucket = os.environ["TEST_BUCKET"]
key = os.environ["TEST_KEY"]
s3 = boto3.client(
    "s3",
    endpoint_url="http://127.0.0.1:19010",
    aws_access_key_id=os.environ["MINIO_ROOT_USER"],
    aws_secret_access_key=os.environ["MINIO_ROOT_PASSWORD"],
    config=Config(signature_version="s3v4"),
    region_name="us-east-1",
)
get_url = s3.generate_presigned_url(
    "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=600
)
put_url = s3.generate_presigned_url(
    "put_object",
    Params={"Bucket": bucket, "Key": "issue699-presigned-check.txt"},
    ExpiresIn=600,
)

with urllib.request.urlopen(get_url) as response:
    downloaded = response.read()
print("presigned GET sha256:", hashlib.sha256(downloaded).hexdigest())

payload = b"issue699-presigned-check\n"
request = urllib.request.Request(put_url, data=payload, method="PUT")
with urllib.request.urlopen(request) as response:
    print("presigned PUT status:", response.status)
assert s3.get_object(Bucket=bucket, Key="issue699-presigned-check.txt")["Body"].read() == payload
print("presigned PUT read-back OK")
PY
```

Run the upload/RAG suites against the restored copy:

```bash
cd backend
source .venv/bin/activate
DATABASE_URL="mysql+aiomysql://<user>:<password>@127.0.0.1:3306/phagent_hub?charset=utf8mb4" \
REDIS_URL="redis://127.0.0.1:6379/0" \
MINIO_ENDPOINT="http://127.0.0.1:19010" MINIO_PUBLIC_ENDPOINT="" \
python -m pytest tests/test_upload_flow.py tests/test_upload_auth.py \
  tests/test_upload_rag_cleanup.py tests/test_rag_service.py -q -m "not e2e and not slow"
```

Use the test host's database and Redis, never production. Then clean up:

```bash
docker rm -f minio-restore-test
docker volume rm phagent_minio_restore_test
rm -rf /tmp/minio-archive /tmp/minio-archive.sha256 /tmp/minio-restore.sha256
```

#### 4. Cut over

```bash
cd infrastructure
docker compose -f docker-compose.prod.yml up -d minio
docker compose -f docker-compose.prod.yml ps minio
docker inspect --format '{{.State.Health.Status}}' "$(docker compose -f docker-compose.prod.yml ps -q minio)"
docker compose -f docker-compose.prod.yml logs --tail=50 minio
```

Verify an existing object reads and a new upload succeeds. Keep the old tagged image until the full deploy cycle passes.

#### 5. Rollback

Create an untracked override file:

```yaml
# /tmp/minio-rollback.yml
services:
  minio:
    image: minio/minio:rollback-<date>
```

```bash
cd infrastructure
docker compose -f docker-compose.prod.yml -f /tmp/minio-rollback.yml up -d minio
```

The old image must still exist locally; do not prune it. If the volume is damaged:

```bash
cd infrastructure
docker compose -f docker-compose.prod.yml stop minio
docker run --rm -v phagent_minio_data:/data alpine:3.20 sh -c 'find /data -mindepth 1 -delete'
docker run --rm -v phagent_minio_data:/data -v "$PWD/backups":/backup:ro alpine:3.20 \
  tar xzpf /backup/phagent_minio_data-<timestamp>.tgz -C /data
docker compose -f docker-compose.prod.yml -f /tmp/minio-rollback.yml up -d minio
```

Remove the override and the rollback tag after a full deploy cycle passes.

#### 6. Guardrails

- Use the same root credentials on the restore host.
- Never run `docker compose pull` on production before the archive exists.
- Never run `docker compose down -v` in production.
- Do not prune the rollback image while it is needed.
- CI and compose must keep the same digest; `backend/tests/test_minio_image_pin.py` enforces it.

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

**Helper release tags.** The `Remote Helper Release` workflow publishes the
helper assets when a version tag is pushed as either `v4.1.2` or `4.1.2`, and
`build.sh` accepts a release published under either form. If a release was
created without assets (for example a tag created before the workflow existed),
publish them before building:

```bash
gh workflow run remote-release.yml --repo kainotomo/ph-agent-hub -f tag=4.1.2
gh run watch --repo kainotomo/ph-agent-hub
./build.sh
```

`build.sh` checks that the helper assets exist **before** it starts Docker
(Issue #719): it probes `releases/download/<tag>/SHA256SUMS` for each distinct
tag form, once each, and when neither has assets it exits in about a second
with the tags it tried, the `gh run list` command to see whether
`Remote Helper Release` is still running and the same `gh workflow run`
command — instead of a bare `curl` 404 a minute later, deep inside the builder
stage. A non-404 answer (rate limit, 5xx, no network) is reported as a warning
and the build continues, because the in-image lookup in `backend/Dockerfile`
remains the authority; the preflight is skipped entirely when
`PHUB_REMOTE_VERSION=` opts out of helper artifacts or when `curl` is not
installed on the host.

**Layer ordering (Issue #717).** The helper `COPY --from=builder /opt/phub-remote`
is the *last* filesystem instruction of the final build stage, after `COPY . .`
and the `GIT_COMMIT` metadata. Its content changes with every version bump, and
Docker's layer cache is a parent-digest chain, so anything placed below it would
be re-executed and re-pushed on every release — that is how a version bump used
to re-push the `apt-get` runtime dependencies and the Playwright Chromium
browser (hundreds of MB per release). Keep version-dependent layers last.
Verify with:

```bash
docker history --no-trunc phalouvas/ph-agent-hub-backend:<old-tag>
docker history --no-trunc phalouvas/ph-agent-hub-backend:<new-tag>
```

The `apt-get install ...` and `playwright install chromium` layers must show the
same digest in both images; only the `COPY . .` and helper layers may differ.
`backend/tests/test_release_path.py` guards the ordering.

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

### **MinIO**
- Archive the `phagent_minio_data` volume before image or version changes
- Restore and verify on a non-production host before cutover; see §4.3 for the archive, restore and rollback procedure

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
